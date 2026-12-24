import asyncio
from unittest.mock import AsyncMock, patch

from netizen_cli.bindings import BindingTurnSettings
from netizen_cli.model_settings import DEFAULT_EFFORT_ID, ModelCatalogError, ModelCatalogLoginRequired
from netizen_cli.runtime.agy.models import AgyStoredModels
from netizen_cli.runtime.agy.process import LOGIN_REQUIRED
from tests.support.agy_channel import AgyChannelFixture
from tests.support.channel_cards import direct_card_event, form_values
from tests.test_agy_catalog import page
from tests.test_agy_execution import ERROR, expect_prompt, response, text_update
from tests.test_agy_process import LOGIN_ERROR, ScriptedAcpTest
from tests.test_agy_session_resources import configs


def catalogue(cwd=None, *, extra=False):
    all_models = [{"value": key, "name": name} for key, name in [("a", "Alpha"), ("b", "Beta"), ("c", "Gamma")]]
    if extra:
        all_models.append({"value": "d", "name": "Delta"})

    def options(key):
        model, effort, _ = configs(key)
        model["options"] = all_models
        if key == "b":
            effort.update(currentValue="medium", options=[{"value": "medium", "name": "Medium"}])
        return [model, effort] if key != "c" else [model]
    steps = [] if cwd is None else [
        {"expect": "session/new", "params": {"cwd": str(cwd), "mcpServers": []}},
        {"reply": "session/new", "result": {"sessionId": "catalog", "configOptions": options("a")}}]
    for key in ("abacad" if extra else "abac"):
        steps.extend([{"expect": "session/set_config_option", "params": {"configId": "model", "value": key, "sessionId": "catalog"}},
                      {"reply": "session/set_config_option", "result": {"configOptions": options(key)}}])
    return steps


def write(field, value, *, model="b", effort="small", error=None, session="s"):
    expect = {"expect": "session/set_config_option", "params": {"configId": field, "value": value, "sessionId": session}}
    reply = {"error": error} if error else {"result": {"configOptions": configs(model, effort)}}
    return [expect, {"reply": "session/set_config_option", **reply}]


