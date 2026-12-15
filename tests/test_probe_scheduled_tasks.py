from __future__ import annotations

import asyncio
import tempfile
import json
import io
import tomllib
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, call, patch
from openai_codex.errors import InvalidRequestError

from netizen_cli.bindings import BindingStore
from netizen_cli.channel_app import ChannelApplication
from netizen_cli.runtime.codex.runtime import CodexRuntime
from netizen_cli.domain import ActiveState, ScheduledConversation, ScheduledOrigin
from netizen_cli.schedules.service import ScheduleService
from scripts.probe_scheduled_tasks import (
    FakeFeishu, ManualMcpRecorder, McpRecorder, ProbeCompletionFailure, ProbeFailure, ProbeStopFailure, _manual_phase, _mcp_phase,
    _mcp_recovery_phase, _record_completion, _remove_fixture_trust, _safe_traceback,
    _wait_for_completion, _wait_for_exact_active, _cleanup_error,
    _binding_phase, build_parser, main, probe,
)
from tests.support.prompt_wrappers import decode_trailer
from test_codex_runtime import FakeCodex, FakeTerminalCleanup, FakeThread, FakeThreadSubscriptionControl
from tests.support.codex_policy import CODEX_POLICY


class FixtureTrustCleanupTest(unittest.TestCase):
    def test_cleanup_diagnostic_identifies_owned_resource_without_native_error_text(self):
        error = InvalidRequestError(
            code=-32600,
            message="cannot delete thread owned-parent: forked history still references it; private-secret",
        )
        output = io.StringIO()
        with redirect_stderr(output):
            _cleanup_error(error, operation="delete", thread_id="owned-parent")
        self.assertNotIn("private-secret", output.getvalue())
        self.assertEqual(json.loads(output.getvalue()), {"probe_cleanup_failure": {
            "operation": "delete", "error_type": "InvalidRequestError",
            "thread_id": "owned-parent", "rpc_code": -32600,
            "fork_history_referenced": True, "active_writer": False,
        }})

    def test_diagnostics_expose_locations_without_error_values_or_locals(self):
        private_value = "do-not-print-this-secret"
        try:
            try:
                raise AttributeError(private_value)
            except AttributeError as error:
                raise RuntimeError(private_value) from error
        except RuntimeError as error:
            diagnostic = _safe_traceback(error)
        self.assertEqual([entry["exception_type"] for entry in diagnostic], ["RuntimeError", "AttributeError"])
        self.assertNotIn(private_value, json.dumps(diagnostic))
        for entry in diagnostic:
            for frame in entry["frames"]:
                self.assertEqual(set(frame), {"filename", "lineno", "function"})
                self.assertEqual(frame["filename"], "tests/test_probe_scheduled_tasks.py")

    def test_removes_only_new_exact_fixture_table_and_preserves_other_bytes(self):
        before_text = '# original\nmodel = "test"\n[projects."/existing"]\ntrust_level = "trusted"\n'
        unrelated = '\n# preserve comment\n[mcp_servers.owned_by_user]\nurl = "http://example.test"\n'
        addition = '\n[projects."/tmp/probe"]\ntrust_level = "trusted"\n'
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.toml"
            original = before_text + addition + unrelated
            path.write_text(original)
            self.assertTrue(_remove_fixture_trust(path, tomllib.loads(before_text), {"/tmp/probe", "/existing"}))
            self.assertEqual(path.read_text(), before_text + "\n" + unrelated)
            self.assertFalse(_remove_fixture_trust(path, tomllib.loads(before_text), {"/tmp/probe"}))

    def test_unexpected_fixture_fields_fail_without_writing_anything(self):
        original = '[projects."/tmp/probe"]\ntrust_level = "trusted"\nextra = true\n'
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.toml"
            path.write_text(original)
            with self.assertRaisesRegex(ProbeFailure, "fixture_project_config_unexpected"):
                _remove_fixture_trust(path, {}, {"/tmp/probe"})
            self.assertEqual(path.read_text(), original)

    def test_concurrent_unrelated_config_changes_are_preserved(self):
        before = {"model": "old"}
        original = 'model = "new"\n[projects."/tmp/probe"]\ntrust_level = "trusted"\n[projects."/new-user-project"]\ntrust_level = "trusted"\n'
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.toml"
            path.write_text(original)
            self.assertTrue(_remove_fixture_trust(path, before, {"/tmp/probe"}))
            self.assertEqual(tomllib.loads(path.read_text()), {
                "model": "new", "projects": {"/new-user-project": {"trust_level": "trusted"}},
            })


