import asyncio
import unittest
from unittest.mock import Mock

from netizen_cli.ordinary_sessions import ExecutionHostGone
from netizen_cli.runtime.admission import OrdinaryAdmission
from netizen_cli.runtime.contracts import InputResultUnknown, Submission, SubmitDisposition
from netizen_cli.runtime.execution_host import HostedExecutions
from netizen_cli.runtime.turn_start import StartedTurn


class ExecutionHostTest(unittest.IsolatedAsyncioTestCase):
    async def test_exit_detaches_all_owners_before_display_and_fences_old_callbacks(self):
        entered, release = asyncio.Event(), asyncio.Event()
        notices = []

        async def deliver(target, origin):
            entered.set()
            await release.wait()
            notices.append((target, origin))

        def enqueue(target, origin):
            self.assertIsNone(host.current("a"))
            self.assertIsNone(host.current("b"))
            self.assertFalse(old.writes)
            tasks.create_task(deliver(target, origin))

        admission = OrdinaryAdmission(Mock(), lambda: self.fail("closed instance admission"), "sample")
        host = HostedExecutions(admission, enqueue)
        generation = host.start_generation()
        old = host.open(generation, StartedTurn("a", "session-a", "first"), origin="message")
        background = host.open(generation, StartedTurn("b", "session-b", "background"), origin=None)
        pending = [host.input(old) for _ in range(3)]
        accepted = Submission(SubmitDisposition.STARTED, "a", "session-a", "first")
        self.assertTrue(host.resolve(old, pending[0], accepted))
        self.assertIs(await pending[0].wait_accepted(), accepted)
        before = admission.revision("a")
        async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
            host.host_gone(ExecutionHostGone(generation))
            await entered.wait()
            self.assertIsNone(host.current("a"))
            self.assertIsNone(host.current("b"))
            self.assertGreater(admission.revision("a"), before)
            for write in pending[1:]:
                with self.assertRaises(InputResultUnknown):
                    await write.wait_accepted()
            new_generation = host.start_generation()
            new = host.open(new_generation, StartedTurn("a", "session-a", "second"), origin="new")
            successor = host.input(new)
            host.host_gone(ExecutionHostGone(generation))
            self.assertFalse(host.resolve(old, pending[1], accepted))
            self.assertFalse(host.finish(old))
            with self.assertRaises(RuntimeError):
                host.open(generation, background.target, origin=None)
            self.assertIs(host.current("a"), new)
            proof = Submission(SubmitDisposition.STARTED, "a", "session-a", "second")
            self.assertTrue(host.resolve(new, successor, proof))
            self.assertIs(await successor.wait_accepted(), proof)
            release.set()
        self.assertCountEqual(notices, [(old.target, "message"), (background.target, None)])

    async def test_enqueue_failure_leaves_the_other_execution_deliverable(self):
        enqueue = Mock(side_effect=[RuntimeError("display closed"), None])
        host = HostedExecutions(OrdinaryAdmission(Mock(), Mock(), "sample"), enqueue)
        generation = host.start_generation()
        turns = [StartedTurn(binding, "s", "one") for binding in ("a", "b")]
        for turn in turns:
            host.open(generation, turn, origin=None)
        with self.assertLogs("netizen_cli.runtime.execution_host", level="ERROR"):
            host.host_gone(ExecutionHostGone(generation))
        self.assertEqual([call.args for call in enqueue.call_args_list], [(turn, None) for turn in turns])

    async def test_unknown_transport_and_settled_execution_do_not_release_live_generation(self):
        display = Mock()
        host = HostedExecutions(OrdinaryAdmission(Mock(), Mock(), "sample"), display)
        generation = host.start_generation()
        execution = host.open(generation, StartedTurn("a", "s", "one"), origin="message")
        pending = host.input(execution)
        self.assertTrue(host.resolve(execution, pending, InputResultUnknown("disconnected")))
        self.assertIs(host.current("a"), execution)
        with self.assertRaises(RuntimeError):
            host.start_generation()
        self.assertTrue(host.finish(execution))
        host.host_gone(ExecutionHostGone(generation))
        display.assert_not_called()
