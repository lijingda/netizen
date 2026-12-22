from __future__ import annotations

import asyncio
import os
from functools import partial
from pathlib import Path
from types import SimpleNamespace
import subprocess
import tempfile
import unittest
from unittest.mock import patch


from netizen_cli.session_providers import SessionDirectory, StatusSource
from netizen_cli.config_file import ConfigFileSnapshot
from netizen_cli.bindings import BindingNotFound, BindingStore, SideTopicState
from netizen_cli.backends import BackendPolicy, BackendDeclaration, CapabilityItem
from netizen_cli.session_handoffs import SessionHandoffs
from netizen_cli.domain import FeishuScope, ScopeKind
from netizen_cli.management import InstanceManagementService, ScopeCoordinator
from netizen_cli.projects import ProjectRegistry
from netizen_cli.worktrees.errors import WorktreeError
from netizen_cli.worktrees.git import GitError, WorktreeGit, WorktreeState
from netizen_cli.worktrees.models import WorktreeConflict
from netizen_cli.worktrees.removal import IdleWorktreeRemoval
from netizen_cli.worktrees.settings import WorktreeSettings, WorktreeSettingsService
from tests.support.codex_policy import CODEX_POLICY


class WorktreeRuntime:
    native_delete_available = True

    def __init__(self, store):
        self.store = store
        self.busy = set()
        self.delete_calls = []
        self.fail_delete = None
        self.live_sides = []

    async def binding_pointer_changed(self, previous, current):
        pass

    async def worktree_usage(self, binding_id):
        binding = self.store.get(binding_id)
        return {"cwd": binding.working_cwd or self.store.get_project(binding.project_alias).cwd,
                "status": "active" if binding_id in self.busy else "idle"}

    def project_side_snapshots(self, alias):
        return ()

    def worktree_side_snapshots(self, root):
        return tuple(side for side in self.live_sides if side.cwd.is_relative_to(root))

    def side_snapshot_exact(self, side_id):
        return None

    def project_has_fork_creation(self, alias):
        return False

    async def delete_exact(self, binding_id, *, expected_native_thread_id):
        self.delete_calls.append(binding_id)
        if binding_id == self.fail_delete:
            raise RuntimeError("synthetic native failure")
        binding = self.store.get(binding_id)
        if binding.native_thread_id != expected_native_thread_id:
            raise RuntimeError("native identity changed")
        return self.store.delete_binding(binding_id)


class SlowGit(WorktreeGit):
    """Run real Git, first delaying the named subcommands inside the same process group."""

    def __init__(self, slow, *, delay, timeout=15.0):
        super().__init__(timeout=timeout)
        self.slow, self.delay, self.delayed = slow, delay, []

    async def _run(self, cwd, *args, **kwargs):
        name = args[1] if args[0] == "worktree" else args[0]
        if name not in self.slow:
            # Undelayed commands keep the production limit, so a slow host cannot fail them.
            return await super()._run(cwd, *args, **{**kwargs, "deadline": asyncio.get_running_loop().time() + 15})
        self.delayed.append(name)
        spawn = asyncio.create_subprocess_exec

        async def delayed(*command, **options):
            return await spawn("/bin/sh", "-c", 'sleep "$0"; exec "$@"', str(self.delay), *command, **options)

        with patch("netizen_cli.worktrees.git.asyncio.create_subprocess_exec", delayed):
            return await super()._run(cwd, *args, **kwargs)


class WorktreeServiceTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="netizen-worktree-service-")
        self.root = Path(self.temp.name).resolve()
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.git("init", "-b", "main")
        self.git("config", "user.email", "test@example.invalid")
        self.git("config", "user.name", "Worktree Test")
        (self.repo / "tracked.txt").write_text("committed")
        self.git("add", ".")
        self.git("commit", "-m", "initial")
        self.store = BindingStore(self.root / "channel.sqlite3")
        self.projects = ProjectRegistry(store=self.store, project_root=self.root, projects={"repo": self.repo})
        self.runtime = WorktreeRuntime(self.store)
        self.management = InstanceManagementService(bindings=self.store, projects=self.projects,
            runtime=self.runtime, directory=SessionDirectory(), status_source=StatusSource(self.fail), scope_coordinator=ScopeCoordinator(),
            policy=CODEX_POLICY)
        self.service = self.management.enable_worktrees(settings=WorktreeSettingsService(default_root=self.root / "managed"))
        self.scope = FeishuScope("app", "chat", ScopeKind.DIRECT)

    async def asyncTearDown(self):
        await self.management.close()
        await self.store.aclose()
        self.temp.cleanup()

    def git(self, *args):
        env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
        return subprocess.run(["git", "-C", str(self.repo), *args], check=True, capture_output=True, env=env).stdout

    async def resource(self, **kwargs):
        return await self.service.create(project_alias="repo", **kwargs)

    async def binding(self, resource, native=None):
        result = await self.management.create_current_binding(scope=self.scope, creator_id="user",
            project_alias="repo", worktree_id=resource["id"])
        if native:
            self.store.assign_native_thread_id(result.binding.id, native)
        return self.store.get(result.binding.id)

    async def test_create_query_select_and_shared_lazy_directory(self):
        resource = await self.resource()
        first = await self.binding(resource)
        second = await self.binding(resource)
        self.assertNotEqual(first.id, second.id)
        self.assertIsNone(first.native_thread_id)
        self.assertEqual(first.working_cwd, resource["cwd"])
        self.assertEqual(first.worktree_id, second.worktree_id)
        page = await self.service.query(project_alias="repo")
        self.assertEqual(page["items"][0]["associatedSessionCount"], 2)
        self.assertTrue(page["items"][0]["available"])
        self.assertIsNone(page["items"][0]["branch"])

    async def test_create_keeps_root_and_fetch_from_one_settings_snapshot(self):
        self.git("remote", "add", "origin", str(self.repo))
        config = self.root / "config.yaml"
        config.write_text("{}\n")
        settings = WorktreeSettingsService(default_root=self.root / "managed",
            config_snapshot=ConfigFileSnapshot.read(config))
        self.service._settings = settings
        newer = WorktreeSettings(self.root / "updated", True)
        snapshot = settings.snapshot

        def capture_then_update():
            captured = snapshot()
            settings.update(newer, expected_revision=captured[1])
            return captured

        with patch.object(self.service._git, "create", wraps=self.service._git.create) as create:
            with patch.object(settings, "snapshot", side_effect=capture_then_update):
                first = await self.resource()
            second = await self.resource()

        self.assertEqual(Path(first["root"]).parent, self.root / "managed")
        self.assertEqual(Path(second["root"]).parent, newer.root)
        self.assertEqual([call.kwargs["fetch"] for call in create.await_args_list], [False, True])

    async def test_new_binding_failure_keeps_ready_resource_with_receipt(self):
        with patch.object(self.store, "create_channel_binding", side_effect=RuntimeError("binding failed")):
            with self.assertRaises(WorktreeError) as caught:
                await self.management.create_current_binding(scope=self.scope, creator_id="user",
                    project_alias="repo", worktree_create={"mode": "detached", "ref": "HEAD"})
        self.assertEqual(caught.exception.code, "session_creation_failed")
        resource = caught.exception.details["worktree"]
        self.assertTrue(Path(resource["cwd"]).is_dir())
        self.assertEqual(self.store.worktrees.get(resource["id"]).creation_state, "ready")
        self.assertEqual((await self.binding(resource)).working_cwd, resource["cwd"])

    async def test_git_unknown_retains_visible_registration_without_adoption(self):
        original = self.service._git.create
        async def uncertain(*args, **kwargs):
            await original(*args, **kwargs)
            raise GitError("create", "sensitive remote stderr", outcome="unknown")
        with patch.object(self.service._git, "create", uncertain):
            with self.assertRaises(WorktreeError) as caught:
                await self.resource()
        self.assertEqual(caught.exception.code, "outcome_unknown")
        self.assertNotIn("sensitive", str(caught.exception))
        resource = caught.exception.details["worktree"]
        self.assertTrue(Path(resource["root"]).is_dir())
        self.assertEqual((await self.service.query())["items"][0]["state"], "unknown")
        self.assertFalse((await self.service.preview_delete(resource["id"]))["safe"])

    async def test_preparation_failures_do_not_leave_managed_resource_receipts(self):
        for options in ({"ref": "missing-ref"}, {"mode": "new", "branch": "bad..name"},
                        {"mode": "existing", "branch": "main"}, {"mode": "new", "branch": "main"}):
            with self.subTest(options=options), self.assertRaises(WorktreeError) as raised:
                await self.resource(**options)
            self.assertEqual(raised.exception.code, "unavailable")
            self.assertNotIn("worktree", raised.exception.details)
            self.assertEqual((await self.service.query())["items"], [])
            self.assertEqual(tuple((self.root / "managed").iterdir()), ())
            self.assertEqual((await self.store.preview_project_delete("repo")).worktrees, ())

    async def test_reset_not_started_does_not_discard_successful_add_receipt(self):
        original = self.service._git._run
        async def fail_reset(cwd, *args, **kwargs):
            if args[0] == "reset":
                raise GitError("reset", "process could not start", outcome="not_started")
            return await original(cwd, *args, **kwargs)
        with patch.object(self.service._git, "_run", side_effect=fail_reset):
            with self.assertRaises(WorktreeError) as raised:
                await self.resource()
        self.assertEqual(raised.exception.code, "outcome_unknown")
        resource = raised.exception.details["worktree"]
        self.assertTrue((Path(resource["root"]) / ".git").is_file())
        self.assertEqual(self.store.worktrees.get(resource["id"]).creation_state, "unknown")

    async def test_unstarted_checkout_discards_receipt_without_rolling_back_fetch(self):
        self.git("remote", "add", "origin", str(self.repo))
        self.service._settings = WorktreeSettingsService(WorktreeSettings(fetch_before_create=True),
            default_root=self.root / "managed")
        with self.assertRaises(WorktreeError) as raised:
            await self.resource(ref="missing-ref-after-fetch")
        self.assertEqual(raised.exception.code, "unavailable")
        self.assertEqual((await self.service.query())["items"], [])
        self.assertEqual(self.git("rev-parse", "refs/remotes/origin/main"), self.git("rev-parse", "HEAD"))

    async def test_slow_git_changes_use_the_operation_budget_not_the_single_command_limit(self):
        # The delayed changes each need longer than the 0.3 s single-command limit.
        self.service._git = SlowGit({"fetch", "add", "reset", "remove"}, delay=0.6, timeout=0.3)
        self.service._settings = WorktreeSettingsService(WorktreeSettings(fetch_before_create=True),
                                                         default_root=self.root / "managed")
        resource = await self.resource()
        self.assertEqual((resource["creationState"], resource["state"]), ("ready", "ready"))
        self.assertTrue((Path(resource["root"]) / "tracked.txt").is_file())
        preview = await self.service.preview_delete(resource["id"])
        deleted = await self.service.delete(resource["id"], expected_fingerprint=preview["fingerprint"])
        self.assertTrue(deleted["deleted"], deleted)
        self.assertFalse(Path(resource["root"]).exists())
        self.assertEqual(self.service._git.delayed, ["fetch", "add", "reset", "remove"])

    async def test_budget_exhausted_before_checkout_leaves_no_registration(self):
        # "config" is the last read before Git starts to add the worktree.
        for command in ("fetch", "config"):
            with self.subTest(command=command):
                self.service._git = SlowGit({command}, delay=30)
                self.service._settings = WorktreeSettingsService(WorktreeSettings(fetch_before_create=True),
                                                                 default_root=self.root / "managed")
                with (patch("netizen_cli.worktrees.service._MUTATION_SECONDS", 4.0),
                      patch("netizen_cli.worktrees.service._GIT_SETTLE_SECONDS", 2.0),
                      self.assertRaises(WorktreeError) as raised):
                    await self.resource()
                self.assertEqual(self.service._git.delayed, [command])
                self.assertEqual(raised.exception.code, "unavailable")
                self.assertEqual(self.store.worktrees.list_for_project("repo"), ())

    async def test_changed_reservation_is_retained_when_unstarted_cleanup_is_rejected(self):
        with patch.object(self.store.worktrees, "discard_unstarted", side_effect=WorktreeConflict("changed")):
            with self.assertRaises(WorktreeError) as raised:
                await self.resource(ref="missing-ref")
        self.assertEqual(raised.exception.code, "outcome_unknown")
        resource = raised.exception.details["worktree"]
        self.assertEqual(self.store.worktrees.get(resource["id"]).creation_state, "unknown")

    async def test_cancelled_or_timed_out_creation_retains_unconfirmed_receipt(self):
        started = asyncio.Event()
        async def blocked(*args, **kwargs):
            started.set()
            await asyncio.Event().wait()
        with patch.object(self.service._git, "create", side_effect=blocked):
            task = asyncio.create_task(self.resource())
            await asyncio.wait_for(started.wait(), timeout=2)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        with patch.object(self.service._git, "create", side_effect=TimeoutError):
            with self.assertRaises(WorktreeError) as raised:
                await self.resource()
        self.assertEqual(raised.exception.code, "outcome_unknown")
        rows = (await self.service.query())["items"]
        self.assertEqual(len(rows), 2)
        self.assertTrue(all(row["creationState"] == "unknown" for row in rows))

    async def test_non_git_hides_options_but_missing_directory_is_not_non_git(self):
        plain = self.root / "plain"
        plain.mkdir()
        self.projects.register(alias="plain", path=str(plain), create_directory=False)
        self.assertFalse((await self.service.options(project_alias="plain"))["isGit"])
        plain.rmdir()
        with self.assertRaises(WorktreeError) as caught:
            await self.service.options(project_alias="plain")
        self.assertNotEqual(caught.exception.code, "not_git")

    async def test_options_and_creation_eligibility_never_enumerate_branch_candidates(self):
        resource = await self.resource()
        with patch.object(self.service._git, "default_base", side_effect=AssertionError("agent-only default")), \
             patch.object(self.service._git, "list_branches", side_effect=TimeoutError) as branches:
            creation = await self.service.creation_options(project_alias="repo")
            options = await self.service.options(project_alias="repo")
        branches.assert_not_awaited()
        self.assertEqual(creation, {"projectAlias": "repo", "projectRevision": 1, "isGit": True})
        self.assertNotIn("branches", options)
        self.assertEqual([item["id"] for item in options["items"]], [resource["id"]])

    async def test_keep_sessions_delete_retains_cwd_and_history_identity(self):
        resource = await self.resource()
        binding = await self.binding(resource, "native-kept")
        preview = await self.service.preview_delete(resource["id"])
        self.assertTrue(preview["safe"], preview)
        result = await self.service.delete(resource["id"], expected_fingerprint=preview["fingerprint"])
        self.assertTrue(result["deleted"])
        self.assertFalse(Path(resource["root"]).exists())
        retained = self.store.get(binding.id)
        self.assertEqual(retained.native_thread_id, "native-kept")
        self.assertEqual(retained.working_cwd, resource["cwd"])
        self.assertIsNone(retained.worktree_id)
        self.assertEqual(self.runtime.delete_calls, [])

    async def test_cascade_deletes_exact_shared_sessions_not_creator(self):
        origin = self.store.create_channel_binding(scope=self.scope, creator_id="user", project_alias="repo")
        resource = await self.resource(origin_binding_id=origin.id)
        first = await self.binding(resource, "native-one")
        second = await self.binding(resource)
        self.runtime.busy.add(first.id)  # Default removal delegates selected sessions to native delete.
        preview = await self.service.preview_delete(resource["id"], delete_sessions=True)
        result = await self.service.delete(resource["id"], delete_sessions=True,
                                          expected_fingerprint=preview["fingerprint"])
        self.assertTrue(result["deleted"])
        self.assertCountEqual(self.runtime.delete_calls, [first.id, second.id])
        self.assertEqual(self.store.get(origin.id).project_alias, origin.project_alias)
        self.assertIsNone(self.store.get(origin.id).worktree_id)

    async def test_dirty_or_active_worktree_refuses_delete(self):
        resource = await self.resource()
        binding = await self.binding(resource)
        preview = await self.service.preview_delete(resource["id"])
        self.runtime.busy.add(binding.id)
        with self.assertRaises(WorktreeError):
            await self.service.delete(resource["id"], expected_fingerprint=preview["fingerprint"])
        self.assertTrue(Path(resource["root"]).is_dir())
        self.runtime.busy.clear()
        (Path(resource["root"]) / "local.txt").write_text("keep")
        self.assertFalse((await self.service.preview_delete(resource["id"], delete_sessions=True))["safe"])


    async def test_delete_cascade_choice_and_inventory_are_sealed(self):
        resource = await self.resource()
        preview = await self.service.preview_delete(resource["id"])
        with self.assertRaises(WorktreeError):
            await self.service.delete(resource["id"], delete_sessions=True,
                                      expected_fingerprint=preview["fingerprint"])
        await self.binding(resource)
        with self.assertRaises(WorktreeError):
            await self.service.delete(resource["id"], expected_fingerprint=preview["fingerprint"])
        self.assertTrue(Path(resource["root"]).is_dir())

    async def test_project_delete_can_keep_or_cascade_worktrees(self):
        resource = await self.resource()
        await self.binding(resource)
        preview = await self.management.preview_project_delete(alias="repo", expected_revision=1,
            deadline=asyncio.get_running_loop().time() + 10)
        result = await self.management.delete_project(alias="repo", expected_revision=1,
            expected_inventory_fingerprint=preview.fingerprint)
        self.assertTrue(result.deleted)
        self.assertTrue(Path(resource["root"]).is_dir())
        self.assertTrue((await self.service.query())["items"][0]["orphaned"])
        self.projects.register(alias="repo", path=str(self.repo), create_directory=False)
        self.assertEqual((await self.service.options(project_alias="repo"))["items"], [])
        second = await self.resource()
        project = self.store.get_project("repo")
        preview = await self.management.preview_project_delete(alias="repo", expected_revision=project.revision,
            delete_worktrees=True, deadline=asyncio.get_running_loop().time() + 10)
        result = await self.management.delete_project(alias="repo", expected_revision=project.revision,
            expected_inventory_fingerprint=preview.fingerprint, delete_worktrees=True)
        self.assertTrue(result.deleted, result)
        self.assertEqual(result.deleted_worktree_count, 1)
        self.assertFalse(Path(second["root"]).exists())
        self.assertTrue(Path(resource["root"]).is_dir())

    async def test_attached_usage_blocks_worktree_and_project_before_first_session_write(self):
        await self.management.close()
        attached = set()
        held = False
        associated = []
        async def read_usage(binding_id):
            binding = self.store.get(binding_id)
            if held:
                for candidate in associated:
                    with self.assertRaises(WorktreeConflict):
                        self.store.worktrees.require_binding_not_deleting(candidate.id)
            return {"cwd": binding.working_cwd or str(self.repo), "status": "unknown" if binding_id in attached else "idle"}

        unbound = set()
        handoffs = SessionHandoffs(workspace=SimpleNamespace(worktree_usage=read_usage),
                                    removal=partial(IdleWorktreeRemoval, unbound_usage=unbound.__contains__))
        declaration = BackendDeclaration("sample", "Sample", frozenset({CapabilityItem.WORKTREES, CapabilityItem.PROJECT_DELETE, CapabilityItem.DELETE}))
        self.management = InstanceManagementService(bindings=self.store, projects=self.projects, runtime=self.runtime,
            directory=SessionDirectory(), status_source=StatusSource(self.fail), scope_coordinator=ScopeCoordinator(), handoffs=handoffs, policy=BackendPolicy("sample", declaration=declaration))
        self.service = self.management.enable_worktrees(settings=WorktreeSettingsService(default_root=self.root / "managed"))
        creator = self.store.create_channel_binding(scope=self.scope, creator_id="user", project_alias="repo")
        first = await self.resource()
        second = await self.resource(origin_binding_id=creator.id)
        unused = await self.service.preview_delete(first["id"], delete_sessions=True)
        self.assertEqual(unused["bindings"], [])
        unbound.add(Path(first["root"]))
        with self.assertRaises(WorktreeError) as blocked:
            await self.service.delete(first["id"], delete_sessions=True, expected_fingerprint=unused["fingerprint"])
        self.assertEqual(blocked.exception.code, "unsafe_delete")
        self.assertTrue(Path(first["root"]).exists())
        unbound.clear()
        associated.extend([await self.binding(first, "one"), await self.binding(second, "two")])
        nested = self.store.create_channel_binding(scope=self.scope, creator_id="user", project_alias="repo",
                                                  working_cwd=str(Path(second["root"]) / "sub"))
        route = self.store.create_side_topic(app_id="app", chat_id="chat", source_message_id="message",
            parent_binding_id=associated[0].id, creator_id="user", requires_mention=False)
        self.store.set_side_topic_root(route.id, "root")
        self.store.open_side_topic(route.id, "topic")
        async def preview_project():
            return await self.management.preview_project_delete(alias="repo", expected_revision=self.store.get_project("repo").revision,
                deadline=asyncio.get_running_loop().time() + 10, delete_worktrees=True)

        grant = await preview_project()
        one = await self.service.preview_delete(second["id"], delete_sessions=True)
        for binding in (associated[1], creator, nested):
            attached.add(binding.id)
            self.assertFalse((await self.service.preview_delete(second["id"], delete_sessions=True))["safe"])
            with self.assertRaises(WorktreeError):
                await preview_project()
            with self.assertRaises(WorktreeError) as caught:
                await self.service.delete(second["id"], delete_sessions=True, expected_fingerprint=one["fingerprint"])
            self.assertEqual(caught.exception.code, "unsafe_delete")
            attached.clear()
        attached.add(associated[1].id)
        held = True
        result = await self.management.delete_project(alias="repo", expected_revision=grant.project.revision,
            expected_inventory_fingerprint=grant.fingerprint, delete_worktrees=True)
        self.assertEqual((result.code, result.deleted_session_count, result.deleted_worktree_count), ("unsafe_delete", 0, 0))
        self.assertEqual(self.runtime.delete_calls, [])
        self.assertEqual(self.store.get_side_topic(route.id).state, SideTopicState.OPEN)
        for binding in associated:
            self.store.worktrees.require_binding_not_deleting(binding.id)
        held = False
        attached.clear()  # The owner explicitly released the native attachment.
        grant = await preview_project()
        result = await self.management.delete_project(alias="repo", expected_revision=grant.project.revision,
            expected_inventory_fingerprint=grant.fingerprint, delete_worktrees=True)
        self.assertEqual((result.code, result.deleted_worktree_count), ("deleted", 2))
        self.assertEqual(self.store.get_side_topic(route.id).state, SideTopicState.EXPIRED)

    async def test_lazy_admission_is_checked_under_delete_reservation(self):
        resource = await self.resource()
        binding = await self.binding(resource)
        preview = await self.service.preview_delete(resource["id"])
        original = self.runtime.worktree_usage
        async def in_flight(binding_id):
            with self.assertRaises(WorktreeConflict):
                self.store.worktrees.require_binding_not_deleting(binding_id)
            return {"cwd": resource["cwd"], "status": "active"}
        with patch.object(self.runtime, "worktree_usage", in_flight):
            with self.assertRaises(WorktreeError):
                await self.service.delete(resource["id"], expected_fingerprint=preview["fingerprint"])
        self.assertTrue(Path(resource["root"]).is_dir())
        self.store.worktrees.require_binding_not_deleting(binding.id)
        self.assertEqual((await original(binding.id))["status"], "idle")

    async def test_list_timeout_is_unknown_not_clean_or_missing(self):
        resource = await self.resource()
        async def slow(record):
            await asyncio.Event().wait()
        with patch.object(self.service, "_state", slow):
            result = await self.service.query(deadline=asyncio.get_running_loop().time() + 0.1)
        self.assertEqual(result["items"][0]["state"], "unknown")
        self.assertFalse(result["items"][0]["available"])
        self.assertEqual(result["items"][0]["id"], resource["id"])

    async def test_partial_native_delete_keeps_directory_and_exact_remaining_sessions(self):
        resource = await self.resource()
        await self.binding(resource, "native-one")
        await self.binding(resource, "native-two")
        first, second = self.store.worktrees.bindings(resource["id"])
        self.runtime.fail_delete = second.id
        preview = await self.service.preview_delete(resource["id"], delete_sessions=True)
        result = await self.service.delete(resource["id"], delete_sessions=True,
                                          expected_fingerprint=preview["fingerprint"])
        self.assertFalse(result["deleted"])
        self.assertEqual(result["deletedSessionCount"], 1)
        self.assertEqual(result["remainingSessionCount"], 1)
        self.assertTrue(Path(resource["root"]).is_dir())
        with self.assertRaises(BindingNotFound):
            self.store.get(first.id)
        self.assertEqual(self.store.get(second.id).native_thread_id, second.native_thread_id)
        self.runtime.fail_delete = None
        preview = await self.service.preview_delete(resource["id"], delete_sessions=True)
        result = await self.service.delete(resource["id"], delete_sessions=True,
                                          expected_fingerprint=preview["fingerprint"])
        self.assertTrue(result["deleted"])

    async def test_git_remove_failure_does_not_restore_successful_session_deletion(self):
        resource = await self.resource()
        binding = await self.binding(resource, "native-one")
        preview = await self.service.preview_delete(resource["id"], delete_sessions=True)
        with patch.object(self.service._git, "remove", side_effect=GitError("remove", "sensitive", outcome="unknown")):
            result = await self.service.delete(resource["id"], delete_sessions=True,
                                              expected_fingerprint=preview["fingerprint"])
        self.assertFalse(result["deleted"])
        self.assertEqual(result["code"], "outcome_unknown")
        self.assertEqual(result["deletedSessionCount"], 1)
        self.assertTrue(Path(resource["root"]).is_dir())
        self.assertEqual(self.store.worktrees.binding_count(resource["id"]), 0)
        with self.assertRaises(BindingNotFound):
            self.store.get(binding.id)

    async def test_disabled_project_resource_is_visible_but_unavailable(self):
        resource = await self.resource()
        project = self.store.get_project("repo")
        self.store.set_project_enabled(alias="repo", enabled=False, expected_revision=project.revision)
        item = (await self.service.query())["items"][0]
        self.assertEqual(item["id"], resource["id"])
        self.assertFalse(item["orphaned"])
        self.assertFalse(item["available"])

    async def test_browse_distinguishes_changed_worktree_identity_from_unknown_state(self):
        resource = await self.resource()
        project = self.store.get_project("repo")
        self.store.set_project_enabled(alias="repo", enabled=False, expected_revision=project.revision)
        record = await self.service.resolve_for_browse(project_alias="repo", worktree_id=resource["id"])
        self.assertEqual(record.cwd, resource["cwd"])
        for status, code in (("missing", "root_changed"), ("replaced", "root_changed"),
                             ("unknown", "unavailable")):
            with self.subTest(status=status), \
                    patch.object(self.service, "_state", return_value=WorktreeState(status)), \
                    self.assertRaises(WorktreeError) as caught:
                await self.service.resolve_for_browse(project_alias="repo", worktree_id=resource["id"])
            self.assertEqual(caught.exception.code, code)

    async def test_browse_invalidates_missing_registration_and_delete_reservations(self):
        resource = await self.resource()
        for alias, worktree_id in (("missing", resource["id"]), ("repo", "missing")):
            with self.subTest(alias=alias, worktree_id=worktree_id), self.assertRaises(WorktreeError) as caught:
                await self.service.resolve_for_browse(project_alias=alias, worktree_id=worktree_id)
            self.assertEqual(caught.exception.code, "root_changed")

        snapshot = self.store.worktrees.preview_delete(resource["id"])
        self.store.worktrees.reserve_delete(resource["id"], expected_fingerprint=snapshot.fingerprint)
        try:
            with self.assertRaises(WorktreeError) as caught:
                await self.service.resolve_for_browse(project_alias="repo", worktree_id=resource["id"])
            self.assertEqual(caught.exception.code, "root_changed")
        finally:
            self.store.worktrees.release_delete(resource["id"])

        snapshot = (await self.store.preview_project_delete("repo"))
        reserved = self.store.begin_project_delete(alias="repo", expected_revision=snapshot.project.revision,
            expected_inventory_fingerprint=snapshot.fingerprint)
        try:
            with self.assertRaises(WorktreeError) as caught:
                await self.service.resolve_for_browse(project_alias="repo", worktree_id=resource["id"])
            self.assertEqual(caught.exception.code, "root_changed")
        finally:
            self.store.release_project_delete(alias="repo", expected_revision=reserved.project.revision)

    async def test_browse_invalidates_foreign_unready_and_old_generation_resources(self):
        resource = await self.resource()
        self.projects.register(alias="other", path=str(self.repo), create_directory=False)
        with self.assertRaises(WorktreeError) as caught:
            await self.service.resolve_for_browse(project_alias="other", worktree_id=resource["id"])
        self.assertEqual(caught.exception.code, "root_changed")

        pending = self.store.worktrees.register(project_alias="repo",
            expected_project_revision=self.store.get_project("repo").revision,
            root=str(self.root / "pending"), cwd=str(self.root / "pending"), common_dir=str(self.repo / ".git"))
        try:
            with self.assertRaises(WorktreeError) as caught:
                await self.service.resolve_for_browse(project_alias="repo", worktree_id=pending.id)
            self.assertEqual(caught.exception.code, "root_changed")
        finally:
            self.store.worktrees.discard_unstarted(pending)

        snapshot = (await self.store.preview_project_delete("repo"))
        reserved = self.store.begin_project_delete(alias="repo", expected_revision=snapshot.project.revision,
            expected_inventory_fingerprint=snapshot.fingerprint)
        self.store.finish_project_delete(alias="repo", expected_revision=reserved.project.revision,
            expected_inventory_fingerprint=reserved.fingerprint)
        self.projects.register(alias="repo", path=str(self.repo), create_directory=False)
        with self.assertRaises(WorktreeError) as caught:
            await self.service.resolve_for_browse(project_alias="repo", worktree_id=resource["id"])
        self.assertEqual(caught.exception.code, "root_changed")

    async def test_repository_timeout_is_explicitly_unavailable_not_non_git(self):
        with patch.object(self.service._git, "inspect_repository", side_effect=TimeoutError):
            with self.assertRaises(WorktreeError) as caught:
                await self.service.options(project_alias="repo")
        self.assertEqual(caught.exception.code, "unavailable")

    async def test_close_waits_for_cancelled_mutation_finalizer(self):
        started, finalized = asyncio.Event(), asyncio.Event()
        async def mutation():
            task = asyncio.current_task()
            self.service._mutations.add(task)
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                await asyncio.sleep(0)
                self.service._mutations.discard(task)
                finalized.set()
        task = asyncio.create_task(mutation())
        await started.wait()
        await self.service.close(deadline=asyncio.get_running_loop().time() + 0.2)
        self.assertTrue(finalized.is_set())
        self.assertTrue(task.cancelled())

    async def test_settings_errors_preserve_safe_configuration_feedback(self):
        from netizen_cli.config_file import AdminPortConfigurationError
        before = self.service.settings_view()
        for error, code in ((AdminPortConfigurationError("private path"), "configuration_changed"),
                            (OSError("private disk"), "configuration_unavailable")):
            with patch.object(self.service._settings, "update", side_effect=error):
                with self.assertRaises(WorktreeError) as caught:
                    await self.service.update_settings(root="", fetch_before_create=True,
                                                        expected_revision=before["revision"])
            self.assertEqual(caught.exception.code, code)
            self.assertNotIn("private", str(caught.exception))
            self.assertEqual(self.service.settings_view(), before)

    async def test_project_cascade_can_shutdown_active_creator_in_its_exact_inventory(self):
        origin = self.store.create_channel_binding(scope=self.scope, creator_id="user", project_alias="repo")
        self.store.assign_native_thread_id(origin.id, "native-origin")
        resource = await self.resource(origin_binding_id=origin.id)
        self.runtime.busy.add(origin.id)
        self.assertFalse((await self.service.preview_delete(resource["id"], delete_sessions=True))["safe"])
        preview = await self.management.preview_project_delete(alias="repo", expected_revision=1,
            delete_worktrees=True, deadline=asyncio.get_running_loop().time() + 10)
        result = await self.management.delete_project(alias="repo", expected_revision=1,
            expected_inventory_fingerprint=preview.fingerprint, delete_worktrees=True)
        self.assertTrue(result.deleted, result)
        self.assertEqual(self.runtime.delete_calls, [origin.id])
        self.assertFalse(Path(resource["root"]).exists())

    async def test_partial_project_worktree_delete_retains_disabled_project_and_known_remaining(self):
        await self.resource()
        await self.resource()
        first, second = self.store.worktrees.list_for_project("repo")
        preview = await self.management.preview_project_delete(alias="repo", expected_revision=1,
            delete_worktrees=True, deadline=asyncio.get_running_loop().time() + 10)
        original = self.service._git.remove
        async def remove(identity, **kwargs):
            if str(identity.root) == second.root:
                raise GitError("remove", "private diagnostics", outcome="unknown")
            await original(identity, **kwargs)
        with patch.object(self.service._git, "remove", remove):
            result = await self.management.delete_project(alias="repo", expected_revision=1,
                expected_inventory_fingerprint=preview.fingerprint, delete_worktrees=True)
        self.assertFalse(result.deleted)
        self.assertEqual(result.deleted_worktree_count, 1)
        self.assertEqual(result.remaining_worktree_count, 1)
        self.assertFalse(self.store.get_project("repo").enabled)
        self.assertFalse(Path(first.root).exists())
        self.assertTrue(Path(second.root).is_dir())
        self.assertTrue(self.repo.is_dir())


    async def test_known_subdirectory_usage_is_protected_but_not_cascaded(self):
        resource = await self.resource()
        nested = Path(resource["root"]) / "nested"
        nested.mkdir()
        binding = self.store.create_channel_binding(scope=self.scope, creator_id="user",
            project_alias="repo", working_cwd=str(nested))
        self.assertIsNone(binding.worktree_id)
        self.runtime.busy.add(binding.id)
        preview = await self.service.preview_delete(resource["id"], delete_sessions=True)
        self.assertFalse(preview["safe"])
        self.assertEqual(preview["bindings"], [])
        self.assertEqual(preview["protectedSessionCount"], 1)
        self.runtime.busy.clear()
        preview = await self.service.preview_delete(resource["id"], delete_sessions=True)
        self.assertTrue(preview["safe"], preview)
        result = await self.service.delete(resource["id"], delete_sessions=True,
                                          expected_fingerprint=preview["fingerprint"])
        self.assertTrue(result["deleted"])
        self.assertEqual(self.runtime.delete_calls, [])
        self.assertEqual(self.store.get(binding.id).working_cwd, str(nested))

    async def test_new_known_non_cascade_user_invalidates_delete_confirmation(self):
        resource = await self.resource()
        preview = await self.service.preview_delete(resource["id"])
        self.store.create_channel_binding(scope=self.scope, creator_id="user",
            project_alias="repo", working_cwd=str(Path(resource["root"]) / "nested"))
        with self.assertRaises(WorktreeError) as caught:
            await self.service.delete(resource["id"], expected_fingerprint=preview["fingerprint"])
        self.assertEqual(caught.exception.code, "inventory_changed")
        self.assertTrue(Path(resource["root"]).is_dir())

    async def test_cross_project_side_retains_protection_after_parent_moves_or_is_deleted(self):
        resource = await self.resource()
        other = self.root / "other-project"
        other.mkdir()
        self.projects.register(alias="other", path=str(other), create_directory=False)
        parent = self.store.create_channel_binding(scope=self.scope, creator_id="user",
            project_alias="other", working_cwd=str(other))
        route = self.store.create_side_topic(app_id="app", chat_id="chat", source_message_id="side-source",
            parent_binding_id=parent.id, creator_id="user", requires_mention=False)
        self.store.set_side_topic_root(route.id, "side-root")
        self.store.open_side_topic(route.id, "side-topic")
        self.runtime.live_sides = [SimpleNamespace(side_id=route.id, cwd=Path(resource["root"]), project_alias="other")]
        self.assertEqual(self.store.worktrees.usage_bindings(resource["id"]), ())
        for remove_parent in (False, True):
            if remove_parent:
                self.store.delete_binding(parent.id)
            preview = await self.service.preview_delete(resource["id"], delete_sessions=True)
            self.assertFalse(preview["safe"])
            self.assertEqual(preview["sideCount"], 1)
            self.assertTrue(any("非级联" in reason for reason in preview["reasons"]))
            self.assertEqual(preview["bindings"], [])
        self.assertTrue(Path(resource["root"]).is_dir())
