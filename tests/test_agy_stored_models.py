import asyncio
from unittest.mock import AsyncMock, patch

from netizen_cli.backends import BackendPolicy
from netizen_cli.bindings import BindingTurnSettings
from netizen_cli.runtime.agy.models import AgyStoredModels, NATIVE_DEFAULT_EFFORT
from tests.support.agy_channel import AgyChannelFixture
from tests.support.channel_cards import direct_card_event, form_values
from tests.test_agy_execution import ERROR, expect_prompt, response, text_update
from tests.test_agy_process import ScriptedAcpTest
from tests.test_agy_session_resources import configs


def catalogue(cwd=None):
    all_models = [{"value": key, "name": name} for key, name in [("a", "Alpha"), ("b", "Beta"), ("c", "Gamma")]]
    def options(key):
        model, effort, _ = configs(key)
        model["options"] = all_models
        if key == "b":
            effort.update(currentValue="medium", options=[{"value": "medium", "name": "Medium"}])
        return [model, effort] if key != "c" else [model]
    steps = [] if cwd is None else [
        {"expect": "session/new", "params": {"cwd": str(cwd), "mcpServers": []}},
        {"reply": "session/new", "result": {"sessionId": "catalog", "configOptions": options("a")}}]
    for key in "abc":
        steps.extend([{"expect": "session/set_config_option", "params": {"configId": "model", "value": key, "sessionId": "catalog"}},
                      {"reply": "session/set_config_option", "result": {"configOptions": options(key)}}])
    return steps


def write(field, value, *, model="b", effort="small", error=None):
    expect = {"expect": "session/set_config_option", "params": {"configId": field, "value": value, "sessionId": "s"}}
    reply = {"error": error} if error else {"result": {"configOptions": configs(model, effort)}}
    return [expect, {"reply": "session/set_config_option", **reply}]


