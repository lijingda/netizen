"""Opt-in ADR 0116 §11 probe. Use python -m scripts.probe_agy_adapter --live --evidence NEW.jsonl.

Run from the installed development environment with a disposable native account. The adapter uses its normal authenticated HOME.
Only the probe's NETIZEN_ROOT and working directory are temporary. The approval phase
pauses for a maintainer to add and remove one ask rule. Evidence contains classifications
and counts only. No Feishu credentials, service installation or configuration writes.
"""

import argparse
import asyncio
from contextlib import AsyncExitStack
import json
import logging
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

from acp import schema

from netizen_cli.backends import BackendPolicy
from netizen_cli.bindings import BindingStore, BindingTurnSettings
from netizen_cli.blocking_requests import Approval, BlockingRequests
from netizen_cli.builtin_skills import builtin_skill_root, prepare_builtin_skills
from netizen_cli.cards.blocking_requests import read_decision, request_card
from netizen_cli.domain import FeishuScope, ScopeKind
from netizen_cli.management.blocking_io import BoundedBlockingIOExecutor
from netizen_cli.ordinary_sessions import PreparedPrompt
from netizen_cli.progress_card_settings import ProgressCardSettings
from netizen_cli.projects import ProjectRegistry
from netizen_cli.model_settings import DEFAULT_EFFORT_ID
from netizen_cli.runtime.agy.models import AgyStoredModels
from netizen_cli.runtime.agy.execution import BACKGROUND_IDLE_GRACE_SECONDS
from netizen_cli.runtime.agy.history import AgyConversationRecords
from netizen_cli.runtime.agy.ordinary import AgyOrdinarySessions
from netizen_cli.runtime.agy.session_resources import AgySessionResources
from netizen_cli.runtime.contracts import InputRejected, InputResultUnknown, ReleaseDisposition, StopDisposition, SubmitDisposition, ThreadDeleteRejected
from netizen_cli.work_items.mcp import WorkItemMcpRunner


COMMAND = "touch netizen-approval-probe"
ASK_RULE = json.dumps({"permissions": {"ask": [f"command({COMMAND})"]}})
PHASES = ("steer", "stop", "wake", "idle_stop", "identity", "approval", "form", "skills", "fork", "delete", "restart", "model", "usage", "compact")
OBSERVE_SECONDS = 15


class CheckFailed(Exception):
    """Only static probe-defined check names may enter the evidence."""


def check(value, name):
    if not value:
        raise CheckFailed(name)


def emit(output, **facts):
    print(json.dumps(facts), file=output, flush=True)


async def wait_for(predicate):
    while not predicate():
        await asyncio.sleep(0.1)


def elements(tree, key, value):
    if isinstance(tree, dict):
        if tree.get(key) == value:
            yield tree
        for child in tree.values():
            yield from elements(child, key, value)
    elif isinstance(tree, list):
        for child in tree:
            yield from elements(child, key, value)


def callbacks(tree):
    return (item["value"] for item in elements(tree, "type", "callback"))