class ProbeEvidenceTest(unittest.TestCase):
    def test_failure_is_retained_with_checkout_identity_without_exception_values(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "result.json"
            args = build_parser().parse_args(["--phase", "worktree", "--output", str(output)])
            identity = {"source_commit": "fixture-commit", "source_dirty": True,
                        "source_diff_sha256": "fixture-digest"}
            stdout = io.StringIO()
            with patch("scripts.probe_scheduled_tasks.build_parser") as parser, \
                 patch("scripts.probe_scheduled_tasks.source_evidence", return_value=identity), \
                 patch("scripts.probe_scheduled_tasks.probe", new_callable=AsyncMock,
                       side_effect=RuntimeError("private configuration secret")), \
                 patch("scripts.probe_scheduled_tasks.logging.disable"), redirect_stdout(stdout):
                parser.return_value.parse_args.return_value = args
                self.assertEqual(main(), 1)
            self.assertEqual(output.read_text(), stdout.getvalue())
            self.assertNotIn("private configuration secret", output.read_text())
            result = json.loads(output.read_text())
            self.assertFalse(result["passed"])
            self.assertEqual(result["error_code"], "RuntimeError")
            for key, value in identity.items():
                self.assertEqual(result[key], value)


class IsolatedWorktreeProbeTest(unittest.IsolatedAsyncioTestCase):
    async def test_worktree_phase_needs_no_model_or_user_configuration_and_cleans_fixture(self):
        roots = []

        async def scenario(root):
            self.assertTrue(root.is_dir())
            roots.append(root)
            (root / "owned-fixture").write_text("fixture")
            return {"passed": True, "real_model_requests": 0}

        with patch("scripts.probe_scheduled_tasks._worktree_phase", side_effect=scenario), \
             patch("scripts.probe_scheduled_tasks._user_config_path",
                   side_effect=AssertionError("isolated probe must not read user config")):
            result = await probe(phase="worktree", model=None, timeout=10)
        self.assertTrue(result["passed"])
        self.assertTrue(result["temporary_state_cleaned"])
        self.assertEqual(len(roots), 1)
        self.assertFalse(roots[0].exists())


class FakeMcpProbeTest(unittest.IsolatedAsyncioTestCase):
    async def test_binding_phase_dispatches_saved_input_as_start_and_exact_turn_steer(self):
        await self._exercise_binding_phase()

    async def test_binding_probe_failure_retains_only_its_native_thread_for_cleanup(self):
        await self._exercise_binding_phase(wrong_context=True)

    async def _exercise_binding_phase(self, *, wrong_context=False):
        case = self

        class Thread(FakeThread):
            async def run(self, prompt):
                self.codex.secret = prompt.split("请记住暗号 ", 1)[1].split("。", 1)[0]
                handle = await super().turn(prompt)
                handle.complete(response="READY")
                return SimpleNamespace(status="completed")

            async def turn(self, input, **kwargs):
                handle = await super().turn(input, **kwargs)
                if "逐项列出" in input:
                    original_steer = handle.steer

                    async def steer(input):
                        await original_steer(input)
                        case.assertIn("<scheduled_plan>", input)
                        case.assertNotIn(self.codex.secret, input)
                        handle.complete(response=self.codex.secret)
                        return object()

                    handle.steer = steer
                else:
                    case.assertIn("<scheduled_plan>", input)
                    case.assertNotIn(self.codex.secret, input)
                    handle.complete(response="wrong-context" if wrong_context else self.codex.secret)
                return handle

        class Codex(FakeCodex):
            async def thread_start(self, **kwargs):
                thread = await super().thread_start(**kwargs)
                return Thread(thread.id, self)

            async def thread_resume(self, thread_id, **kwargs):
                thread = await super().thread_resume(thread_id, **kwargs)
                return Thread(thread.id, self)

        codex = Codex()
        owned = SimpleNamespace(owned=set())
        with tempfile.TemporaryDirectory() as directory:
            cwd = Path(directory)
            store = BindingStore(cwd / "binding.sqlite3")
            self.addCleanup(store.close)
            store.register_project(alias="probe", cwd=str(cwd))
            with patch("scripts.probe_scheduled_tasks.PinnedExperimentalTerminalCleanup", return_value=FakeTerminalCleanup(codex.events)), \
                 patch("scripts.probe_scheduled_tasks.AppServerThreadSubscriptionControl", return_value=FakeThreadSubscriptionControl()), \
                 patch("scripts.probe_scheduled_tasks.AsyncThread", side_effect=lambda client, thread_id: Thread(thread_id, client)), \
                 patch.object(CodexRuntime, "resolve_binding_cwd", new_callable=AsyncMock,
                              side_effect=AssertionError("Channel must not pre-read execution cwd")) as cwd_lookup:
                if wrong_context:
                    with self.assertRaisesRegex(ProbeFailure, "binding_prior_context_not_retained"):
                        await _binding_phase(codex, cwd, store, owned)
                else:
                    result = await _binding_phase(codex, cwd, store, owned)
                    self.assertTrue(result["prior_native_context_retained"])
                    self.assertTrue(result["exact_running_turn_steered"])
                    self.assertTrue(result["original_completion_origin_retained"])
                    self.assertFalse(result["real_feishu_calls"])
                    self.assertFalse(result["catch_up_tested"])
                cwd_lookup.assert_not_awaited()
            self.assertEqual(owned.owned, {"native-1"})
            self.assertEqual(len(codex.start_kwargs), 1)
            self.assertFalse(codex.start_kwargs[0]["ephemeral"])
            self.assertEqual(codex.thread_cwds["native-1"], str(cwd))
            # Runtime still reads its resumed native handle and adopts its cwd;
            # removing the Channel lookup must not remove execution evidence.
            self.assertIn(("native-1", False), codex.read_calls)
            self.assertEqual(store.find_by_native_thread_id("native-1").working_cwd, str(cwd))
            self.assertEqual(len(codex.turn_inputs), 2 if wrong_context else 3)
            self.assertTrue(all(thread_id == "native-1" for thread_id, _ in codex.turn_inputs))
            if not wrong_context:
                self.assertEqual([len(handle.steers) for handle in codex.handles], [0, 0, 1])

    def test_binding_phase_is_explicitly_selectable(self):
        args = build_parser().parse_args(["--phase", "binding", "--model", "fixture-model"])
        self.assertEqual(args.phase, "binding")

    async def test_manual_recorder_only_forwards_owned_lookup_and_one_stable_run_request(self):
        service = SimpleNamespace(manage=AsyncMock(return_value={"ok": True, "accepted": True, "run_id": "owned-run"}))
        recorder = ManualMcpRecorder(service, "owned-plan")
        request = {"mode": "run_now", "plan_id": "owned-plan", "expected_revision": 1, "request_id": "one-request"}
        rejected = await recorder.manage(request, None)
        self.assertEqual(rejected["error"]["code"], "probe_identity_missing")
        recorder.thread_id = "owned-thread"
        for bad, identity, code in (
            (request, "other-thread", "probe_identity_missing"),
            ({"mode": "update", "plan_id": "owned-plan", "enabled": True}, "owned-thread", "probe_manual_only"),
            ({"mode": "list", "all": True}, "owned-thread", "probe_defaults_required"),
            ({**request, "plan_id": "other-plan"}, "owned-thread", "probe_owned_plan_only"),
            ({**request, "request_id": None}, "owned-thread", "probe_request_id_required"),
        ):
            rejected = await recorder.manage(bad, identity)
            self.assertEqual(rejected["error"]["code"], code)
        service.manage.assert_not_called()
        await recorder.manage({"mode": "list"}, "owned-thread")
        for _ in range(2):
            self.assertTrue((await recorder.manage(request, "owned-thread"))["accepted"])
        rejected = await recorder.manage({**request, "request_id": "second-request"}, "owned-thread")
        self.assertEqual(rejected["error"]["code"], "probe_one_run_only")
        self.assertEqual(service.manage.await_count, 3)
        service.manage.assert_awaited_with(request, native_thread_id="owned-thread")
        self.assertEqual(recorder.successful_modes, {"list", "run_now"})
        self.assertEqual(len(recorder.receipts), 2)

    async def test_manual_phase_uses_shared_dispatch_and_registers_result_thread_for_cleanup(self):
        await self._exercise_manual_phase()

    async def test_manual_phase_failure_still_registers_only_its_persistent_thread_for_cleanup(self):
        await self._exercise_manual_phase(response="wrong-result")

    async def _exercise_manual_phase(self, *, response="SCHEDULE-PROBE-MANUAL"):
        runner = SimpleNamespace(callback=None, admission=False)

        def attach(callback):
            runner.callback = callback

        runner.attach = attach
        runner.open_admission = lambda: setattr(runner, "admission", True)
        runner.close_admission = lambda: setattr(runner, "admission", False)
        case = self

        class ManagementThread:
            id = "probe-management-thread"

            async def run(self, prompt):
                case.assertIn("现在跑一次", prompt)
                case.assertTrue(runner.admission)
                listed = await runner.callback({"mode": "list"}, self.id)
                case.assertTrue(listed["ok"])
                case.assertEqual(len(listed["plans"]), 1)
                plan = listed["plans"][0]
                case.assertIn(plan["name"], prompt)
                request = {"mode": "run_now", "plan_id": plan["id"],
                    "expected_revision": plan["revision"], "request_id": "probe-manual-request"}
                receipt = await runner.callback(request, self.id)
                case.assertTrue(receipt["ok"], receipt)
                case.assertTrue(receipt["accepted"])
                replay = await runner.callback(request, self.id)
                case.assertTrue(replay["replayed"])
                case.assertEqual(replay["run_id"], receipt["run_id"])
                return SimpleNamespace(status="completed")

        class ResultThread(FakeThread):
            async def turn(self, input, **kwargs):
                handle = await super().turn(input, **kwargs)
                handle.complete(response=response)
                return handle

        class Codex(FakeCodex):
            async def thread_start(self, **kwargs):
                if kwargs.get("ephemeral"):
                    return ManagementThread()
                thread = await super().thread_start(**kwargs)
                return ResultThread(thread.id, self)

        codex = Codex()
        owned = SimpleNamespace(owned=set())

        def runtime(**kwargs):
            return CodexRuntime(**kwargs, automatic_thread_naming=False)

        with tempfile.TemporaryDirectory() as directory:
            cwd = Path(directory)
            store = BindingStore(cwd / "manual.sqlite3")
            self.addCleanup(store.close)
            store.register_project(alias="probe", cwd=str(cwd))
            with patch("scripts.probe_scheduled_tasks.CodexRuntime", side_effect=runtime), \
                 patch("scripts.probe_scheduled_tasks.PinnedExperimentalTerminalCleanup", return_value=FakeTerminalCleanup(codex.events)), \
                 patch("scripts.probe_scheduled_tasks.AppServerThreadSubscriptionControl", return_value=FakeThreadSubscriptionControl()), \
                 patch("scripts.probe_scheduled_tasks.AsyncThread", side_effect=lambda client, thread_id: FakeThread(thread_id, client)):
                if response == "wrong-result":
                    with self.assertRaisesRegex(ProbeFailure, "manual_initial_result_mismatch"):
                        await _manual_phase(codex, cwd, store, owned, runner)
                else:
                    result = await _manual_phase(codex, cwd, store, owned, runner)
                    self.assertTrue(result["natural_language_run_now"])
                    self.assertTrue(result["paused_plan_and_cursors_unchanged"])
                    self.assertTrue(result["independent_persistent_result_thread"])
                    self.assertFalse(result["real_feishu_calls"])
            self.assertEqual(owned.owned, {"native-1"})
            self.assertFalse(runner.admission)
            self.assertEqual(len(codex.turn_inputs), 1)
            _, metadata = decode_trailer(codex.turn_inputs[0][1], "scheduled_plan")
            self.assertEqual(metadata["plan"]["trigger_source"], "manual")
            self.assertTrue(codex.turn_inputs[0][1].startswith("仅回复 SCHEDULE-PROBE-MANUAL"))

    async def test_completion_callback_exception_fails_fast_without_exposing_error_text(self):
        secret = "DO-NOT-EXPOSE-CALLBACK-DETAILS"
        completion = AsyncMock(side_effect=ValueError(secret))
        outcomes = asyncio.Queue()
        with self.assertRaises(ValueError):
            await _record_completion(completion, outcomes, object())
        with self.assertRaises(ProbeCompletionFailure) as caught:
            await _wait_for_completion(outcomes, codex=None, runtime=None, store=None,
                binding_id="binding", run_id="run", turn_id="turn", stage="initial")
        self.assertEqual(str(caught.exception), "completion_callback_failed")
        self.assertEqual(caught.exception.evidence, {"callback_error_type": "ValueError"})
        self.assertNotIn(secret, json.dumps(caught.exception.evidence) + json.dumps(_safe_traceback(caught.exception)))
        self.assertTrue(outcomes.empty())

    async def test_completion_timeout_reads_exact_public_turn_once_without_mutation_or_secret_output(self):
        secret = "DO-NOT-EXPOSE-NATIVE-DETAILS"
        native_id, initial_id = secret + "-thread", secret + "-initial"
        codex = SimpleNamespace(thread_resume=AsyncMock(), thread_start=AsyncMock())
        runtime = SimpleNamespace(active_turn=lambda _: SimpleNamespace(state=ActiveState.OBSERVATION_UNAVAILABLE))
        run = SimpleNamespace(phase="handed_off", barrier="held", delivery_state=None, instructions=secret)
        store = SimpleNamespace(schedules=SimpleNamespace(get_run=lambda _: run, set_run=AsyncMock()),
            get=lambda _: SimpleNamespace(native_thread_id=native_id))
        view = SimpleNamespace(thread=SimpleNamespace(id=native_id, status=SimpleNamespace(type="active"), turns=[
            SimpleNamespace(id=initial_id, status="inProgress", final_response=secret),
            SimpleNamespace(id="later-manual", status="completed"),
        ]))
        wait_for = asyncio.wait_for
        for native_result in (view, ValueError(secret)):
            with self.subTest(read_error=isinstance(native_result, Exception)):
                thread = SimpleNamespace(read=AsyncMock(), stream=AsyncMock())
                if isinstance(native_result, Exception):
                    thread.read.side_effect = native_result
                else:
                    thread.read.return_value = native_result
                with patch("scripts.probe_scheduled_tasks.AsyncThread", return_value=thread) as constructor, \
                     patch("scripts.probe_scheduled_tasks.asyncio.wait_for", new=AsyncMock(wraps=wait_for)) as bounded:
                    with self.assertRaises(ProbeCompletionFailure) as caught:
                        await _wait_for_completion(SimpleNamespace(get=AsyncMock(side_effect=TimeoutError(secret))),
                            codex=codex, runtime=runtime, store=store, binding_id="binding", run_id="run",
                            turn_id=initial_id, stage="initial")
                constructor.assert_called_once_with(codex, native_id)
                thread.read.assert_awaited_once_with(include_turns=True)
                self.assertEqual([call.args[1] for call in bounded.await_args_list], [90, 3])
                thread.stream.assert_not_called()
                evidence = caught.exception.evidence
                self.assertEqual(evidence["runtime_state"], "turn-observation-unavailable")
                self.assertEqual(evidence["barrier"], "held")
                if isinstance(native_result, Exception):
                    self.assertEqual(evidence["read_error_type"], "ValueError")
                else:
                    self.assertEqual(evidence["native_turn_state"], "inProgress")
                self.assertNotIn(secret, json.dumps(evidence) + json.dumps(_safe_traceback(caught.exception)))
        codex.thread_resume.assert_not_called()
        codex.thread_start.assert_not_called()
        store.schedules.set_run.assert_not_called()

    async def test_dispatch_fixture_reply_proves_exact_production_completion_destination(self):
        channel = FakeFeishu()
        application = object.__new__(ChannelApplication)
        application._channel = channel
        origin = ScheduledOrigin(
            "probe", "probe-chat", "probe-root", ScheduledConversation("probe-topic"),
            "probe-plan", "probe-run",
        )
        result = await ChannelApplication._reply_to_origin(application, origin, "completed")
        self.assertTrue(await ChannelApplication._scheduled_reply_confirmed(application, origin, result))
        self.assertEqual(result.raw["data"]["parent_id"], origin.message_id)
        self.assertEqual(channel.replies, 1)
        other_topic = ScheduledOrigin(
            "probe", "probe-chat", "probe-root", ScheduledConversation("other-topic"),
            "probe-plan", "probe-run",
        )
        self.assertFalse(await ChannelApplication._scheduled_reply_confirmed(application, other_topic, result))

    async def test_cold_resume_uses_new_endpoint_and_fork_owns_distinct_default_group(self):
        await self._exercise_mcp_recovery(fail_first_close=False)

    async def test_failed_first_shutdown_cleans_retained_thread_without_resuming(self):
        await self._exercise_mcp_recovery(fail_first_close=True)

    async def _exercise_mcp_recovery(self, *, fail_first_close):
        clients = []
        runners = []
        case = self

        class Runner:
            def __init__(self, policy, *, decode_caller):
                case.assertEqual(policy, CODEX_POLICY)
                case.assertTrue(callable(decode_caller))
                index = str(len(runners))
                self.namespace = "runner-" + index
                self.url = "http://127.0.0.1:" + str(3000 + len(runners))
                self.app_server_env = {"PROBE_TOKEN_" + index: "token-" + index}
                self.config_overrides = ()
                self.closed = False
                runners.append(self)

            def attach(self, callback):
                self.callback = callback

            async def bind(self):
                pass

            def open_admission(self):
                pass

            def close_admission(self):
                pass

            async def close(self):
                self.closed = True

        class Thread:
            def __init__(self, client, thread_id):
                self.client = client
                self.id = thread_id

            async def read(self):
                return SimpleNamespace(thread=SimpleNamespace(ephemeral=False))

            async def run(self, prompt):
                callback = self.client.runner.callback
                if self.client.generation == 1 and self.id == "owned-parent":
                    listed = await callback({"mode": "list"}, self.id)
                    case.assertEqual(len(listed["plans"]), 1)
                    plan = listed["plans"][0]
                    viewed = await callback({"mode": "view", "plan_id": plan["id"]}, self.id)
                    case.assertTrue(viewed["ok"])
                    result = await callback({"mode": "update", "plan_id": plan["id"],
                        "expected_revision": plan["revision"], "request_id": "resume-update",
                        "instructions": "RECOVERY-PROBE-RESUMED", "enabled": False}, self.id)
                else:
                    result = await callback({"mode": "create", "name": self.id, "instructions": "RECOVERY-PROBE-INITIAL",
                        "enabled": False, "schedule": {"kind": "daily", "at": "09:00", "timezone": "UTC"},
                        "request_id": self.id + "-create"}, self.id)
                case.assertTrue(result["ok"], result)
                return SimpleNamespace(status="completed")

        class Codex:
            def __init__(self, config):
                self.generation = len(clients)
                self.runner = runners[-1]
                self.closed = False
                if clients:
                    case.assertTrue(clients[-1].closed)
                    case.assertTrue(clients[-1].runner.closed)
                clients.append(self)

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                self.closed = True
                if fail_first_close and self.generation == 0:
                    raise TimeoutError("fixture shutdown failed")

            async def thread_start(self, **kwargs):
                case.assertFalse(kwargs["ephemeral"])
                return Thread(self, "owned-parent")

            async def thread_resume(self, thread_id, **kwargs):
                case.assertEqual((thread_id, self.generation), ("owned-parent", 1))
                case.assertFalse(kwargs["include_turns"])
                return Thread(self, thread_id)

            async def thread_fork(self, thread_id, **kwargs):
                case.assertEqual(thread_id, "owned-parent")
                case.assertFalse(kwargs["ephemeral"])
                case.assertFalse(kwargs["include_turns"])
                return Thread(self, "owned-fork")

        class Delete:
            def __init__(self, client):
                self.client = client
                self.owned = set()
                self.attempted = set()

            async def delete(self, thread_id):
                case.assertEqual(self.client.generation, 1)
                case.assertIn(thread_id, self.owned)
                case.assertNotIn(thread_id, self.attempted)
                if thread_id == "owned-parent" and "owned-fork" in self.owned:
                    # Native 0.154 rejects deleting history referenced by an
                    # external persisted fork. The probe must order its own
                    # fixtures, rather than retry a rejected/unknown delete.
                    case.assertIn("owned-fork", self.attempted)
                self.attempted.add(thread_id)

        with tempfile.TemporaryDirectory() as directory:
            store = BindingStore(Path(directory) / "probe.sqlite3")
            self.addCleanup(store.close)
            store.register_project(alias="probe", cwd=directory)
            with patch("scripts.probe_scheduled_tasks.ScheduleMcpRunner", Runner), \
                 patch("scripts.probe_scheduled_tasks.AsyncCodex", Codex), \
                 patch("scripts.probe_scheduled_tasks._DeleteOnce", Delete), \
                 patch("scripts.probe_scheduled_tasks._prove_thread_absent_from_all_catalogs", new_callable=AsyncMock) as absent:
                if fail_first_close:
                    with self.assertRaisesRegex(ProbeFailure, "owned_native_cleanup_not_confirmed"):
                        await _mcp_recovery_phase(Path(directory), "test-model", store)
                else:
                    result = await _mcp_recovery_phase(Path(directory), "test-model", store)
                    self.assertTrue(result["cold_resume_exact_identity"])
                    self.assertTrue(result["fork_default_group_identity"])
                    self.assertFalse(result["deferred_tool_search_tested"])
                    self.assertFalse(result["compacted_thread_tested"])
            self.assertEqual(absent.await_count, 1 if fail_first_close else 2)
            self.assertEqual(len(runners), 1 if fail_first_close else 2)
            self.assertEqual(len(clients), 2)
            self.assertTrue(all(client.closed for client in clients))
            self.assertTrue(all(runner.closed for runner in runners))

    async def test_stop_confirms_interruption_and_requires_exact_active_turn(self):
        snapshots = [
            ("active", [SimpleNamespace(id="other", status="inProgress")]),
            ("idle", [SimpleNamespace(id="owned-turn", status="inProgress")]),
            ("idle", [SimpleNamespace(id="owned-turn", status="interrupted")]),
            ("active", [SimpleNamespace(id="owned-turn", status="inProgress")]),
        ]
        read = AsyncMock(side_effect=[SimpleNamespace(thread=SimpleNamespace(
            id="owned-thread", status=SimpleNamespace(type=state), turns=turns,
        )) for state, turns in snapshots])
        thread = SimpleNamespace(id="owned-thread", read=read)
        with patch("scripts.probe_python_sdk.asyncio.sleep", new=AsyncMock()) as sleep:
            await _wait_for_exact_active(thread, "owned-turn")
        self.assertEqual(read.await_args_list, [call(include_turns=True)] * 4)
        self.assertEqual(sleep.await_args_list, [call(0.1), call(0.1), call(2.0)])

    async def test_stop_rejects_actual_terminal_after_single_interruption_confirmation(self):
        for status in ("completed", "interrupted", "failed"):
            with self.subTest(status=status):
                thread = SimpleNamespace(id="owned-thread", read=AsyncMock(side_effect=[
                    SimpleNamespace(thread=SimpleNamespace(
                        id="owned-thread", status=SimpleNamespace(type="idle"),
                        turns=[SimpleNamespace(id="owned-turn", status=state)],
                    )) for state in ("interrupted", status)
                ]))
                with patch("scripts.probe_python_sdk.asyncio.sleep", new=AsyncMock()) as sleep:
                    with self.assertRaisesRegex(ProbeFailure, "stop_fixture_terminal_before_active_observation"):
                        await _wait_for_exact_active(thread, "owned-turn")
                sleep.assert_awaited_once_with(2.0)
                self.assertEqual(thread.read.await_args_list, [call(include_turns=True)] * 2)

    async def test_stop_confirmation_failure_cannot_satisfy_active_or_terminal_observation(self):
        for confirmation in (
            RuntimeError("read unavailable"),
            SimpleNamespace(thread=SimpleNamespace(
                id="owned-thread", status=SimpleNamespace(type="active"),
                turns=[SimpleNamespace(id="other", status="inProgress")],
            )),
        ):
            with self.subTest(confirmation=confirmation):
                thread = SimpleNamespace(id="owned-thread", read=AsyncMock(side_effect=[
                    SimpleNamespace(thread=SimpleNamespace(
                        id="owned-thread", status=SimpleNamespace(type="idle"),
                        turns=[SimpleNamespace(id="owned-turn", status="interrupted")],
                    )), confirmation,
                ]))
                with patch("scripts.probe_python_sdk.asyncio.sleep", new=AsyncMock()) as sleep:
                    with self.assertRaisesRegex(ProbeFailure, "stop_fixture_interruption_confirmation_unavailable"):
                        await _wait_for_exact_active(thread, "owned-turn")
                sleep.assert_awaited_once_with(2.0)
                self.assertEqual(thread.read.await_count, 2)

    async def test_stop_error_reports_only_numeric_code_and_classification(self):
        error = ProbeStopFailure(InvalidRequestError(-32600, "No active turn for SECRET-NATIVE-ID"))
        self.assertEqual(error.rpc, {"code": -32600, "not_active": True})
        self.assertNotIn("SECRET", str(error) + json.dumps(error.rpc))

    async def test_probe_rounds_validate_real_service_responses_and_default_identities(self):
        with tempfile.TemporaryDirectory() as directory:
            cwd = Path(directory)
            store = BindingStore(cwd / "probe.sqlite3")
            self.addCleanup(store.close)
            store.register_project(alias="probe", cwd=str(cwd))
            recorder = McpRecorder(ScheduleService(
                bindings=store, runtime=None, app_id="probe", chat_info=FakeFeishu(), default_timezone="UTC",
                chat_target_validator=FakeFeishu().validate_target,
                policy=CODEX_POLICY,
            ))
            case = self

            class Thread:
                def __init__(self, thread_id):
                    self.id = thread_id
                    self.round = 0

                async def run(self, prompt):
                    self.round += 1
                    if self.round == 1:
                        request = {"mode": "create", "name": self.id, "instructions": "SCHEDULE-PROBE",
                                   "enabled": False, "schedule": {"kind": "daily", "at": "09:00", "timezone": "UTC"},
                                   "request_id": self.id + "-create"}
                        if "每次在当前会话继续执行" in prompt:
                            request["target_kind"] = "binding"
                        result = await recorder.manage(request, self.id)
                    elif self.round == 2:
                        listed = await recorder.manage({"mode": "list"}, self.id)
                        case.assertEqual([plan["id"] for plan in listed["plans"]], [recorder.created[self.id]])
                        view = await recorder.manage({"mode": "view", "plan_id": recorder.created[self.id]}, self.id)
                        result = await recorder.manage({
                            "mode": "update", "plan_id": view["plan"]["id"], "expected_revision": view["plan"]["revision"],
                            "instructions": "SCHEDULE-PROBE-UPDATED", "enabled": False, "request_id": self.id + "-update",
                        }, self.id)
                    else:
                        plan = store.schedules.get(recorder.created[self.id])
                        result = await recorder.manage({"mode": "delete", "plan_id": plan.id,
                            "expected_revision": plan.revision, "request_id": self.id + "-delete"}, self.id)
                    case.assertTrue(result["ok"], result)
                    return SimpleNamespace(status="completed")

            class Codex:
                count = 0

                async def thread_start(self, **kwargs):
                    case.assertEqual(kwargs, {"cwd": str(cwd), "ephemeral": True})
                    self.count += 1
                    return Thread("native-" + str(self.count))

            result = await _mcp_phase(Codex(), cwd, store, recorder)
            self.assertTrue(result["natural_language_crud"])
            self.assertTrue(result["natural_language_new_topic_crud"])
            self.assertTrue(result["natural_language_binding_crud"])
            self.assertTrue(result["native_identity_default_binding"])
            binding_plan = store.schedules.get(recorder.created["native-2"], include_deleted=True)
            self.assertEqual(binding_plan.target_kind, "binding")
            self.assertEqual(binding_plan.target_binding_id, recorder.expected_bindings["native-2"])
            self.assertNotEqual(binding_plan.target_binding_id, recorder.expected_bindings["native-1"])
            self.assertIsNone(binding_plan.session_settings)
            self.assertEqual(len(recorder.created), 2)
            rejected = await recorder.manage({"mode": "create", "enabled": True}, "native-1")
            self.assertEqual(rejected["error"]["code"], "probe_paused_only")
            rejected = await recorder.manage({"mode": "create", "enabled": False, "request_id": "extra"}, "native-1")
            self.assertEqual(rejected["error"]["code"], "probe_one_plan_only")
            rejected = await recorder.manage({"mode": "list"}, "unknown")
            self.assertEqual(rejected["error"]["code"], "probe_identity_missing")
            rejected = await recorder.manage({"mode": "create", "enabled": False,
                "target_kind": "binding", "target_binding_id": recorder.expected_bindings["native-2"]}, "native-2")
            self.assertEqual(rejected["error"]["code"], "probe_defaults_required")
            rejected = await recorder.manage({"mode": "create", "enabled": False}, "native-2")
            self.assertEqual(rejected["error"]["code"], "probe_target_required")


if __name__ == "__main__":
    unittest.main()