class StoredModelsTests(AgyChannelFixture, ScriptedAcpTest):
    async def test_catalog_restores_carried_effort_before_each_switch_and_across_reads(self):
        cwd = self.login_cwd
        provider = AgyStoredModels(self.owner(), cwd)
        menu = [{"value": key, "name": key} for key in ("a", "none", "b", "large-only")]

        def options(model, effort):
            choice, level, _ = configs(model, effort)
            choice["options"] = menu
            if model == "large-only":
                level["options"] = [{"value": "large", "name": "Large"}]
            return [choice, level] if effort else [choice]

        def switch(model, effort):
            request, reply = write("model", model, session="catalog")
            reply["result"]["configOptions"] = options(model, effort)
            return [request, reply]

        restore = write("thought_level", "small", model="a", session="catalog")
        # After an effortless model agy falls back to large. Switching back from b
        # carries small, so the model write alone restores the creation state.
        sweep = [*switch("none", None), *switch("a", "large"), *restore, *switch("b", "small"),
                 *switch("a", "small"), *switch("large-only", "large")]
        self.script({"expect": "session/new"},
                    {"reply": "session/new", "result": {"sessionId": "catalog", "configOptions": options("a", "small")}},
                    *switch("a", "small"), *sweep, *switch("a", "large"), *restore, *sweep, login=())
        first = await provider.model_catalog()
        self.assertEqual([m.default_effort_id for m in first.models],
                         ["small", DEFAULT_EFFORT_ID, "small", "large"])
        self.assertEqual(await provider.model_catalog(), first)

    async def test_unconfirmed_restore_retries_on_same_catalog_session_on_next_read(self):
        cwd = self.login_cwd
        provider = AgyStoredModels(self.owner(), cwd)
        refresh = write("model", "a", model="a", effort="large", session="catalog")
        self.script(*catalogue(cwd)[:2], *refresh,
                    *write("thought_level", "small", model="a", effort="large", session="catalog"),
                    *refresh, *write("thought_level", "small", model="a", session="catalog"),
                    *write("model", "b", session="catalog"), login=())
        with self.assertRaisesRegex(ModelCatalogError, "模型目录暂不可用。"):
            await provider.model_catalog()
        self.assertEqual((await provider.model_catalog()).default_model.default_effort_id, "small")

    async def test_catalog_sweeps_models_per_read_and_initializes_once_per_generation(self):
        cwd = self.login_cwd
        owner = self.owner()
        provider = AgyStoredModels(owner, cwd)
        self.script(*catalogue(cwd), *catalogue(extra=True), {"barrier": "finish"}, "exit", login=())
        first, second = await asyncio.gather(provider.model_catalog(), provider.model_catalog())
        self.assertEqual(second.models[:-1], first.models)
        self.assertEqual((second.models[-1].id, second.models[-1].display_name), ("d", "Delta"))
        self.assertEqual(first.default_model.display_name, "Alpha")
        self.assertEqual([(m.default_effort_id, tuple(e.id for e in m.efforts), m.service_tiers) for m in first.models],
                         [("small", ("small", "large"), ()), ("medium", ("medium",), ()),
                          (DEFAULT_EFFORT_ID, (DEFAULT_EFFORT_ID,), ())])
        self.assertIsNone(first.resolve(model_id="c", effort_id=DEFAULT_EFFORT_ID, service_tier_id="default").effort)
        await self.at_barrier()
        self.script(*catalogue(cwd), login=())
        (self.directory / "finish").touch()
        await self.next_exit()
        self.assertEqual(await provider.model_catalog(), first)

    async def test_cancelled_catalog_caller_reuses_the_late_creation_response(self):
        cwd = self.login_cwd
        provider = AgyStoredModels(self.owner(), cwd)
        initial, *remaining = catalogue(cwd)
        self.script(initial, {"barrier": "catalog-created"}, *remaining, login=self.login(ERROR))
        first = asyncio.create_task(provider.model_catalog())
        await self.at_barrier()
        first.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await first
        (self.directory / "catalog-created").touch()
        self.assertEqual((await provider.model_catalog()).default_model.id, "a")

    async def test_missing_login_is_named_and_the_next_read_recovers(self):
        provider = AgyStoredModels(self.owner(), self.login_cwd)
        self.script(login=self.login(LOGIN_ERROR))
        with self.assertRaisesRegex(ModelCatalogLoginRequired, "没有读到有效的 agy 登录"):
            await provider.model_catalog()
        self.script(*catalogue(self.login_cwd), login=())
        self.assertEqual((await provider.model_catalog()).default_model.id, "a")
        self.assertEqual(self.modes(), [None, "1", None])

    async def test_cancelled_catalog_reader_still_marks_late_login_rejection(self):
        await self.channel()
        provider = self.management.stored_models
        request, rejected = self.login(LOGIN_ERROR)
        self.script(request, {"barrier": "reject"}, rejected, *page(), login=self.login(ERROR))
        async with asyncio.timeout(5):
            reader = asyncio.create_task(provider.model_catalog())
            await self.at_barrier()
            reader.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await reader
            process = self.runtime.process
            self.assertIsNone(process.generation_to_replace())
            (self.directory / "reject").touch()
            await (await process.acquire()).client.list_sessions()
            self.assertEqual(process.generation_to_replace(), 1)
            self.script(*self.new_session(), expect_prompt("one"), text_update("done"), response("one"),
                        *catalogue(self.login_cwd), login=self.login(ERROR))
            await self.message("one")
            self.assertTrue(await self.runtime.wait_idle(5))
            self.assertEqual(self.transport.replies, [("one", "done")])
            self.assertEqual((await provider.model_catalog()).default_model.id, "a")
            self.assertIsNone(process.generation_to_replace())
            self.assertEqual(self.modes(), [None, None])

    async def test_late_catalog_login_rejection_defers_replacement_until_first_input(self):
        await self.channel()
        provider = self.management.stored_models
        self.script(*self.login(LOGIN_ERROR), *catalogue(self.login_cwd), login=self.login(ERROR))
        with self.assertRaises(ModelCatalogLoginRequired):
            await provider.model_catalog()
        self.assertEqual(self.runtime.process.generation_to_replace(), 1)
        self.assertEqual((await provider.model_catalog()).default_model.id, "a")
        self.assertEqual(self.modes(), [None])
        self.script(*self.new_session(), expect_prompt("one"), text_update("done"), response("one"))
        await self.message("one")
        self.assertTrue(await self.runtime.wait_idle(5))
        self.assertEqual(self.transport.replies, [("one", "done")])
        self.assertEqual(self.modes(), [None, None])

    async def test_cards_and_input_name_a_missing_login_but_not_other_rejections(self):
        await self.channel()
        login, other = "没有读到有效的 agy 登录", "暂不可用"
        for error in (LOGIN_ERROR, ERROR):
            self.script(*self.login(error), *self.login(error), {"expect": "session/new"},
                        {"reply": "session/new", "error": error}, login=self.login(error))
            for command in ("/new", "/config", "hello"):
                with self.subTest(command=command, code=error["code"]):
                    await self.message(f"{command}-{error['code']}", command)
                    reply = str(self.transport.replies[-1])
                    failure = "未接受创建或恢复会话" if command == "hello" else other
                    self.assertIn(login if error == LOGIN_ERROR else failure, reply)
                    self.assertNotIn(failure if error == LOGIN_ERROR else login, reply)

    async def test_defaults_preserves_generic_fallback_and_names_catalog_write_login_rejection(self):
        await self.channel()
        self.transport.chat_types["oc_direct"] = "p2p"
        self.script(*write("model", "a", session="catalog", error=ERROR),
                    *write("model", "a", session="catalog", error=LOGIN_ERROR), login=catalogue(self.login_cwd)[:2])
        fallback = "模型目录暂不可用；可以保留原配置或明确选择继承 Antigravity。"
        for anchor, shown, hidden, marked in (("other", fallback, LOGIN_REQUIRED, None),
                                              ("login", LOGIN_REQUIRED, fallback, 1)):
            await self.message(anchor, "/defaults")
            card = str(self.transport.replies[-1][1].card)
            self.assertIn(shown, card)
            self.assertNotIn(hidden, card)
            self.assertEqual(self.runtime.process.generation_to_replace(), marked)

    async def test_new_card_saves_a_validated_choice_without_speed(self):
        await self.channel()
        self.script(*catalogue(self.login_cwd), *catalogue(), login=())
        await self.message("new", "/new")
        card = self.transport.replies[-1][1]
        fields = form_values(card)
        self.assertEqual(fields["new_effort"], DEFAULT_EFFORT_ID)
        self.assertIn("Alpha：默认 small，可选 small、large\nBeta：默认 medium，可选 medium\nGamma：仅默认",
                      card.card["body"]["elements"][-2]["elements"][0]["text"]["content"])
        self.assertNotIn("new_speed", fields)
        self.assertNotIn("Codex", str(card.card))
        await self.app.handle_card_action(direct_card_event(self.transport, fields))
        saved = self.store.active_binding(self.binding.scope_key)
        self.assertNotEqual(saved.id, self.binding.id)
        self.assertEqual(saved.turn_settings, BindingTurnSettings("a", "small", "default"))
        self.assertIn("Effort=`small`", str(self.transport.updates[-1]))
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
        self.script(*create, expect_prompt("materialize"), response("materialize"),
                    *write("model", "b", error=ERROR), *write("model", "a", model="a"),
                    expect_prompt("success"), response("success"))
        await self.message("materialize")
        # The opener's terminal reply is delivered asynchronously; let it land before counting.
        await self.until(lambda: self.runtime.active_turn(self.binding.id) is None and self.transport.replies)
        self.transport.replies.clear()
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

    async def test_attached_model_login_rejection_waits_for_next_input_before_retry(self):
        await self.channel()
        self.script(*self.new_session(), *write("model", "b", error=LOGIN_ERROR), *page())
        async with self.runtime.lock(self.binding.id):
            stream = await self.runtime.attach_locked(self.binding.id, self.directory)
        await self.save("b", "small")
        await self.message("denied")
        self.assertEqual(self.transport.replies, [("denied", LOGIN_REQUIRED + "本条消息未发送。")])
        self.assertEqual(self.runtime.process.generation_to_replace(), 1)
        await stream.connection.client.list_sessions()
        self.assertEqual(self.modes(), [None])
        row = {"sessionId": "s", "cwd": str(self.directory)}
        self.script(*page(row), {"expect": "session/resume", "params": row}, {"reply": "session/resume", "result": {}},
                    *write("model", "b"), expect_prompt("retry"), text_update("done"), response("retry"))
        await self.message("retry")
        self.assertTrue(await self.runtime.wait_idle(5))
        self.assertEqual(self.transport.replies[-1], ("retry", "done"))
        self.assertEqual(self.runtime.attached["s"].connection.generation, 2)
        self.assertEqual(self.modes(), [None, None])

    async def test_settings_deadline_on_bound_session_invalidates_old_values_without_sending(self):
        await self.channel()
        create = self.new_session()
        create[-1]["result"]["configOptions"] = configs("a", "small")
        request, _ = write("thought_level", "large")
        self.script(*create, expect_prompt("first"), response("first"), request, {"barrier": "expire"},
                    {"expect": "$/cancel_request"}, *write("model", "a", model="a"),
                    expect_prompt("next"), response("next"))
        await self.message("first")
        await self.save("a", "large")
        deadline = asyncio.timeout(None)

        async def submit():
            async with deadline:
                await self.message("interrupted")

        owner = asyncio.create_task(submit())
        await self.at_barrier()
        deadline.reschedule(asyncio.get_running_loop().time())
        (self.directory / "expire").touch()
        with self.assertRaises(TimeoutError):
            await owner
        self.assertEqual(self.store.get(self.binding.id).native_thread_id, "s")
        await self.save("a", "small")
        await self.message("next")
        self.assertEqual(self.runtime.attached["s"].model_options.effort.current, "small")
        self.assertEqual(len(self.starts()), 1)

    async def test_rejected_and_unconfirmed_first_settings_close_before_fresh_materialization(self):
        await self.channel()
        steps = []
        for session, error in (("rejected", ERROR), ("unknown", None)):
            request, reply = write("model", "b", session=session, error=error)
            steps.extend([{"expect": "session/new"}, {"reply": "session/new", "result": {"sessionId": session}}, request])
            if error is not None:
                steps.append(reply)
            close = {"method": "session/close", "params": {"sessionId": session}}
            expected = [close]
            if error is None:
                # The timed-out request and the provisional close have independent receipts.
                expected.append({"cancel_request": "session/set_config_option"})
            steps.extend([{"receive": expected}, {"reply": "session/close", "result": {}}])
        self.script(*steps, {"expect": "session/new"}, {"reply": "session/new", "result": {"sessionId": "fresh"}},
                    *write("model", "b", session="fresh"), expect_prompt("opener", "fresh"),
                    {"barrier": "prompt-sent"}, response("opener"))
        await self.save("b", "small")
        for anchor, notice in (("rejected", "synthetic rejection"), ("unknown", "无法确认")):
            await self.message(anchor)
            self.assertIsNone(self.store.get(self.binding.id).native_thread_id)
            self.assertFalse(self.runtime.attached)
            self.assertIn(notice, str(self.transport.replies[-1]))
        opener = asyncio.create_task(self.message("retry"))
        await self.at_barrier()
        self.assertEqual(self.store.get(self.binding.id).native_thread_id, "fresh")
        (self.directory / "prompt-sent").touch()
        await opener

    async def test_model_without_thought_levels_never_writes_the_host_default(self):
        await self.channel()
        select, reply = write("model", "b")
        reply["result"]["configOptions"] = [configs("b")[0]]
        self.script(*self.new_session(), select, reply, expect_prompt("no-effort"), response("no-effort"))
        await self.save("b", DEFAULT_EFFORT_ID)
        status = await self.runtime.model_status(self.store.get(self.binding.id))
        self.assertEqual(status.effort.value, "默认")
        await self.message("no-effort")
        self.assertIsNone(self.runtime.attached["s"].model_options.effort)
        self.assertIsNone(self.runtime.active_turn(self.binding.id))