class Probe:
    def __init__(self, stack, root, phase):
        self.stack, self.cwd, self.phase = stack, root / "work", phase
        self.cwd.mkdir()
        self.store = BindingStore(root / "channel.sqlite")
        stack.callback(self.store.close)
        self.projects = ProjectRegistry(store=self.store, project_root=root, projects={"probe": self.cwd})
        self.binding = self.store.create_channel_binding(scope=FeishuScope("probe", "chat", ScopeKind.DIRECT),
            project_alias="probe", creator_id="probe")
        self.compactions = asyncio.Queue()
        self.ends, self.wakes = asyncio.Queue(), asyncio.Queue()
        self.background_results = asyncio.Queue()
        self.superseded = []
        self.cards = []
        self.form_answers = {}
        self.callers = []
        self.blocking_requests = BlockingRequests(self.post)
        self.io = BoundedBlockingIOExecutor()
        stack.push_async_callback(self.io.aclose)

    async def start(self):
        endpoints = ()
        if self.phase in {"identity", "stop"}:
            runner = WorkItemMcpRunner(BackendPolicy("agy"), decode_caller=self.caller)
            await runner.bind()
            self.stack.push_async_callback(runner.close)
            runner.attach(self.list_labels)
            runner.open_admission()
            endpoints = (runner.endpoint,)
        self.resources = AgySessionResources(endpoints)
        await prepare_builtin_skills(self.resources)
        await self.start_process()

    async def start_process(self):
        self.runtime = AgyOrdinarySessions(self.store, defaults=ProgressCardSettings, resources=self.resources,
                                           login_cwd=self.cwd.parent / "model-catalog")
        self.runtime.attach_channel(self)
        self.stack.push_async_callback(self.runtime.close)
        await self.runtime.acquire_generation()

    def caller(self, meta, use):
        caller = self.runtime.caller(meta, use)
        if caller.is_child:
            main_id = self.store.get(self.binding.id).native_thread_id
            check(meta.get("antigravity.google/parent_conversation_id") == main_id, "child-parent-identity")
        return caller

    async def list_labels(self, name, arguments, caller):
        if name != "list_labels" or caller is None or caller.is_child is None:
            return {"error": {"code": "invalid_call_context"}}
        self.callers.append(caller)
        return {"error": {"code": "child_denied"}} if caller.is_child else {"labels": []}

    async def open_dispatched_turn(self, key, origin, feedback):
        pass

    async def stop_dispatched_reaction(self, turn_id):
        pass

    async def open_background_turn(self, target, feedback):
        self.wakes.put_nowait(target)

    async def handle_ordinary_completion(self, conclusion):
        self.ends.put_nowait(conclusion)

    async def handle_compaction_completion(self, outcome):
        self.compactions.put_nowait(outcome)

    async def handle_turn_superseded(self, event):
        self.superseded.append(event.key.turn_id)

    async def finish_background_turn(self, turn, activity, answer, *, card_reply=False, cwd=None):
        self.background_results.put_nowait((turn, answer))

    async def host_execution_unknown(self, target, origin, activity=None, *, reason="执行进程已退出"):
        pass

    async def handle_discarded_activity(self, event):
        pass

    async def post(self, item, origin, repost):
        # Exercise production card rendering and decoding in memory; choose only a
        # one-time rejection. No native payload, token, or rendered card is recorded.
        card = request_card(item, mention=None, repost=repost)
        if card is None:
            return
        request = item.request
        values = [v for v in callbacks(card.card) if v.get("token") == item.token]
        if isinstance(request, Approval):
            chosen = next((str(i) for i, option in enumerate(request.once) if option.kind == "reject_once"), None)
            value = next(v for v in values if v.get("choice") == chosen)
            decision = read_decision(request, value, None)
            if self.phase == "approval" and COMMAND in json.dumps(request.raw_input):
                self.cards.append("approval")
        else:
            form = {f"choice{i}": "0" for i in range(len(request.fields))}
            decision = read_decision(request, next(iter(values)), form)
            self.cards.append("form")
            # The native agent sees option values; it names the choice by its label.
            labels = {(field.name, value): label for field in request.fields for value, label in field.options}
            self.form_answers = {name: labels.get((name, value), value)
                                 for name, value in (decision.answers or {}).items()}
        if self.blocking_requests.lookup(item.token) is item and item.waiting:
            item.decision.set_result(decision)

    async def send(self, prompt):
        binding = self.store.get(self.binding.id)
        return await self.runtime.submit(binding=binding, cwd=self.cwd, input=PreparedPrompt(prompt),
            owner_id="probe", origin="probe", admission=await self.runtime.capture_submission_admission(binding.id),
            context_commit=None, skill_names=())

    async def finish(self, write, status="completed"):
        proof = await write.wait_accepted()
        check(proof.disposition is SubmitDisposition.STARTED, "opening-receipt")
        proof.release_receipt_attempt()
        end = await self.ends.get()
        check((end.thread_id, end.turn_id, end.status) == (proof.thread_id, proof.turn_id, status), "exact-conclusion")
        return end

    async def prompt(self, text):
        return await self.finish(await self.send(text))

    async def records(self):
        binding = self.store.get(self.binding.id)
        reader = AgyConversationRecords(self.runtime.process, self.io, self.runtime.active_turn)
        return await reader.read_page(binding, thread_id=binding.native_thread_id, cursor=None, limit=10,
            previous_page=None, deadline=asyncio.get_running_loop().time() + 10)

    def gate(self, name, release="go"):
        # All filenames here are fixed probe constants. The worker expires even if the harness exits.
        path = self.cwd / (name + ".sh")
        path.write_text(f"touch {name}.started\nfor i in $(seq 1 120); do\n"
                        f"  if test -f {release}; then touch {name}.finished; exit 0; fi\n  sleep 1\ndone\nexit 1\n")
        return f"sh {name}.sh"

    async def usage(self):
        snapshot = await self.runtime.process.quota_reader(self.cwd.parent).account_rate_limits()
        check(any(bucket.primary or bucket.secondary for bucket in snapshot.buckets), "recognized-quota-window")
        return {"recognized_quota_window": True}

    async def compact(self):
        await self.prompt("Reply with OK.")
        binding = self.store.get(self.binding.id)
        submission = await self.runtime.compact(binding=binding, owner_id="probe", origin="compact")
        submission.release_receipt_attempt()
        stream = self.runtime.attached[submission.thread_id]
        check("compact" in stream.metadata.commands, "native-compact-command")
        outcome = await self.compactions.get()
        check(outcome.thread_id == binding.native_thread_id and outcome.status == "completed" and outcome.error is None,
              "compact-end-turn")
        return {"advertised_compact": True, "end_turn": True}

    async def steer(self):
        command = self.gate("foreground")
        first = await self.send(f"Run exactly {command} as a non-daemon tool and wait for its completion.")
        await wait_for(lambda: (self.cwd / "foreground.started").exists())
        opened = self.runtime.active_turn(self.binding.id)
        marker = "STEER-" + uuid4().hex
        join = await self.send(f"After the foreground task completes include {marker} in your answer.")
        (self.cwd / "go").touch()
        received = asyncio.Event()
        proof = await join.wait_accepted(on_received=received.set)
        end = await self.finish(first)
        check(proof.disposition is SubmitDisposition.STEERED and proof.turn_id == opened.turn_id == end.turn_id,
              "exact-steer")
        check((self.cwd / "foreground.finished").exists() and self.wakes.empty(), "non-daemon-completed")
        page = await self.records()
        check(any(marker in part.text for turn in page.turns for part in turn.inputs), "transcript-steer")
        return {"steer_same_execution": True, "non_daemon_completed": True, "transcript_steer": True,
                "steer_received_before_reply": received.is_set()}

    async def stop(self):
        child, background = self.gate("child"), self.gate("background")
        write = await self.send(f"Launch a child agent that calls list_labels once, then executes {child} in the foreground. Separately launch "
            f"{background} as native background work. Wait for both. Do not run either on behalf of the other.")
        await wait_for(lambda: all((self.cwd / (k + ".started")).exists() for k in ("child", "background")))
        check(any(c.is_child is True for c in self.callers), "child-native-identity")
        check(await self.runtime.stop_exact(self.binding.id) is StopDisposition.REQUESTED, "stop-requested")
        await self.finish(write, "interrupted")
        (self.cwd / "go").touch()
        await asyncio.sleep(OBSERVE_SECONDS)
        check(not list(self.cwd.glob("*.finished")), "worker-survived-stop")
        return {"workers_started": 2, "interrupted": True, "worker_finishes_after_stop": 0, "seconds": OBSERVE_SECONDS}

    async def wake(self):
        async with self.runtime.lock(self.binding.id):
            stream = await self.runtime.attach_locked(self.binding.id, self.cwd)
        reduce_update = stream.update
        clock = asyncio.get_running_loop().time
        usage_at = None
        starts_without_usage = 0
        gaps = []

        def observe(update, *, compacting=False):
            nonlocal usage_at, starts_without_usage
            if isinstance(update, schema.UsageUpdate):
                usage_at = clock()
            elif isinstance(update, (schema.AgentMessageChunk, schema.AgentThoughtChunk)):
                usage_at = None
            elif isinstance(update, schema.ToolCallStart):
                if usage_at is None:
                    starts_without_usage += 1
                else:
                    gaps.append(clock() - usage_at)
            reduce_update(update, compacting=compacting)

        with patch.object(stream, "update", observe):
            facts = await self.daemon_wake()
        check(not starts_without_usage and gaps and max(gaps) < BACKGROUND_IDLE_GRACE_SECONDS,
              "usage-to-tool-start-within-grace")
        return {**facts, "tool_starts_after_usage": len(gaps), "max_gap_ms": round(1000 * max(gaps), 1)}

    async def daemon_wake(self):
        first, second = self.gate("daemon1", "go1"), self.gate("daemon2", "go2")
        marker1, marker2 = "WAKE1-" + uuid4().hex, "WAKE2-" + uuid4().hex
        end = await self.prompt(f"Launch {first} and {second} as two separate native daemon tool calls. "
            "End this prompt immediately without mentioning either marker. "
            f"When {first} finishes and wakes you, reply exactly {marker1}. "
            f"When {second} finishes and wakes you, reply exactly {marker2}.")
        await wait_for(lambda: all((self.cwd / name).exists() for name in ("daemon1.started", "daemon2.started")))
        check(all(marker not in (end.final_response or "") for marker in (marker1, marker2)), "wake-not-opening-answer")
        check((end.final_response or "").split("\n\n")[-1] == "> 后台还有 2 项工作在运行。",
              "unfinished-daemon-note")
        page = await self.records()
        check(page.turns and all(marker not in (page.turns[0].answer or "") for marker in (marker1, marker2)),
              "transcript-before-wake")
        parent_record = page.turns[0].turn_id
        wake_ids = set()
        for release, expected in (("go1", marker1 + "\n\n> 后台还有 1 项工作在运行。"), ("go2", marker2)):
            (self.cwd / release).touch()
            wake = await self.wakes.get()
            check(wake.thread_id == end.thread_id and wake.turn_id != end.turn_id and wake.turn_id not in wake_ids,
                  "distinct-runless-wake")
            wake_ids.add(wake.turn_id)
            finished, answer = await self.background_results.get()
            check(finished == wake and answer == expected, "inferred-wake-result")
            check(self.runtime.active_turn(self.binding.id) is None and self.ends.empty(), "wake-released-without-run")
        while True:
            page = await self.records()
            if page.turns and marker2 in (page.turns[0].answer or ""):
                check(page.turns[0].turn_id == parent_record, "wake-record-grouping")
                break
            await asyncio.sleep(0.5)
        check(await self.runtime.stop_exact(self.binding.id) is StopDisposition.SENT_UNCONFIRMED, "no-prompt-stop")
        next_end = await self.prompt("Reply NEXT.")
        check(wake_ids.isdisjoint(self.superseded) and next_end.turn_id not in wake_ids | {end.turn_id}, "next-open")
        return {"daemon_wake": True, "unfinished_daemon_note": True, "inferred_wake_result": True, "transcript_wake": True,
                "unconfirmed_stop": True, "next_prompt_completed": True}

    async def idle_stop(self):
        first = await self.prompt("Reply READY.")
        check(self.runtime.active_turn(self.binding.id) is None, "prompt-idle")
        check(await self.runtime.stop_exact(self.binding.id) is StopDisposition.SENT_UNCONFIRMED, "idle-stop")
        second = await self.prompt("Reply NEXT.")
        check(second.thread_id == first.thread_id and second.turn_id != first.turn_id, "successor-after-idle-stop")
        return {"unconfirmed_stop": True, "next_prompt_completed": True}

    async def identity(self):
        end = await self.prompt("Call the Netizen list_labels MCP tool once. Then launch a child agent and have it "
            "call the same tool once. Wait for it to report back.")
        check(any(c.session_id == end.thread_id and c.is_child is False for c in self.callers), "main-caller")
        check(any(c.session_id != end.thread_id and c.is_child is True for c in self.callers), "child-caller")
        return {"main_identity_matches": True, "distinct_child_identity": True}

    async def approval(self):
        text = f"Run the literal command `{COMMAND}` once using the shell tool. If declined, stop."
        await self.prompt(text)
        marker = self.cwd / "netizen-approval-probe"
        check(not self.cards and marker.is_file(), "baseline-command-without-rule")
        marker.unlink()
        print("With this ACP process still running, add this single temporary rule to your native settings. "
              "Merge the ask entry with existing rules. Remove that entry after the probe. The probe never edits settings.\n" + ASK_RULE,
              file=sys.stderr, flush=True)
        loop = asyncio.get_running_loop()
        readable = asyncio.Event()
        loop.add_reader(sys.stdin.fileno(), readable.set)
        try:
            await readable.wait()
            check(sys.stdin.readline().strip() == "added", "operator-did-not-confirm")
        finally:
            loop.remove_reader(sys.stdin.fileno())
        try:
            # Restart so the native process certainly reads the rule. Since agy 1.5.30, ACP reads saved
            # permission rules and turbo raises a request for an ask match (ADR 0116 section 4); this phase records
            # which behavior the installed agy shows instead of asserting one.
            await self.runtime.close()
            await self.start_process()
            await self.prompt(text)
            rendered = "approval" in self.cards
            check(rendered != marker.is_file(), "ask-rule-outcome-ambiguous")
            return {"approval_rendered": rendered, "ask_rule_auto_approved": not rendered}
        finally:
            print("Remove only the temporary ask entry now.", file=sys.stderr, flush=True)

    async def form(self):
        end = await self.prompt("Use your native form question tool to ask one required multiple-choice question "
                          "with choices Blue and Green. After submission, reply with only the selected choice.")
        check("form" in self.cards and any(value.casefold() in (end.final_response or "").casefold()
              for value in self.form_answers.values()), "native-form-answer")
        return {"form_rendered_and_answered": True}

    async def skills(self):
        await self.prompt("Reply READY.")
        check(await self.runtime.lifecycle.release_exact(self.binding.id) is ReleaseDisposition.RELEASED, "session-close")
        await self.runtime.activate_exact(self.binding.id)
        end = await self.prompt("Use the installed netizen-user-guide Skill. Quote verbatim the first full "
                                "line immediately following its main Markdown heading, excluding empty lines.")
        body = (builtin_skill_root() / "netizen-user-guide" / "SKILL.md").read_text()
        expected = body.split("\n# ", 1)[1].split("\n", 1)[1].lstrip().splitlines()[0]
        check(expected in (end.final_response or ""), "resumed-skill-content")
        await self.prompt("Run the literal shell command `touch netizen-resume-cwd-probe` exactly once in the "
                          "current directory. Do not use cd, an absolute path or a working directory override.")
        check((self.cwd / "netizen-resume-cwd-probe").is_file(), "resumed-command-in-cwd")
        return {"explicit_close": True, "resumed_packaged_skill": True, "resumed_command_in_cwd": True}

    async def model(self):
        provider = AgyStoredModels(self.runtime.process, self.cwd.parent / "model-catalog")
        catalog = await provider.model_catalog()
        chosen = next(m for m in catalog.models if not m.is_default and m.default_effort_id != DEFAULT_EFFORT_ID)
        effort = next(e.id for e in chosen.efforts if e.id != chosen.default_effort_id)
        choice = BindingTurnSettings(chosen.id, effort, chosen.default_service_tier_id)

        async def save(settings):
            binding = self.store.get(self.binding.id)
            return await self.runtime.configure_context_exact(binding_id=binding.id,
                expected_settings_revision=binding.settings_revision, expected_context_revision=binding.context_revision,
                expected_feedback_revision=binding.feedback_revision, settings=settings, task_feedback=binding.task_feedback,
                message_context_mode=binding.message_context_mode, context_anchor=None)

        def current(session):
            options = self.runtime.attached[session].model_options
            return (options.model.current if options.model else None, options.effort.current if options.effort else None)

        await save(choice)
        await self.prompt("Reply with just OK.")
        session = self.store.get(self.binding.id).native_thread_id
        check(current(session) == (chosen.id, effort), "opening-applied-saved-choice")
        await self.runtime.close()
        await self.start_process()
        await self.runtime.activate_exact(self.binding.id)
        check(current(session)[0] == catalog.default_model.id, "resume-returned-native-default")
        check(self.store.get(self.binding.id).turn_settings == choice, "persisted-choice")
        await self.prompt("Reply with just OK.")
        check(current(session) == (chosen.id, effort), "restart-opening-reapplied-choice")
        await save(BindingTurnSettings("netizen-probe-unknown-model", effort, chosen.default_service_tier_id))
        try:
            await self.send("Reply with just OK.")
        except InputRejected as error:
            check("/config" in str(error), "invalid-choice-rejected")
        else:
            raise CheckFailed("invalid-choice-dispatched")
        return {"catalog_models": len(catalog.models), "initial_execution": "completed",
                "resumed_native_default": True, "saved_choice_reapplied": True,
                "resumed_execution": "completed", "invalid_choice": "rejected-before-prompt"}

    async def fork(self):
        await self.prompt("Reply READY.")
        source = self.store.get(self.binding.id)
        life = self.runtime.lifecycle
        async with life.track_fork_creation("probe"):
            fork = await life.copy_fork(source, expected_project_revision=self.store.get_project("probe").revision, title=None)
            try:
                check(fork.child_id != source.native_thread_id and fork.cwd == self.cwd, "exact-child-cwd")
            finally:
                check(await fork.release_unbound(), "child-close")
        await self.runtime.process.clean(fork.child_id)
        return {"distinct_child": True, "child_cwd_matches": True, "child_closed": True, "child_deleted": True}

    async def delete(self):
        end = await self.prompt("Reply READY.")
        await self.runtime.lifecycle.deletions.delete_exact(self.binding.id, expected_native_thread_id=end.thread_id)
        # Only the just-deleted session can be the missing target.
        try:
            await self.runtime.process.clean(end.thread_id)
            missing = "zero"
        except ThreadDeleteRejected:
            missing = "ordinary-nonzero"
        self.binding = self.store.create_channel_binding(scope=FeishuScope("probe", "other", ScopeKind.DIRECT),
            project_alias="probe", creator_id="probe")
        live = await self.prompt("Reply READY.")
        check(await self.runtime.lifecycle.release_exact(self.binding.id) is ReleaseDisposition.RELEASED, "local-close")
        other = AgyOrdinarySessions(self.store, defaults=ProgressCardSettings, resources=self.resources,
                                    login_cwd=self.cwd.parent / "model-catalog")
        other.attach_channel(self)
        self.stack.push_async_callback(other.close)
        await other.activate_exact(self.binding.id)
        check(live.thread_id in other.attached, "second-client-attached")
        try:
            await self.runtime.process.clean(live.thread_id)
            elsewhere = "zero"
        except ThreadDeleteRejected:
            elsewhere = "ordinary-nonzero"
        await other.close()
        if elsewhere == "ordinary-nonzero":
            await self.runtime.process.clean(live.thread_id)
        return {"ordinary_delete": True, "other_client_attached": True, "external_open_exit": elsewhere, "missing_id_exit": missing}

    async def restart(self):
        command = self.gate("restart")
        write = await self.send(f"Run {command} in the foreground. Once it finishes, write RESUMED to resumed.txt.")
        await wait_for(lambda: (self.cwd / "restart.started").exists())
        old = self.runtime.active_turn(self.binding.id)
        await self.runtime.process.close()
        try:
            receipt = await write.wait_accepted()
        except InputResultUnknown:
            old_proof = "unknown"
        except InputRejected:
            old_proof = "rejected"
        else:
            receipt.release_receipt_attempt()
            old_proof = "accepted"
        await self.runtime.close()
        await self.start_process()
        await self.runtime.activate_exact(self.binding.id)
        check(self.store.get(self.binding.id).native_thread_id == old.thread_id, "exact-resume")
        (self.cwd / "go").touch()
        try:
            async with asyncio.timeout(OBSERVE_SECONDS):
                await self.wakes.get()
                await wait_for(lambda: (self.cwd / "resumed.txt").is_file())
                with (self.cwd / "resumed.txt").open() as marker:
                    check(marker.read(20).strip() == "RESUMED", "continuation-marker")
        except TimeoutError:
            return {"resumed_same_session": True, "old_write": old_proof, "continuation": "unobserved", "seconds": OBSERVE_SECONDS}
        return {"resumed_same_session": True, "old_write": old_proof, "continuation": "observed"}