class StoredModelsTests(AgyChannelFixture, ScriptedAcpTest):
    async def test_catalog_sweeps_models_per_read_and_initializes_once_per_generation(self):
        cwd = self.directory / "catalog-cwd"
        owner = self.owner()
        provider = AgyStoredModels(owner, cwd)
        self.script(*catalogue(cwd), *catalogue(), {"barrier": "finish"}, "exit")
        first, second = await asyncio.gather(provider.model_catalog(), provider.model_catalog())
        self.assertEqual(first, second)
        self.assertEqual(first.default_model.display_name, "Alpha")
        self.assertEqual([(m.default_effort_id, tuple(e.id for e in m.efforts), m.service_tiers) for m in first.models],
                         [("small", ("small", "large"), ()), ("medium", ("medium",), ()),
                          (NATIVE_DEFAULT_EFFORT, (NATIVE_DEFAULT_EFFORT,), ())])
        self.assertIsNone(first.resolve(model_id="c", effort_id=NATIVE_DEFAULT_EFFORT, service_tier_id="default").effort)
        await self.at_barrier()
        self.script(*catalogue(cwd))
        (self.directory / "finish").touch()
        await self.next_exit()
        self.assertEqual(await provider.model_catalog(), first)

    async def test_cancelled_catalog_caller_reuses_the_late_creation_response(self):
        cwd = self.directory / "catalog-cwd"
        provider = AgyStoredModels(self.owner(), cwd)
        initial, *remaining = catalogue(cwd)
        self.script(initial, {"barrier": "catalog-created"}, *remaining)
        first = asyncio.create_task(provider.model_catalog())
        await self.at_barrier()
        first.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await first
        (self.directory / "catalog-created").touch()
        self.assertEqual((await provider.model_catalog()).default_model.id, "a")

    async def test_new_card_saves_a_validated_choice_without_speed(self):
        await self.channel(policy=BackendPolicy("agy"))
        self.script(*catalogue(self.directory / "model-catalog"), *catalogue())
        await self.message("new", "/new")
        card = self.transport.replies[-1][1]
        fields = form_values(card)
        self.assertIn("new_effort", fields)
        self.assertNotIn("new_speed", fields)
        self.assertNotIn("Codex", str(card.card))
        await self.app.handle_card_action(direct_card_event(self.transport, fields))
        saved = self.store.active_binding(self.binding.scope_key)
        self.assertNotEqual(saved.id, self.binding.id)
        self.assertEqual(saved.turn_settings, BindingTurnSettings("a", "small", "default"))
        self.assertIsNone(saved.native_thread_id)
        self.assertFalse(self.runtime.attached)

    async def save(self, model, effort):
        binding = self.store.get(self.binding.id)
        return await self.runtime.configure_context_exact(binding_id=binding.id,
            expected_settings_revision=binding.settings_revision, expected_context_revision=binding.context_revision,
            expected_feedback_revision=binding.feedback_revision,
            settings=BindingTurnSettings(model, effort, "default") if model else None,
            task_feedback=binding.task_feedback, message_context_mode=binding.message_context_mode, context_anchor=None)

    async def test_open_join_wake_and_resumed_segment_use_native_confirmations(self):
        await self.channel()
        create = self.new_session()
        create[-1]["result"]["configOptions"] = configs()
        # The join sees different native values but must send only its own prompt.
        changed = {"session": "s", "update": {"sessionUpdate": "config_option_update", "configOptions": configs()}}
        self.script(*create, *write("model", "b"), *write("thought_level", "large", effort="large"),
                    expect_prompt("opener"), changed, expect_prompt("join"), response("join"), response("opener"),
                    text_update("wake"), {"barrier": "end-generation"}, "exit")
        await self.save("b", "large")
        opener = asyncio.create_task(self.message("initial"))
        await self.until(lambda: self.runtime.active_turn(self.binding.id) and
                         self.runtime.attached["s"].model_options.model.current == "a")
        await self.message("joined")
        await opener
        await self.at_barrier()
        self.script({"expect": "session/list"}, {"reply": "session/list", "result": {"sessions": [{"sessionId": "s", "cwd": str(self.directory)}]}},
                    {"expect": "session/resume"}, {"reply": "session/resume", "result": {"configOptions": configs()}},
                    *write("model", "b"), *write("thought_level", "large", effort="large"), expect_prompt("resumed"), response("resumed"),
                    expect_prompt("equal"), response("equal"), expect_prompt("null"), response("null"))
        (self.directory / "end-generation").touch()
        await self.until(lambda: not self.runtime.attached)
        await self.message("after-restart")
        self.assertEqual(self.runtime.attached["s"].model_options.effort.current, "large")
        await self.message("equal")
        await self.save(None, None)
        await self.message("null")
        self.assertEqual(len(self.starts()), 2)

    async def test_setting_failures_do_not_send_input_and_retry_compares_again(self):
        await self.channel()
        create = self.new_session()
        create[-1]["result"]["configOptions"] = configs("a", "small")
        self.script(*create, *write("model", "b", error=ERROR), *write("model", "a", model="a"),
                    expect_prompt("success"), response("success"))
        await self.save("b", "large")
        await self.message("rejected")
        self.assertEqual(len(self.transport.replies), 1)
        self.assertIn("synthetic rejection", str(self.transport.replies[0]))
        self.assertIn("/config", str(self.transport.replies[0]))
        conn = self.runtime.attached["s"].connection.client
        with patch.object(conn, "set_config_option", AsyncMock(side_effect=TimeoutError())):
            await self.message("unknown")
        self.assertIn("无法确认", str(self.transport.replies[-1]))
        self.assertIsNone(self.runtime.active_turn(self.binding.id))
        # The timed-out write may have changed the native model. Selecting the old value
        # again still requires a native write, even though it was confirmed before the timeout.
        await self.save("a", "small")
        await self.message("retry")
        self.assertEqual(self.runtime.attached["s"].model_options.model.current, "a")

    async def test_model_without_thought_levels_never_writes_the_host_default(self):
        await self.channel()
        select, reply = write("model", "b")
        reply["result"]["configOptions"] = [configs("b")[0]]
        self.script(*self.new_session(), select, reply, expect_prompt("no-effort"), response("no-effort"))
        await self.save("b", NATIVE_DEFAULT_EFFORT)
        await self.message("no-effort")
        self.assertIsNone(self.runtime.attached["s"].model_options.effort)
        self.assertIsNone(self.runtime.active_turn(self.binding.id))