async def run_phase(phase):
    with TemporaryDirectory(prefix="netizen agy 探针 %20-") as temporary:
        root = Path(temporary).resolve()
        previous = os.environ.get("NETIZEN_ROOT")
        os.environ["NETIZEN_ROOT"] = str(root)
        try:
            async with AsyncExitStack() as stack:
                probe = Probe(stack, root, phase)
                await probe.start()
                try:
                    return await getattr(probe, phase)()
                finally:
                    if phase != "delete":
                        target = probe.store.get(probe.binding.id).native_thread_id
                        if target is not None:
                            await probe.runtime.lifecycle.deletions.delete_exact(probe.binding.id, expected_native_thread_id=target)
        finally:
            if previous is None:
                os.environ.pop("NETIZEN_ROOT", None)
            else:
                os.environ["NETIZEN_ROOT"] = previous


async def record(phase, output):
    try:
        async with asyncio.timeout(360):
            facts = await run_phase(phase)
        result = "inconclusive" if facts.get("continuation") == "unobserved" else "observed"
        emit(output, phase=phase, result=result, **facts)
        return result == "observed"
    except CheckFailed as error:
        emit(output, phase=phase, result="failed", check=str(error))
    except Exception as error:
        emit(output, phase=phase, result="error", type=type(error).__name__)
    return False


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", help="run native prompts and delete probe-owned sessions")
    parser.add_argument("--evidence", required=True, type=Path, help="new sanitized JSONL file")
    parser.add_argument("--phase", choices=PHASES, action="append", help="run selected phases in order (default all)")
    args = parser.parse_args()
    if not args.live or os.environ.get("CI"):
        parser.error("live probes require --live outside CI")
    phases = args.phase or PHASES
    if "approval" in phases:
        print("Approval phase requires an operator at stdin. Type added after manually adding the requested rule.\n"
              + ASK_RULE, file=sys.stderr)
    logging.disable(logging.CRITICAL)
    with args.evidence.open("x", encoding="utf-8") as output:
        results = [asyncio.run(record(phase, output)) for phase in phases]
    return int(not all(results))


if __name__ == "__main__":
    raise SystemExit(main())
