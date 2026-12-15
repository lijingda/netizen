from __future__ import annotations

import copy
import base64
import json
import unittest
from unittest.mock import patch
from pathlib import Path
from types import SimpleNamespace
from dataclasses import replace

from lark_channel import OutboundSender

from netizen_cli.cards.callbacks import CardActionError
from netizen_cli.cards.chat_target import ChatSearchSnapshot
from netizen_cli.cards.scheduled import (
    is_schedule_card_action,
    schedule_draft_card,
    read_schedule_form,
    refresh_schedule_workspace,
    _element_count,
    schedule_manager_card,
    schedule_navigation,
    schedule_query,
    schedule_retry_card,
    SCHEDULE_CARD_JSON_LIMIT_BYTES,
)
from netizen_cli.domain import FeishuScope, ScopeKind
from netizen_cli.management.chat_directory import AvailableChat
from netizen_cli.model_settings import (
    EffortOption,
    ModelCatalog,
    ModelOption,
    ServiceTierOption,
)
from netizen_cli.projects import Project
from netizen_cli.session_settings import SessionSettings
from tests.support.channel_cards import (
    callback,
    elements,
    form_values,
    manager_form,
    option_value,
)
from tests.support.codex_policy import CODEX_FORM, CODEX_POLICY, decode_schedule_action, schedule_form_card












class ScheduleCardsTest(unittest.TestCase):
    def setUp(self):
        self.scope = FeishuScope("app", "oc_group", ScopeKind.TOPIC, "omt_existing")
        self.project = Project("work", Path("/tmp"), True, 1)
        self.plan = {"id": "plan-one", "revision": 2, "name": "日报", "instructions": "检查明确资源", "project_alias": "work", "chat_id": "oc_group", "enabled": True,
                     "schedule": {"kind": "daily", "timezone": "Asia/Shanghai", "at": "09:00"}, "session_settings": SessionSettings().to_dict(), "can_run_now": True}
        self.catalog = ModelCatalog((ModelOption("future-model", "gpt-future", "Future Model", "catalog-only-description", True,
            "high", "priority", (EffortOption("low", "", "low"), EffortOption("high", "", "high")),
            (ServiceTierOption("priority", "Fast", ""),)),))

    def test_archive_capability_controls_topic_and_existing_target_editors_and_details(self):
        for archive in (True, False):
            view = replace(CODEX_FORM, archive=archive, archived_directory=archive)
            for existing in (True, False):
                with self.subTest(archive=archive, existing=existing):
                    plan = dict(self.plan, blocked_reason="target_inactive")
                    if existing:
                        plan.update(target_kind="binding", target_binding_id="target")
                    editor = schedule_form_card(self.scope, projects=[self.project], default_timezone="UTC", plan=plan, form_view=view)
                    self.assertEqual("cron_auto_archive" in form_values(editor), archive and not existing)
                    self.assertEqual("归档" in str(editor.card), archive)
                    detail = schedule_manager_card(self.scope, {"plans": [plan]}, selected={"plan": plan}, archive=archive,
                        backend_name=CODEX_POLICY.display_name)
                    self.assertEqual("归档" in str(detail.card), archive)

    def test_fallback_details_respect_archive_capability(self):
        for projects, instructions in (([], "work"), ([self.project], "x" * 1001)):
            for archive in (False, True):
                with self.subTest(projects=bool(projects), archive=archive):
                    card = schedule_form_card(self.scope, projects=projects, default_timezone="UTC",
                        plan=dict(self.plan, instructions=instructions), form_view=replace(CODEX_FORM, archive=archive))
                    self.assertNotIn("cron_instructions", str(card.card))
                    self.assertEqual("成功后自动归档" in str(card.card), archive)

    def test_one_form_selects_four_rules_and_decodes_directly_to_save(self):
        card = schedule_form_card(self.scope, projects=[self.project], default_timezone="Asia/Shanghai")
        original = form_values(card)
        self.assertEqual(original["cron_kind"], "once")
        self.assertEqual(original["cron_at"], "09:00")
        self.assertEqual(original["cron_weekdays"], ["0", "1", "2", "3", "4"])
        self.assertEqual(original["cron_every_minutes"], "60")
        for kind in ("once", "daily", "weekly", "interval"):
            with self.subTest(kind=kind):
                form = dict(original)
                form["cron_kind"] = kind
                name = next(key for key in form if key.startswith("cron_name"))
                form[name] = "日报"
                form["cron_instructions"] = "检查明确资源"
                if kind == "once":
                    form["cron_date"] = "2030-09-10 +0000"
                    form["cron_at"] = "09:00 +0000"
                action = decode_schedule_action(scope=self.scope, value=None, form=form)
                self.assertEqual(action.action, "save")
                self.assertEqual(action.payload["schedule"]["kind"], kind)
                self.assertEqual(action.payload["project"], "work")
                self.assertEqual(action.payload["chat_id"], self.scope.chat_id)
                self.assertIs(action.payload["auto_archive"], False)
                self.assertNotIn("sender_id", action.payload)
                if kind == "once":
                    self.assertEqual(action.payload["schedule"]["at"], "2030-09-10T09:00+08:00")

    def test_selected_plan_identifies_its_native_backend_for_both_target_kinds(self):
        binding_plan = dict(self.plan, target_kind="binding", effective_workspace={"native_cwd_unresolved": True})
        for plan in (self.plan, binding_plan):
            card = schedule_manager_card(self.scope, {"plans": [plan]}, selected={"plan": plan}, backend_name="Sample")
            self.assertIn("Sample", str(card.card))
            self.assertNotIn("Codex", str(card.card))

    def test_topic_plan_and_redraw_keep_a_model_and_effort_without_speed(self):
        view = replace(CODEX_FORM, speed=False)
        catalog = ModelCatalog((ModelOption("a", "a", "Alpha", "", True, "low", "default",
            (EffortOption("low", "", "low"),), ()),))
        settings = SessionSettings.new_defaults(catalog)
        plan = {**self.plan, "session_settings": settings.to_dict()}
        card = schedule_form_card(self.scope, projects=[self.project], default_timezone="UTC", plan=plan,
                                  form_view=view, catalog=catalog)
        values = form_values(card)
        self.assertIn("cron_session_effort", values)
        self.assertNotIn("cron_session_speed", values)
        saved = decode_schedule_action(scope=self.scope, value=None, form=values, form_view=view)
        self.assertEqual(saved.payload["session_settings"]["turn_settings"]["service_tier_id"], "default")
        draft = read_schedule_form(self.scope, values, form_view=view)
        self.assertNotIn("cron_session_speed", form_values(schedule_draft_card(draft, projects=[self.project], catalog=catalog)))

    def test_auto_archive_round_trips_as_plan_option_and_is_hidden_for_binding(self):
        for enabled in (False, True):
            with self.subTest(enabled=enabled):
                plan = {**self.plan, "auto_archive": enabled}
                card = schedule_form_card(self.scope, projects=[self.project], default_timezone="UTC", plan=plan)
                values = form_values(card)
                self.assertEqual(values["cron_auto_archive"], str(enabled).lower())
                action = decode_schedule_action(scope=self.scope, value=None, form=values)
                self.assertIs(action.payload["auto_archive"], enabled)
                self.assertNotIn("auto_archive", action.payload["session_settings"])
                values["cron_auto_archive"] = str(not enabled).lower()
                self.assertIs(decode_schedule_action(scope=self.scope, value=None, form=values).payload["auto_archive"], not enabled)
                detail = schedule_manager_card(self.scope, {"plans": [plan]}, selected={"plan": plan},
                    backend_name=CODEX_POLICY.display_name)
                self.assertIn("成功后自动归档：" + ("开启" if enabled else "关闭"), str(detail.card))
        plan = {**self.plan, "target_kind": "binding", "target_binding_id": "binding-exact", "session_settings": None}
        card = schedule_form_card(self.scope, projects=[], default_timezone="UTC", plan=plan)
        values = form_values(card)
        self.assertNotIn("cron_auto_archive", values)
        self.assertNotIn("auto_archive", decode_schedule_action(scope=self.scope, value=None, form=values).payload)
        self.assertNotIn("成功后自动归档", str(schedule_manager_card(self.scope, {"plans": [plan]}, selected={"plan": plan},
            backend_name=CODEX_POLICY.display_name).card))
        with self.assertRaises(CardActionError):
            decode_schedule_action(scope=self.scope, value=None, form={**values, "cron_auto_archive": "true"})
        with self.assertRaises(CardActionError):
            read_schedule_form(self.scope, {**values, "cron_auto_archive": "true"}, form_view=CODEX_FORM)

    def test_auto_archive_rejects_malformed_native_values_and_omission_keeps_old_form_patch(self):
        values = form_values(schedule_form_card(self.scope, projects=[self.project], default_timezone="UTC", plan=self.plan))
        for value in (True, False, None, 0, 1, "", "yes", [], {"value": "true"}):
            with self.subTest(value=value):
                malformed = {**values, "cron_auto_archive": value}
                with self.assertRaises(CardActionError):
                    decode_schedule_action(scope=self.scope, value=None, form=malformed)
                with self.assertRaises(CardActionError):
                    read_schedule_form(self.scope, malformed, form_view=CODEX_FORM)
        values.pop("cron_auto_archive")
        original = decode_schedule_action(scope=self.scope, value=None, form=values)
        self.assertNotIn("auto_archive", original.payload)
        _, retry = schedule_retry_card(app_id="app", chat_id=self.scope.chat_id, value=None,
            form=values, notice="稍后重试", projects=[self.project], form_view=CODEX_FORM)
        self.assertEqual(decode_schedule_action(scope=self.scope, value=None, form=form_values(retry)), original)

    def test_chat_inputs_only_use_selected_mode(self):
        values = form_values(schedule_form_card(self.scope, projects=[self.project],
            default_timezone="UTC", plan=self.plan))
        for mode, choice, chat_id, expected in (
                ("current", "oc_stale", "oc_stale_id", self.scope.chat_id),
                ("current", ["bad", "inactive"], {"bad": "inactive"}, self.scope.chat_id),
                ("group", "oc_selected", "oc_stale", "oc_selected"),
                ("group", "oc_selected", {"bad": "inactive"}, "oc_selected"),
                ("id", "oc_stale", "oc_private", "oc_private"),
                ("id", ["bad", "inactive"], " oc_private ", "oc_private")):
            with self.subTest(mode=mode, chat_id=chat_id):
                decoded = decode_schedule_action(scope=self.scope, value=None,
                    form={**values, "cron_target_mode": mode, "cron_group_id": choice, "cron_chat_id": chat_id})
                self.assertEqual(decoded.payload.get("chat_id"), expected)

    def test_missing_target_mode_is_not_inferred_from_id(self):
        values = form_values(schedule_form_card(self.scope, projects=[self.project],
            default_timezone="UTC", plan=self.plan))
        values.pop("cron_target_mode")
        values["cron_chat_id"] = "oc_explicit_private"
        with self.assertRaises(CardActionError):
            decode_schedule_action(scope=self.scope, value=None, form=values)
        with self.assertRaises(CardActionError):
            schedule_retry_card(app_id="app", chat_id=self.scope.chat_id, value=None,
                form=values, notice="检查后重试", projects=[self.project], form_view=CODEX_FORM)

    def test_empty_id_does_not_fall_back_and_retry_retains_selected_mode(self):
        values = form_values(schedule_form_card(self.scope, projects=[self.project],
            default_timezone="UTC", plan=self.plan))
        for empty in ("", " ", None):
            with self.subTest(empty=empty):
                submitted = {**values, "cron_target_mode": "id", "cron_group_id": "oc_stale",
                    "cron_chat_id": empty}
                with self.assertRaises(CardActionError):
                    decode_schedule_action(scope=self.scope, value=None, form=submitted)
                _, retry = schedule_retry_card(app_id="app", chat_id=self.scope.chat_id, value=None,
                    form=submitted, notice="请填写聊天 ID", projects=[self.project], form_view=CODEX_FORM)
                self.assertEqual(form_values(retry)["cron_target_mode"], "id")
                self.assertFalse(form_values(retry)["cron_chat_id"].strip())

    def test_empty_group_does_not_fall_back_to_id_and_failed_draft_is_retained(self):
        values = form_values(schedule_form_card(self.scope, projects=[self.project], default_timezone="UTC", plan=self.plan))
        values.update(cron_target_mode="group", cron_group_id="", cron_chat_id="oc_old")
        with self.assertRaisesRegex(CardActionError, "请选择飞书群聊"):
            decode_schedule_action(scope=self.scope, value=None, form=values)
        _, retry = schedule_retry_card(app_id="app", chat_id=self.scope.chat_id, value=None, form=values,
            notice="请选择飞书群聊", projects=[self.project], form_view=CODEX_FORM)
        restored = form_values(retry)
        self.assertNotIn("cron_group_id", restored)
        self.assertEqual(restored["cron_chat_id"], "oc_old")
        self.assertEqual(restored["cron_target_mode"], "group")
        self.assertEqual(restored["cron_instructions__plan-one:2"], self.plan["instructions"])
        for malformed in ({"cron_target_mode": "unknown"}, {"cron_target_mode": ["id", "group"]},
                {"cron_target_mode": "id", "cron_chat_id": ["oc_bad"]}):
            with self.subTest(malformed=malformed), self.assertRaises(CardActionError):
                decode_schedule_action(scope=self.scope, value=None, form={**values, **malformed})
        del values["cron_target_mode"]
        with self.assertRaises(CardActionError):
            decode_schedule_action(scope=self.scope, value=None, form=values)

    def test_group_options_have_avatars_disambiguation_and_no_repeated_topic_label(self):
        groups = (AvailableChat("oc_one", "研发", "group", False), AvailableChat("oc_two", "研发", "group", False))
        card = schedule_form_card(self.scope, projects=[self.project], default_timezone="UTC",
            chat_snapshot=ChatSearchSnapshot("研发", groups, {"oc_one": "img_one", "oc_two": "img_two"}))
        group = next(item for item in elements(card.card, "select_static") if item["name"] == "cron_group_id")
        self.assertFalse(group["required"])
        self.assertEqual([item["icon"]["img_key"] for item in group["options"]], ["img_one", "img_two"])
        self.assertEqual(len({item["text"]["content"] for item in group["options"]}), 2)
        self.assertNotIn("新话题", str(group["options"]))
        self.assertIn("https://open.feishu.cn/document/server-docs/group/chat/chat-id-description", str(card.card))
        self.assertIn("查找群聊", [item["text"]["content"] for item in elements(card.card, "button")])

    def test_new_target_defaults_to_current_and_edit_preserves_saved_destination(self):
        group = AvailableChat(self.scope.chat_id, "当前群", "group", False)
        group_values = form_values(schedule_form_card(self.scope, projects=[self.project],
            default_timezone="UTC", chats=[group]))
        self.assertEqual(group_values["cron_target_mode"], "current")
        self.assertNotIn("cron_group_id", group_values)
        private = FeishuScope("app", "oc_private", ScopeKind.TOPIC, "omt_private")
        values = form_values(schedule_form_card(private, projects=[self.project], default_timezone="UTC", chats=[group]))
        self.assertEqual((values["cron_target_mode"], values["cron_chat_id"]), ("current", ""))
        edit = form_values(schedule_form_card(private, projects=[self.project], default_timezone="UTC",
            plan={**self.plan, "chat_id": "oc_saved_private"}, chats=[group]))
        self.assertEqual((edit["cron_target_mode"], edit["cron_chat_id"]), ("id", "oc_saved_private"))
        self.assertEqual(decode_schedule_action(scope=private, value=None, form=edit).payload["chat_id"], "oc_saved_private")
        for groups, expected_mode in (([group], "group"), ([], "id")):
            with self.subTest(groups=groups):
                edit = form_values(schedule_form_card(private, projects=[self.project], default_timezone="UTC",
                    plan=self.plan, chats=groups, chat_directory_error="目录暂不可读" if not groups else None))
                self.assertEqual(edit["cron_target_mode"], expected_mode)
                self.assertEqual(decode_schedule_action(scope=private, value=None, form=edit).payload["chat_id"], self.plan["chat_id"])

    def test_current_mode_uses_chat_from_verified_scope_for_group_private_and_topics(self):
        for scope in (FeishuScope("app", "oc_group", ScopeKind.GROUP),
                FeishuScope("app", "oc_private", ScopeKind.DIRECT),
                self.scope, FeishuScope("app", "oc_private", ScopeKind.TOPIC, "omt_private")):
            with self.subTest(scope=scope):
                card = schedule_form_card(scope, projects=[self.project], default_timezone="UTC")
                form = form_values(card)
                form[next(name for name in form if name.startswith("cron_name"))] = "当前聊天任务"
                form.update(cron_instructions="检查明确资源", cron_kind="daily")
                modes = next(item for item in elements(card.card, "select_static") if item["name"] == "cron_target_mode")
                self.assertEqual([item["value"] for item in modes["options"]], ["current", "group", "id"])
                self.assertEqual(decode_schedule_action(scope=scope, value=None, form=form).payload["chat_id"], scope.chat_id)

    def test_directory_search_preserves_full_form_without_saving_or_required_fields(self):
        snapshot = ChatSearchSnapshot("旧词", tuple(AvailableChat(f"oc_{index}", f"群 {index}", "group", False)
            for index in range(21)), {})
        card = schedule_form_card(self.scope, projects=[self.project], default_timezone="UTC", plan=self.plan,
            chat_snapshot=snapshot)
        for tag in ("input", "select_static", "multi_select_static", "date_picker", "picker_time"):
            self.assertTrue(all(not node["required"] for node in elements(card.card, tag)))
        values = form_values(card)
        name = next(key for key in values if key.startswith("cron_name"))
        values[name] = ""
        values.update(cron_chat_query=" 新词 ", cron_target_mode="group", cron_group_id="oc_0", cron_chat_id="oc_inactive", cron_chat_page="2", cron_auto_archive="true")
        values["cron_instructions__plan-one:2"] = "未完成但要保留的任务"
        values["cron_timezone"] = "invalid-zone"
        action = decode_schedule_action(scope=self.scope, value=callback(card, "跳转"), form=values)
        self.assertEqual(action.action, "page_chats")
        self.assertEqual(action.payload["snapshot"].query, snapshot.query)
        self.assertEqual([chat.chat_id for chat in action.payload["snapshot"].chats], [chat.chat_id for chat in snapshot.chats])
        self.assertEqual(action.payload["page"], 2)
        self.assertEqual(action.payload["draft"].fields["cron_chat_query"], " 新词 ")
        self.assertEqual(action.payload["draft"].meta["expected_revision"], 2)
        self.assertEqual(action.request_id, option_value(values["cron_project"])["request_id"])
        retry = schedule_draft_card(action.payload["draft"],
            notice="找到更多群聊", projects=[self.project],
            chat_snapshot=action.payload["snapshot"], chat_page=action.payload["page"])
        restored = form_values(retry)
        self.assertEqual(restored["cron_group_id"], "oc_0")
        self.assertEqual(restored["cron_auto_archive"], "true")
        options = next(node["options"] for node in elements(retry.card, "select_static") if node["name"] == "cron_group_id")
        self.assertEqual([item["value"] for item in options], ["oc_20", "oc_0"])
        self.assertEqual(restored["cron_chat_id"], "oc_inactive")
        self.assertEqual(restored["cron_timezone"], "invalid-zone")
        self.assertEqual(restored["cron_instructions__plan-one:2"], "未完成但要保留的任务")
        self.assertEqual(option_value(restored["cron_project"])["request_id"], action.request_id)
        with self.assertRaises(CardActionError):
            decode_schedule_action(scope=self.scope, value=None, form=restored)
        fresh = decode_schedule_action(scope=self.scope, value=callback(card, "查找群聊"), form=values)
        self.assertEqual(fresh.payload["query"], "新词")
        self.assertNotIn("snapshot", fresh.payload)
        self.assertEqual(fresh.payload["draft"].target.choice, "")
        self.assertEqual(fresh.payload["draft"].target.chat_id, "oc_inactive")
        self.assertEqual(form_values(schedule_draft_card(fresh.payload["draft"], projects=[self.project]))["cron_auto_archive"], "true")

    def test_group_jump_validates_page_and_snapshot_and_save_ignores_page(self):
        snapshot = ChatSearchSnapshot("", tuple(AvailableChat(f"oc_{index}", "同名", "group", False)
            for index in range(21)), {})
        card = schedule_form_card(self.scope, projects=[self.project], default_timezone="UTC", plan=self.plan,
            chat_snapshot=snapshot)
        jump = callback(card, "跳转")
        values = form_values(card)
        for page in (None, "", "-1", "3", "01", "１", 1, {"page": "1"}):
            with self.subTest(page=page), self.assertRaises(CardActionError):
                decode_schedule_action(scope=self.scope, value=jump, form={**values, "cron_chat_page": page})
        corrupted = copy.deepcopy(jump)
        corrupted["payload"]["snapshot"]["chats"].append(corrupted["payload"]["snapshot"]["chats"][0])
        with self.assertRaises(CardActionError):
            decode_schedule_action(scope=self.scope, value=corrupted, form={**values, "cron_chat_page": "1"})
        old = copy.deepcopy(callback(card, "查找群聊"))
        old["payload"] = {"query": "旧词", "cursor": "next"}
        with self.assertRaisesRegex(CardActionError, "重新查找"):
            decode_schedule_action(scope=self.scope, value=old, form=values)
        saved = decode_schedule_action(scope=self.scope, value=None, form={**values, "cron_chat_page": "999"})
        self.assertEqual(saved.action, "save")
        self.assertEqual(saved.payload["instructions"], self.plan["instructions"])
        for page in range(3):
            displayed = schedule_form_card(self.scope, projects=[self.project], default_timezone="UTC",
                chat_snapshot=snapshot, chat_page=page)
            group = next(item for item in elements(displayed.card, "select_static") if item["name"] == "cron_group_id")
            self.assertTrue(all(" · " in item["text"]["content"] for item in group["options"]))

    def test_single_page_and_empty_search_do_not_add_paging_controls(self):
        for groups in ((), (AvailableChat("oc_one", "研发", "group", False),)):
            with self.subTest(groups=groups):
                card = schedule_form_card(self.scope, projects=[self.project], default_timezone="UTC",
                    chat_snapshot=ChatSearchSnapshot("研发", groups, {}))
                self.assertNotIn("跳转", [node["text"]["content"] for node in elements(card.card, "button")])
                self.assertNotIn("cron_chat_page", form_values(card))
                self.assertNotIn("snapshot", str(callback(card, "查找群聊")))

    def test_group_capacity_never_silently_truncates_candidates_or_task_content(self):
        groups = [AvailableChat(f"oc_{index}", "群" * 200, "group", False) for index in range(80)]
        with self.assertRaises(CardActionError):
            schedule_form_card(self.scope, projects=[self.project], default_timezone="UTC", plan=self.plan,
                chat_snapshot=ChatSearchSnapshot("群", tuple(groups), {}))
        fallback = schedule_form_card(self.scope, projects=[self.project], default_timezone="UTC", plan=self.plan,
            chat_directory_error="本批选项太多，请缩小关键词")
        self.assertEqual(form_values(fallback)["cron_instructions__plan-one:2"], self.plan["instructions"])
        self.assertIn("查找群聊", [item["text"]["content"] for item in elements(fallback.card, "button")])

    def test_search_and_retry_keep_full_catalog_and_pending_inherited_tuning(self):
        card = schedule_form_card(self.scope, projects=[self.project], default_timezone="UTC", catalog=self.catalog)
        form = form_values(card)
        form.update(cron_session_effort="low", cron_chat_query="研发")
        original_options = {node["name"]: node["options"] for node in elements(card.card, "select_static")
            if node["name"] in {"cron_session_model", "cron_session_effort", "cron_session_speed"}}
        action = decode_schedule_action(scope=self.scope, value=callback(card, "查找群聊"), form=form)
        searched = schedule_draft_card(action.payload["draft"], projects=[self.project], catalog=self.catalog,
            chat_snapshot=ChatSearchSnapshot("研发", (AvailableChat("oc_result", "研发", "group", False),), {}))
        _, retried = schedule_retry_card(app_id="app", chat_id=self.scope.chat_id, value=None,
            form=form, projects=[self.project], catalog=self.catalog, notice="请补充任务内容", form_view=CODEX_FORM)
        for rendered in (searched, retried):
            with self.subTest(card=rendered.card["header"]):
                self.assertEqual({node["name"]: node["options"] for node in elements(rendered.card, "select_static")
                    if node["name"] in original_options}, original_options)
                restored = form_values(rendered)
                self.assertEqual(restored["cron_session_effort"], "low")
                self.assertEqual(restored["cron_session_model"], form["cron_session_model"])
                self.assertNotIn("模型目录暂不可用", str(rendered.card))

    def test_search_keeps_incomplete_explicit_model_choices_without_saving(self):
        card = schedule_form_card(self.scope, projects=[self.project], default_timezone="UTC", catalog=self.catalog)
        form = form_values(card)
        model = next(node for node in elements(card.card, "select_static") if node["name"] == "cron_session_model")
        form.update(cron_session_model=model["options"][1]["value"], cron_session_effort="", cron_session_speed="")
        action = decode_schedule_action(scope=self.scope, value=callback(card, "查找群聊"), form=form)
        self.assertEqual(action.action, "search_chats")
        rendered = schedule_draft_card(action.payload["draft"], projects=[self.project], catalog=self.catalog,
            chat_snapshot=ChatSearchSnapshot("", (), {}))
        restored = form_values(rendered)
        self.assertEqual(restored["cron_session_model"], form["cron_session_model"])
        self.assertEqual(restored["cron_session_effort"], "")
        self.assertEqual(restored["cron_session_speed"], "")
        with self.assertRaises(CardActionError):
            decode_schedule_action(scope=self.scope, value=None, form=restored)
        for omitted in (("cron_session_effort",), ("cron_session_speed",), ("cron_session_effort", "cron_session_speed")):
            with self.subTest(omitted=omitted):
                blank = {key: (None if key in {"cron_session_effort", "cron_session_speed"} else value)
                    for key, value in form.items() if key not in omitted}
                action = decode_schedule_action(scope=self.scope, value=callback(card, "查找群聊"), form=blank)
                rendered = schedule_draft_card(action.payload["draft"], projects=[self.project], catalog=self.catalog,
                    chat_snapshot=ChatSearchSnapshot("", (), {}))
                restored = form_values(rendered)
                self.assertEqual((restored["cron_session_effort"], restored["cron_session_speed"]), ("", ""))
                self.assertEqual(restored["cron_session_model"], form["cron_session_model"])
                with self.assertRaises(CardActionError):
                    decode_schedule_action(scope=self.scope, value=None, form=restored)

    def test_search_rejects_unknown_fields_and_accepts_unfilled_query(self):
        card = schedule_form_card(self.scope, projects=[self.project], default_timezone="UTC")
        form = form_values(card)
        search = callback(card, "查找群聊")
        for value in (None, ""):
            blank = {**form, "cron_chat_query": value, "cron_instructions": value, "cron_date": value, "cron_at": value}
            blank[next(key for key in form if key.startswith("cron_name"))] = value
            action = decode_schedule_action(scope=self.scope, value=search, form=blank)
            self.assertEqual(action.payload["query"], "")
            restored = form_values(schedule_draft_card(action.payload["draft"], projects=[self.project],
                chat_snapshot=ChatSearchSnapshot("", (), {})))
            self.assertEqual(restored["cron_instructions"], "")
            self.assertEqual(restored["cron_at"], "")
        without_query = {key: value for key, value in form.items() if key != "cron_chat_query"}
        self.assertEqual(decode_schedule_action(scope=self.scope, value=search, form=without_query).payload["query"], "")
        for extra in ({"unknown": "value"}, {"cron_timezone__UTC": "UTC"}, {"cron_session_unknown": "value"}):
            with self.subTest(extra=extra), self.assertRaises(CardActionError):
                decode_schedule_action(scope=self.scope, value=search, form={**form, **extra})

    def test_binding_target_chat_and_topic_remain_readonly_after_retry(self):
        card = schedule_form_card(self.scope, projects=[], default_timezone="UTC", target_binding_id="binding-fixed",
            target_chat_id="oc_exact", target_chat_label="准确群名", target_topic_id="omt_exact", target_label="原问题")
        values = form_values(card)
        self.assertFalse({"cron_target_mode", "cron_group_id", "cron_chat_id", "cron_chat_query"} & values.keys())
        self.assertIn("oc_exact", str(card.card))
        self.assertIn("omt_exact", str(card.card))
        _, retry = schedule_retry_card(app_id="app", chat_id=self.scope.chat_id, value=None, form=values,
            notice="保留任务", projects=[], form_view=CODEX_FORM)
        self.assertIn("准确群名", str(retry.card))
        self.assertIn("omt_exact", str(retry.card))
        self.assertEqual(option_value(form_values(retry)["cron_project"])["target_binding_id"], "binding-fixed")

    def test_binding_create_freezes_exact_target_and_omits_copied_configuration(self):
        manager = schedule_manager_card(self.scope, {"plans": []}, current_binding_id="binding-original",
            backend_name=CODEX_POLICY.display_name)
        create = decode_schedule_action(scope=self.scope, value=callback(manager, "在当前 Agent 会话中定时执行"))
        self.assertEqual(create.payload, {"target_kind": "binding", "target_binding_id": "binding-original"})
        card = schedule_form_card(self.scope, projects=[], default_timezone="UTC",
            target_binding_id=create.payload["target_binding_id"])
        values = form_values(card)
        values[next(key for key in values if key.startswith("cron_name"))] = "稍后检查"
        values.update(cron_instructions="继续检查刚才的问题", cron_kind="interval", cron_every_minutes="10")
        action = decode_schedule_action(scope=self.scope, value=None, form=values)
        self.assertEqual(action.payload["target_binding_id"], "binding-original")
        self.assertEqual(action.payload["target_kind"], "binding")
        self.assertFalse({"project", "chat_id", "session_settings"} & action.payload.keys())
        self.assertFalse(any(name.startswith("cron_session_") for name in values))
        self.assertNotIn("cron_chat_id", values)
        for extra in ({"cron_chat_id": "other"}, {"cron_session_context_mode": "current-only"}):
            with self.subTest(extra=extra), self.assertRaises(CardActionError):
                decode_schedule_action(scope=self.scope, value=None, form={**values, **extra})
        _, retried = schedule_retry_card(app_id="app", chat_id=self.scope.chat_id,
            value=None, form=values, notice="请核查后重试", projects=[], form_view=CODEX_FORM)
        retry = decode_schedule_action(scope=self.scope, value=None, form=form_values(retried))
        self.assertEqual(retry.payload, action.payload)
        self.assertEqual(retry.request_id, action.request_id)

    def test_binding_edit_and_paused_state_preserve_identity_and_acceptance_semantics(self):
        plan = {**self.plan, "target_kind": "binding", "target_binding_id": "original",
            "target_label": "正在检查的问题", "session_settings": None,
            "blocked_reason": "target_inactive", "enabled": True, "can_run_now": False}
        edit = schedule_form_card(self.scope, projects=[], default_timezone="UTC", plan=plan,
            target_binding_id="different-current")
        decoded = decode_schedule_action(scope=self.scope, value=None, form=form_values(edit))
        self.assertEqual(decoded.payload["target_binding_id"], "original")
        self.assertEqual(decoded.payload["expected_revision"], self.plan["revision"])
        card = schedule_manager_card(self.scope, {"plans": [plan]}, selected={"plan": plan},
            runs={"runs": [{"target_kind": "binding", "status": state} for state in
                ("input_started", "input_steered", "input_unknown")]}, backend_name=CODEX_POLICY.display_name)
        text = str(card.card)
        self.assertIn("启停：已启用", text)
        self.assertIn("自动暂停", text)
        for label in ("已启动新一轮", "已追加当前任务", "输入接收情况待确认"):
            self.assertIn(label, text)
        self.assertNotIn("结果投递：", text)
        self.assertNotIn("立即运行", [button.get("text", {}).get("content") for button in elements(card.card, "button")])
        self.assertEqual(callback(card, "暂停")["payload"]["enabled"], False)

    def test_forms_use_supported_feishu_controls(self):
        for card in (schedule_manager_card(self.scope, {"plans": [self.plan]}, backend_name=CODEX_POLICY.display_name),
                schedule_form_card(self.scope, projects=[self.project], default_timezone="UTC")):
            for tag in ("select_static", "multi_select_static", "date_picker", "picker_time"):
                for control in elements(card.card, tag):
                    self.assertNotIn("label", control)  # Real Feishu error 200621.
                    self.assertNotIn("initial_options", control)
                    self.assertTrue(control["name"])
                    self.assertNotIn("behaviors", control)
            names = [item["name"] for tag in ("input", "select_static", "multi_select_static", "date_picker", "picker_time", "button") for item in elements(card.card, tag) if "name" in item]
            self.assertEqual(len(names), len(set(names)))
            self.assertTrue(all(len(name) <= 100 for name in names))
        for control in sum((elements(card.card, tag) for tag in ("multi_select_static", "date_picker", "picker_time")), []):
            self.assertFalse(control["required"])
        interval = next(item for item in elements(card.card, "input") if item["name"].startswith("cron_every_minutes"))
        self.assertFalse(interval["required"])
        self.assertTrue(any(item["name"].startswith("cron_timezone") for item in elements(card.card, "input")))
        self.assertFalse(any(item["name"].startswith("cron_timezone") for panel in elements(card.card, "collapsible_panel") for item in elements(panel, "input")))
        self.assertEqual([item["text"]["content"] for item in elements(card.card, "button")], ["查找群聊", "加载 worktree 选项", "创建任务", "取消"])

    def test_edit_field_identity_fits_real_topic_and_uuid_plan_limits(self):
        self.scope = FeishuScope("cli_" + "a" * 16, "oc_" + "a" * 32, ScopeKind.TOPIC, "omt_" + "b" * 32)
        self.plan.update(id="721a455d-e1b8-482f-828d-22b69e4230ac", revision=123456789)
        self.plan["schedule"] = {"kind": "interval", "timezone": "UTC", "every_minutes": 45, "anchor": 1900000000.123456}
        navigation = {"filter": "all_enabled", "cursor": "a" * 512, "plan_id": self.plan["id"]}
        card = schedule_form_card(self.scope, projects=[self.project], default_timezone="UTC", plan=self.plan, navigation=navigation)
        form = form_values(card)
        self.assertTrue(all(len(name) <= 100 for name in form))
        action = decode_schedule_action(scope=self.scope, value=None, form=form)
        self.assertEqual(action.payload["plan_id"], self.plan["id"])
        self.assertEqual(action.payload["expected_revision"], self.plan["revision"])
        self.assertEqual(action.payload["schedule"]["anchor"], self.plan["schedule"]["anchor"])
        self.assertEqual(action.navigation, navigation)

    def test_obsolete_form_identity_is_rejected(self):
        meta = {"scope": self.scope.key, "kind": "once", "request_id": "old-form"}
        encoded = base64.urlsafe_b64encode(json.dumps(meta).encode()).decode().rstrip("=")
        for prefix in ("cron_name_v1__", "cron_name_v2__", "cron_name_v3__", "cron_name_v4__", "cron_name_v5__", "cron_name_v6__"):
            with self.subTest(prefix=prefix):
                form = {prefix + encoded: "旧卡片", "cron_instructions": "旧指令", "cron_project": "work", "cron_chat_id": "",
                    "cron_timezone": "UTC", "cron_at": "2030-09-10T09:00+08:00"}
                self.assertFalse(is_schedule_card_action(None, form))
                with self.assertRaises(CardActionError):
                    decode_schedule_action(scope=self.scope, value=None, form=form)

    def test_current_form_rejects_duplicate_or_incomplete_plan_revision(self):
        form = form_values(schedule_form_card(self.scope, projects=[self.project], default_timezone="UTC", plan=self.plan))
        instructions = next(name for name in form if name.startswith("cron_instructions__"))
        malformed_forms = [
            {**form, "cron_instructions": "duplicate base field"},
            {**form, "cron_instructions__another-plan:3": "duplicate decorated field"},
        ]
        for reference in ("plan-one", "plan-one:0", "plan-one:true", ":2"):
            malformed = dict(form)
            malformed["cron_instructions__" + reference] = malformed.pop(instructions)
            malformed_forms.append(malformed)
        for malformed in malformed_forms:
            with self.subTest(fields=list(malformed)):
                with self.assertRaises(CardActionError):
                    decode_schedule_action(scope=self.scope, value=None, form=malformed)
                with self.assertRaises(CardActionError):
                    schedule_retry_card(app_id="app", chat_id=self.scope.chat_id, value=None, form=malformed,
                        notice="retry", projects=[self.project], form_view=CODEX_FORM)

    def test_current_form_requires_only_selected_frequency_fields(self):
        once = form_values(schedule_form_card(self.scope, projects=[self.project], default_timezone="UTC"))
        once[next(name for name in once if name.startswith("cron_name"))] = "一次性计划"
        once.update(cron_instructions="检查明确资源", cron_date="2030-09-10", cron_at="09:00")
        missing_date = dict(once)
        missing_date.pop("cron_date")
        obsolete_time = {**once, "cron_at": "2030-09-10T09:00+08:00"}
        for malformed in (missing_date, obsolete_time):
            with self.subTest(form=malformed), self.assertRaises(CardActionError):
                decode_schedule_action(scope=self.scope, value=None, form=malformed)
        required_by_kind = {"once": ("cron_date", "cron_at"), "daily": ("cron_at",),
            "weekly": ("cron_at", "cron_weekdays"), "interval": ("cron_every_minutes",)}
        for kind, required in required_by_kind.items():
            form = {**once, "cron_kind": kind}
            for missing in required:
                for value in (None, ""):
                    with self.subTest(kind=kind, missing=missing, value=value), self.assertRaises(CardActionError):
                        decode_schedule_action(scope=self.scope, value=None, form={**form, missing: value})
            for unused in {"cron_date", "cron_at", "cron_weekdays", "cron_every_minutes"} - set(required):
                form.pop(unused, None)
            action = decode_schedule_action(scope=self.scope, value=None, form=form)
            self.assertEqual(action.payload["schedule"]["kind"], kind)
        for invalid in (None, "", "cron", True):
            with self.subTest(kind=invalid), self.assertRaises(CardActionError):
                decode_schedule_action(scope=self.scope, value=None, form={**once, "cron_kind": invalid})

    def test_switching_frequency_ignores_unselected_values_and_prior_rule_evidence(self):
        self.plan["schedule"] = {"kind": "interval", "timezone": "UTC", "every_minutes": 45, "anchor": 120.0}
        interval = form_values(schedule_form_card(self.scope, projects=[self.project], default_timezone="UTC", plan=self.plan))
        minutes = next(key for key in interval if key.startswith("cron_every_minutes"))
        interval[minutes] = "invalid but unused"
        interval.update(cron_kind="daily", cron_date="invalid but unused", cron_weekdays="invalid but unused")
        daily = decode_schedule_action(scope=self.scope, value=None, form=interval)
        self.assertEqual(daily.payload["schedule"], {"kind": "daily", "timezone": "UTC", "at": "09:00", "end_at": None})
        self.plan["schedule"] = {"kind": "once", "timezone": "America/New_York", "at": "2030-11-03T01:30-05:00"}
        once = form_values(schedule_form_card(self.scope, projects=[self.project], default_timezone="UTC", plan=self.plan))
        once.update(cron_kind="interval", cron_date=None, cron_at=None, cron_weekdays=None, cron_every_minutes="7")
        repeated = decode_schedule_action(scope=self.scope, value=None, form=once)
        self.assertEqual(repeated.payload["schedule"], {"kind": "interval", "timezone": "America/New_York", "every_minutes": 7, "end_at": None})

    def test_recurring_deadline_create_roundtrip_and_once_ignores_it(self):
        card = schedule_form_card(self.scope, projects=[self.project], default_timezone="Asia/Shanghai")
        values = form_values(card)
        values[next(key for key in values if key.startswith("cron_name"))] = "有期限的计划"
        values.update(cron_instructions="检查项目", cron_end_date="2030-09-10 +0000", cron_end_time="18:45 +0000")
        for kind in ("daily", "weekly", "interval"):
            with self.subTest(kind=kind):
                action = decode_schedule_action(scope=self.scope, value=None, form={**values, "cron_kind": kind})
                self.assertEqual(action.payload["schedule"]["end_at"], "2030-09-10T18:45+08:00")
                saved = {**self.plan, "schedule": action.payload["schedule"]}
                edit = schedule_form_card(self.scope, projects=[self.project], default_timezone="UTC", plan=saved)
                edited = decode_schedule_action(scope=self.scope, value=None, form=form_values(edit))
                self.assertEqual(edited.payload["schedule"], action.payload["schedule"])
        once = decode_schedule_action(scope=self.scope, value=None, form={**values, "cron_kind": "once",
            "cron_date": "2030-09-09", "cron_end_date": True, "cron_end_time": "bad"})
        self.assertEqual(once.payload["schedule"], {"kind": "once", "timezone": "Asia/Shanghai", "at": "2030-09-09T09:00+08:00"})

    def test_edit_can_clear_deadline_without_resetting_identity_or_navigation(self):
        self.plan["schedule"].update(end_at="2030-09-10T09:00+08:00")
        navigation = {"filter": "all", "plan_id": self.plan["id"], "cursor": "page-two"}
        card = schedule_form_card(self.scope, projects=[self.project], default_timezone="UTC", plan=self.plan, navigation=navigation)
        original = form_values(card)
        end_time = next(key for key in original if key.startswith("cron_end_time"))
        expected = self.plan["schedule"]
        for clear_end in (False, True):
            with self.subTest(clear_end=clear_end):
                values = dict(original)
                if clear_end:
                    values.update(cron_end_date="", **{end_time: ""})
                action = decode_schedule_action(scope=self.scope, value=None, form=values)
                self.assertEqual(action.payload["schedule"], {**expected,
                    "end_at": None if clear_end else expected["end_at"]})
                self.assertEqual(action.payload["expected_revision"], self.plan["revision"])
                self.assertEqual(action.navigation, navigation)
        cancel = decode_schedule_action(scope=self.scope, value=callback(card, "取消"))
        self.assertEqual(cancel.action, "view")
        self.assertEqual(cancel.payload, {"plan_id": self.plan["id"]})
        self.assertEqual(cancel.navigation, navigation)
        self.assertEqual(self.plan["schedule"], expected)

    def test_recurring_deadline_validation_and_correction_keep_submission_identity(self):
        values = form_values(schedule_form_card(self.scope, projects=[self.project], default_timezone="UTC", plan=self.plan))
        initial = decode_schedule_action(scope=self.scope, value=None, form=values)
        self.assertIsNone(initial.payload["schedule"]["end_at"])
        for date, time in (("2030-09-10", ""), ("", "10:00"), (True, "10:00"),
                ("2030-02-30", "10:00"), ("2030-09-10", "25:00"), ("2030-09-10", True)):
            with self.subTest(date=date, time=time), self.assertRaises(CardActionError):
                decode_schedule_action(scope=self.scope, value=None, form={**values, "cron_end_date": date, "cron_end_time": time})
        corrected = decode_schedule_action(scope=self.scope, value=None, form={**values, "cron_end_date": "2030-09-10", "cron_end_time": "10:00"})
        self.assertEqual(corrected.payload["schedule"]["end_at"], "2030-09-10T10:00+08:00")
        self.assertEqual(corrected.request_id, initial.request_id)

    def test_recurring_end_picker_rejects_dst_gap_and_ambiguity_but_keeps_original_overlap(self):
        self.plan["schedule"] = {"kind": "weekly", "timezone": "America/New_York", "at": "09:00", "weekdays": [1],
            "end_at": "2030-11-03T01:30-05:00"}
        form = form_values(schedule_form_card(self.scope, projects=[self.project], default_timezone="UTC", plan=self.plan))
        end_time = next(key for key in form if key.startswith("cron_end_time"))
        self.assertEqual(form["cron_end_date"], "2030-11-03")
        self.assertEqual(form[end_time], "01:30")
        action = decode_schedule_action(scope=self.scope, value=None, form=form)
        self.assertEqual(action.payload["schedule"], self.plan["schedule"])
        gap = {**form, "cron_end_date": "2030-03-10 +0800", end_time: "02:30 +0800"}
        with self.assertRaises(CardActionError):
            decode_schedule_action(scope=self.scope, value=None, form=gap)
        changed = {**form, end_time: "01:45"}
        with self.assertRaisesRegex(CardActionError, "出现两次"):
            decode_schedule_action(scope=self.scope, value=None, form=changed)
        form["cron_end_time"] = form.pop(end_time)
        with self.assertRaisesRegex(CardActionError, "出现两次"):
            decode_schedule_action(scope=self.scope, value=None, form=form)

    def test_recurring_end_evidence_is_ignored_for_once_and_rejects_duplicate_fields(self):
        self.plan["schedule"].update(end_at="2030-09-10T09:00+08:00")
        form = form_values(schedule_form_card(self.scope, projects=[self.project], default_timezone="UTC", plan=self.plan))
        with self.assertRaises(CardActionError):
            decode_schedule_action(scope=self.scope, value=None, form={**form, "cron_end_time": "09:00"})
        end_time = next(key for key in form if key.startswith("cron_end_time"))
        form.update(cron_kind="once", cron_date="2030-09-09", cron_end_date="bad")
        form["cron_end_time__bad"] = form.pop(end_time)
        action = decode_schedule_action(scope=self.scope, value=None, form=form)
        self.assertNotIn("end_at", action.payload["schedule"])

    def test_selected_recurring_plan_shows_deadline_and_generic_ended_status(self):
        self.plan.update(status="ended")
        self.plan["schedule"].update(end_at="2030-09-10T01:00+00:00")
        detail = schedule_manager_card(self.scope, {"plans": [self.plan]}, selected={"plan": self.plan},
            backend_name=CODEX_POLICY.display_name)
        text = str(detail.card)
        self.assertIn("2030-09-10T09:00+08:00", text)
        self.assertNotIn("一次性计划已结束", text)
        self.assertIn("计划已结束", text)

    def test_run_now_uses_saved_revision_and_preserves_navigation_for_paused_or_ended_plans(self):
        navigation = {"filter": "all", "cursor": "page-two", "plan_id": self.plan["id"]}
        for status, enabled in (("enabled", True), ("paused", False), ("ended", True)):
            with self.subTest(status=status):
                plan = {**self.plan, "status": status, "enabled": enabled}
                card = schedule_manager_card(self.scope, {"plans": [plan]}, selected={"plan": plan}, navigation=navigation,
                    backend_name=CODEX_POLICY.display_name)
                value = callback(card, "立即运行")
                decoded = decode_schedule_action(scope=self.scope, value=value)
                self.assertEqual(decoded.action, "run_now")
                self.assertEqual(decoded.payload, {"plan_id": self.plan["id"], "expected_revision": self.plan["revision"]})
                self.assertEqual(decoded.navigation, navigation)
                self.assertIn("原定时安排保持不变", str(card.card))
                with self.assertRaises(CardActionError):
                    decode_schedule_action(scope=self.scope, value={**value, "payload": {**value["payload"], "instructions": "override"}})
                redrawn = schedule_manager_card(self.scope, {"plans": [plan]}, selected={"plan": plan}, navigation=navigation,
                    backend_name=CODEX_POLICY.display_name)
                self.assertNotEqual(callback(redrawn, "立即运行")["request_id"], decoded.request_id)

    def test_run_now_blocked_plan_explains_reason_and_keeps_refresh_control(self):
        for plan_fields, detail_fields, reason in (
            ({}, {}, "暂不能立即运行"),
            ({}, {"inflight": True}, "上次首轮执行尚未确认结束"),
            ({"inflight": True}, {}, "上次首轮执行尚未确认结束"),
            ({"blocked_reason": "blocked_unknown"}, {}, "执行状态待确认"),
            ({"blocked_reason": "project_disabled"}, {}, "Project 已停用"),
            ({"blocked_reason": "project_unavailable"}, {}, "Project 不可用"),
        ):
            with self.subTest(reason=reason):
                plan = {**self.plan, **plan_fields, "can_run_now": False}
                card = schedule_manager_card(self.scope, {"plans": [plan]}, selected={"plan": plan, **detail_fields},
                    backend_name=CODEX_POLICY.display_name)
                self.assertNotIn("立即运行", [button.get("text", {}).get("content") for button in elements(card.card, "button")])
                self.assertIn(reason, str(card.card))
                self.assertEqual(callback(card, "刷新任务")["payload"], {"plan_id": self.plan["id"]})

    def test_latest_and_run_history_identify_manual_and_scheduled_trigger_sources(self):
        self.plan["latest_run"] = {"due_local": "2030-09-10T09:00+08:00", "trigger_source": "manual"}
        card = schedule_manager_card(self.scope, {"plans": [self.plan]}, selected={"plan": self.plan}, runs={"runs": [
            {"trigger_source": "manual", "status": "starting"},
            {"trigger_source": "scheduled", "status": "completed"},
        ]}, backend_name=CODEX_POLICY.display_name)
        text = str(card.card)
        self.assertIn("2030-09-10T09:00+08:00 · 手动触发", text)
        self.assertIn("来源：手动触发", text)
        self.assertIn("来源：定时触发", text)

    def test_run_now_retry_preserves_exact_operation_and_renews_transport_identity(self):
        detail = schedule_manager_card(self.scope, {"plans": [self.plan]}, selected={"plan": self.plan},
            backend_name=CODEX_POLICY.display_name)
        value = callback(detail, "立即运行")
        recovered_scope, card = schedule_retry_card(app_id="app", chat_id=self.scope.chat_id,
            value=value, form=None, notice="本次触发响应未知", projects=[self.project], form_view=CODEX_FORM)
        retry = callback(card, "重试刚才的操作")
        self.assertEqual(recovered_scope, self.scope)
        self.assertEqual(decode_schedule_action(scope=self.scope, value=retry), decode_schedule_action(scope=self.scope, value=value))
        self.assertNotEqual(retry["nonce"], value["nonce"])

    def test_empty_form_value_on_navigation_still_decodes_button(self):
        value = callback(schedule_manager_card(self.scope, {"plans": []}, backend_name=CODEX_POLICY.display_name), "新建独立话题任务")
        self.assertEqual(decode_schedule_action(scope=self.scope, value=value, form={}).action, "new")

    def test_once_picker_rejects_dst_gap_and_preserves_exact_overlap_on_edit(self):
        self.plan["schedule"] = {"kind": "once", "timezone": "America/New_York", "at": "2030-11-03T01:30-05:00"}
        form = form_values(schedule_form_card(self.scope, projects=[self.project], default_timezone="UTC", plan=self.plan))
        action = decode_schedule_action(scope=self.scope, value=None, form=form)
        self.assertEqual(action.payload["schedule"]["at"], "2030-11-03T01:30-05:00")
        form.update(cron_date="2030-03-10 +0800", cron_at="02:30 +0800")
        with self.assertRaises(CardActionError):
            decode_schedule_action(scope=self.scope, value=None, form=form)

        fresh = form_values(schedule_form_card(self.scope, projects=[self.project], default_timezone="America/New_York"))
        fresh.update(cron_date="2030-11-03", cron_at="01:30")
        with self.assertRaisesRegex(CardActionError, "出现两次"):
            decode_schedule_action(scope=self.scope, value=None, form=fresh)

    def test_client_input_limit_routes_long_existing_instructions_without_truncation(self):
        self.plan["instructions"] = "a" * 1001
        card = schedule_form_card(self.scope, projects=[self.project], default_timezone="UTC", plan=self.plan)
        self.assertNotIn("cron_plan", [item["name"] for item in elements(card.card, "form")])
        self.assertIn(self.plan["instructions"], str(card.card))
        self.assertEqual(callback(card, "暂停")["action"], "enabled")

    def test_edit_keeps_exact_revision_and_interval_anchor(self):
        self.plan["schedule"] = {"kind": "interval", "timezone": "UTC", "every_minutes": 45, "anchor": 120.0}
        card = schedule_form_card(self.scope, projects=[self.project], default_timezone="UTC", plan=self.plan)
        action = decode_schedule_action(scope=self.scope, value=None, form=form_values(card))
        self.assertEqual(action.payload["plan_id"], "plan-one")
        self.assertEqual(action.payload["expected_revision"], 2)
        self.assertEqual(action.payload["schedule"]["anchor"], 120)

    def test_unavailable_project_requires_explicit_replacement_and_preserves_edit(self):
        available = Project("available", Path("/tmp"), True, 2)
        for existing in ({"plan": self.plan}, {"initial_project": "work"}):
            with self.subTest(existing=existing):
                card = schedule_form_card(self.scope, projects=[available], default_timezone="UTC", **existing)
                control = next(item for item in elements(card.card, "select_static") if item["name"] == "cron_project")
                self.assertEqual(option_value(control["initial_option"])["project"], "work")
                self.assertEqual([option_value(item["value"])["project"] for item in control["options"]], ["available", "work"])
                self.assertIn("已停用或不可用", str(card.card))
                form = form_values(card)
                form["cron_auto_archive"] = "true"
                searched = decode_schedule_action(scope=self.scope, value=callback(card, "查找群聊"), form=form)
                self.assertEqual(searched.action, "search_chats")
                self.assertEqual(searched.payload["draft"].meta["project"], "work")
                form["cron_kind"] = "daily"
                name = next(key for key in form if key.startswith("cron_name"))
                form[name] = form[name] or "新计划"
                instructions = next(key for key in form if key.startswith("cron_instructions"))
                form[instructions] = form[instructions] or "新指令"
                self.assertEqual(decode_schedule_action(scope=self.scope, value=None, form=form).payload["project"], "work")
                form["cron_project"] = control["options"][0]["value"]
                with self.assertRaisesRegex(CardActionError, "重新加载"):
                    decode_schedule_action(scope=self.scope, value=None, form=form)
                load = decode_schedule_action(scope=self.scope, value=callback(card, "加载 worktree 选项"), form=form)
                draft = refresh_schedule_workspace(load.payload["draft"], {
                    "projectAlias": "available", "projectRevision": available.revision,
                })
                refreshed = schedule_draft_card(draft, projects=[available])
                action = decode_schedule_action(scope=self.scope, value=None, form=form_values(refreshed))
                self.assertEqual(action.payload["project"], "available")
                self.assertIs(action.payload["auto_archive"], True)
                if "plan" in existing:
                    self.assertEqual(action.payload["instructions"], self.plan["instructions"])
                    self.assertEqual(action.payload["plan_id"], self.plan["id"])
                    self.assertEqual(action.payload["expected_revision"], self.plan["revision"])
                    self.assertEqual(action.payload["chat_id"], self.plan["chat_id"])
        self.assertEqual(self.plan["project_alias"], "work")

    def test_no_available_project_keeps_existing_plan_controls_and_instructions(self):
        card = schedule_form_card(self.scope, projects=[], default_timezone="UTC", plan=self.plan)
        self.assertNotIn("cron_plan", [item["name"] for item in elements(card.card, "form")])
        self.assertIn(self.plan["instructions"], str(card.card))
        self.assertIn("没有可用的 Project", str(card.card))
        self.assertEqual(callback(card, "暂停")["action"], "enabled")
        self.assertEqual(callback(card, "删除计划")["action"], "delete")

    def test_form_submission_identity_is_stable_across_replay_and_validation_correction(self):
        card = schedule_form_card(self.scope, projects=[self.project], default_timezone="UTC", plan=self.plan)
        values = form_values(card)
        first = decode_schedule_action(scope=self.scope, value=None, form=values)
        repeated = decode_schedule_action(scope=self.scope, value=None, form=dict(values))
        self.assertEqual(first, repeated)
        invalid = {**values, "cron_kind": "interval", "cron_every_minutes": "zero"}
        with self.assertRaises(CardActionError):
            decode_schedule_action(scope=self.scope, value=None, form=invalid)
        invalid["cron_every_minutes"] = "15"
        corrected = decode_schedule_action(scope=self.scope, value=None, form=invalid)
        self.assertEqual(corrected.request_id, first.request_id)
        self.assertEqual(corrected.payload["schedule"], {"kind": "interval", "timezone": "Asia/Shanghai", "every_minutes": 15, "end_at": None})
        self.assertEqual(corrected.payload["expected_revision"], self.plan["revision"])
        self.assertEqual([item["text"]["content"] for item in elements(card.card, "button")], ["查找群聊", "加载 worktree 选项", "保存修改", "取消"])

    def test_retry_form_renews_transport_identity_but_keeps_all_business_fields(self):
        self.plan["auto_archive"] = True
        self.plan["schedule"] = {"kind": "interval", "timezone": "America/New_York", "every_minutes": 45,
            "anchor": 1900000000.123456, "end_at": "2030-11-03T01:30-05:00"}
        self.plan["session_settings"] = SessionSettings().merge({"turn_settings": {"model_id": "missing-model", "effort_id": "high", "service_tier_id": "default"},
            "reaction_pulse_enabled": True, "progress_card_enabled": True, "completion_mention_enabled": True, "message_context_mode": "catch-up"}).to_dict()
        navigation = {"filter": "all", "plan_id": self.plan["id"], "cursor": "page-two"}
        original = form_values(schedule_form_card(self.scope, projects=[self.project], default_timezone="UTC", plan=self.plan,
            allow_context_mode=True, navigation=navigation))
        first = decode_schedule_action(scope=self.scope, value=None, form=original)
        self.assertIs(first.payload["auto_archive"], True)
        for _ in range(2):
            restored_scope, retry = schedule_retry_card(app_id=self.scope.app_id, chat_id=self.scope.chat_id,
                value=None, form=original, notice="稍后重试", projects=[], form_view=CODEX_FORM)
            values = form_values(retry)
            self.assertEqual(restored_scope, self.scope)
            self.assertNotEqual(set(values), set(original))
            self.assertEqual(decode_schedule_action(scope=self.scope, value=None, form=values), first)
            self.assertEqual(len(elements(retry.card, "date_picker")), 2)
            self.assertEqual(len(elements(retry.card, "picker_time")), 2)
            self.assertEqual(callback(retry, "取消")["payload"], {"plan_id": self.plan["id"]})
            self.assertTrue(all(len(name) <= 100 for name in values))
            original = values

    def test_retry_form_keeps_invalid_text_and_empty_fields_for_correction(self):
        values = form_values(schedule_form_card(self.scope, projects=[self.project], default_timezone="UTC"))
        name = next(key for key in values if key.startswith("cron_name"))
        values.update(cron_instructions="保留完整文本", cron_kind="once", cron_date="2030-09-10", cron_at="09:00", cron_timezone="wrong-zone")
        _, retry = schedule_retry_card(app_id="app", chat_id=self.scope.chat_id, value=None, form=values, notice="检查时间", projects=[self.project],
            form_view=CODEX_FORM)
        restored = form_values(retry)
        self.assertEqual(restored[next(key for key in restored if key.startswith("cron_name"))], values[name])
        for field in ("cron_instructions", "cron_date", "cron_at", "cron_timezone"):
            self.assertEqual(restored[field], values[field])
        self.assertEqual(len(elements(retry.card, "date_picker")), 2)
        self.assertEqual(len(elements(retry.card, "picker_time")), 2)
        with self.assertRaises(CardActionError):
            decode_schedule_action(scope=self.scope, value=None, form=restored)
        restored[next(key for key in restored if key.startswith("cron_name"))] = "修正后"
        restored.update(cron_date="2030-09-10", cron_at="09:00", cron_timezone="UTC")
        action = decode_schedule_action(scope=self.scope, value=None, form=restored)
        self.assertEqual(action.payload["instructions"], "保留完整文本")
        self.assertEqual(action.request_id, option_value(values["cron_project"])["request_id"])

    def test_retry_rejects_damaged_native_control_values_without_repair(self):
        values = form_values(schedule_form_card(self.scope, projects=[self.project], default_timezone="UTC"))
        malformed = (("cron_date", "2030-02-30"), ("cron_at", "wrong-time"),
            ("cron_end_date", "2030-13-01"), ("cron_end_time", "25:00"),
            ("cron_weekdays", ["7"]), ("cron_kind", "unknown"))
        for name, value in malformed:
            with self.subTest(name=name), self.assertRaises(CardActionError):
                schedule_retry_card(app_id="app", chat_id=self.scope.chat_id, value=None,
                    form={**values, name: value}, notice="retry", projects=[self.project], form_view=CODEX_FORM)

    def test_retry_keeps_dst_business_error_in_native_pickers(self):
        values = form_values(schedule_form_card(self.scope, projects=[self.project], default_timezone="America/New_York"))
        values[next(key for key in values if key.startswith("cron_name"))] = "夏令时计划"
        values.update(cron_instructions="保留指令", cron_date="2030-03-10", cron_at="02:30")
        with self.assertRaises(CardActionError):
            decode_schedule_action(scope=self.scope, value=None, form=values)
        _, retry = schedule_retry_card(app_id="app", chat_id=self.scope.chat_id, value=None, form=values, notice="夏令时跳时", projects=[self.project],
            form_view=CODEX_FORM)
        restored = form_values(retry)
        self.assertEqual(restored["cron_date"], "2030-03-10")
        self.assertEqual(restored["cron_at"], "02:30")
        self.assertEqual(len(elements(retry.card, "date_picker")), 2)
        self.assertEqual(len(elements(retry.card, "picker_time")), 2)
        restored["cron_date"] = "2030-03-11"
        action = decode_schedule_action(scope=self.scope, value=None, form=restored)
        self.assertEqual(action.payload["schedule"]["at"], "2030-03-11T02:30-04:00")
        self.assertEqual(action.request_id, option_value(values["cron_project"])["request_id"])

    def test_retry_preserves_known_effort_and_speed_fields_with_inherited_model(self):
        values = form_values(schedule_form_card(self.scope, projects=[self.project], default_timezone="UTC", plan=self.plan, catalog=self.catalog))
        self.assertTrue({"cron_session_effort", "cron_session_speed"} <= set(values))
        original = decode_schedule_action(scope=self.scope, value=None, form=values)
        _, retry = schedule_retry_card(app_id="app", chat_id=self.scope.chat_id, value=None, form=values,
            notice="retry", projects=[self.project], form_view=CODEX_FORM)
        restored = form_values(retry)
        self.assertEqual(restored["cron_session_effort"], values["cron_session_effort"])
        self.assertEqual(restored["cron_session_speed"], values["cron_session_speed"])
        self.assertEqual(decode_schedule_action(scope=self.scope, value=None, form=restored), original)

    def test_retry_rejects_missing_identity_cross_scope_and_unknown_fields(self):
        values = form_values(schedule_form_card(self.scope, projects=[self.project], default_timezone="UTC"))
        malformed = [{**values, "unknown": "value"}, {key: value for key, value in values.items() if key != "cron_instructions"}]
        for form in malformed:
            with self.subTest(form=form), self.assertRaises(CardActionError):
                schedule_retry_card(app_id="app", chat_id=self.scope.chat_id, value=None, form=form, notice="retry", projects=[self.project],
                    form_view=CODEX_FORM)
        with self.assertRaises(CardActionError):
            schedule_retry_card(app_id="app", chat_id="oc_other", value=None, form=values, notice="retry", projects=[self.project],
                form_view=CODEX_FORM)
        with self.assertRaises(CardActionError):
            schedule_retry_card(app_id="app", chat_id=self.scope.chat_id, value=None, form=values, notice="retry", projects=[self.project],
                scope=FeishuScope("app", self.scope.chat_id, ScopeKind.GROUP), form_view=CODEX_FORM)

    def test_retry_button_renews_nonce_and_preserves_exact_write_request(self):
        value = callback(schedule_manager_card(self.scope, {"plans": [self.plan]}, selected={"plan": self.plan},
            backend_name=CODEX_POLICY.display_name), "暂停")
        before = decode_schedule_action(scope=self.scope, value=value)
        _, retry = schedule_retry_card(app_id="app", chat_id=self.scope.chat_id, value=value, form=None, notice="重试", projects=[],
            form_view=CODEX_FORM)
        renewed = callback(retry, "重试刚才的操作")
        self.assertNotEqual(value["nonce"], renewed["nonce"])
        self.assertEqual(decode_schedule_action(scope=self.scope, value=renewed), before)

    def test_retry_navigation_uses_decoded_action_directly(self):
        manager = schedule_manager_card(self.scope, {"plans": [self.plan]}, backend_name=CODEX_POLICY.display_name)
        for form in (manager_form(manager, "cron_manage", plan_id=self.plan["id"]),
                manager_form(manager, "cron_filter", option="all_paused")):
            with self.subTest(form=form):
                original = decode_schedule_action(scope=self.scope, value=None, form=form)
                _, retry = schedule_retry_card(app_id="app", chat_id=self.scope.chat_id, value=None,
                    form=form, notice="retry", projects=[], scope=self.scope, form_view=CODEX_FORM)
                action = decode_schedule_action(scope=self.scope, value=callback(retry, "重试刚才的操作"))
                self.assertEqual(action, original)

    def test_session_settings_copy_current_and_edit_keeps_all_settings_on_frequency_change(self):
        copied = SessionSettings().merge({"turn_settings": {"model_id": "future-model", "effort_id": "low", "service_tier_id": "default"},
            "reaction_pulse_enabled": True, "progress_card_enabled": True, "completion_mention_enabled": False, "message_context_mode": "catch-up"})
        card = schedule_form_card(self.scope, projects=[self.project], default_timezone="UTC",
            session_settings=copied, catalog=self.catalog, allow_context_mode=True)
        form = form_values(card)
        form["cron_kind"] = "daily"
        form[next(key for key in form if key.startswith("cron_name"))] = "完整配置计划"
        form["cron_instructions"] = "检查明确资源"
        decoded = decode_schedule_action(scope=self.scope, value=None, form=form)
        self.assertEqual(decoded.payload["session_settings"], copied.to_dict())
        self.assertNotIn("catalog-only-description", str(decoded.payload))
        form["cron_kind"] = "weekly"
        repeated = decode_schedule_action(scope=self.scope, value=None, form=form)
        self.assertEqual(repeated.payload["session_settings"], copied.to_dict())
        self.plan["session_settings"] = copied.to_dict()
        edited = schedule_form_card(self.scope, projects=[self.project], default_timezone="UTC",
            plan=self.plan, session_settings=SessionSettings(), catalog=self.catalog, allow_context_mode=True)
        edited_payload = decode_schedule_action(scope=self.scope, value=None, form=form_values(edited)).payload
        self.assertEqual(edited_payload["session_settings"], copied.to_dict())
        self.assertEqual((edited_payload["plan_id"], edited_payload["expected_revision"]), (self.plan["id"], self.plan["revision"]))

    def test_explicit_settings_survive_catalog_failure_or_removal_until_inherit_selected(self):
        original = SessionSettings().merge({"turn_settings": {"model_id": "removed-model", "effort_id": "removed-effort", "service_tier_id": "removed-tier"},
            "reaction_pulse_enabled": True, "progress_card_enabled": False, "completion_mention_enabled": True, "message_context_mode": "current-only"})
        self.plan["session_settings"] = original.to_dict()
        for catalog in (None, self.catalog):
            with self.subTest(catalog_available=catalog is not None):
                card = schedule_form_card(self.scope, projects=[self.project], default_timezone="UTC",
                    plan=self.plan, catalog=catalog, catalog_error="目录不可用", allow_context_mode=True)
                values = form_values(card)
                self.assertEqual(decode_schedule_action(scope=self.scope, value=None, form=values).payload["session_settings"], original.to_dict())
                model = next(item for item in elements(card.card, "select_static") if item["name"] == "cron_session_model")
                values["cron_session_model"] = next(option["value"] for option in model["options"] if option["text"]["content"] == "继承 Codex")
                inherited = decode_schedule_action(scope=self.scope, value=None, form=values).payload["session_settings"]
                self.assertIsNone(inherited["turn_settings"])
                self.assertTrue(inherited["reaction_pulse_enabled"])
                self.assertFalse(inherited["progress_card_enabled"])
                self.assertIn("removed-model", str(card.card))

    def test_private_form_hides_context_choice_and_explicit_inherit_is_not_catalog_default(self):
        inherited = SessionSettings().merge({"turn_settings": None, "reaction_pulse_enabled": False,
            "progress_card_enabled": True, "completion_mention_enabled": True, "message_context_mode": "current-only"})
        self.plan["session_settings"] = inherited.to_dict()
        private = FeishuScope("app", "oc_private", ScopeKind.TOPIC, "omt_private")
        card = schedule_form_card(private, projects=[self.project], default_timezone="UTC",
            plan=self.plan, catalog=self.catalog, allow_context_mode=False)
        values = form_values(card)
        self.assertNotIn("cron_session_context_mode", values)
        self.assertEqual(decode_schedule_action(scope=private, value=None, form=values).payload["session_settings"], inherited.to_dict())
        self.assertIn("cron_session_effort", values)

    def test_session_settings_fields_are_required_and_share_ordinary_validation(self):
        card = schedule_form_card(self.scope, projects=[self.project], default_timezone="UTC",
            plan=self.plan, catalog=self.catalog, allow_context_mode=True)
        form = form_values(card)
        obsolete = {key: value for key, value in form.items() if not key.startswith("cron_session_")}
        malformed = [obsolete, {**form, "cron_session_task_reactions": True}, {**form, "cron_session_effort": "x" * 129},
            {**form, "cron_session_context_mode": "catch-up"}]
        partial = dict(form)
        partial.pop("cron_session_speed")
        malformed.append(partial)
        malformed.append({key: value for key, value in form.items() if key != "cron_session_completion_mention"})
        malformed.append({**form, "cron_session_completion_mention": False})
        for values in malformed:
            with self.subTest(fields=values), self.assertRaises(CardActionError):
                decode_schedule_action(scope=self.scope, value=None, form=values)

    def test_cross_scope_and_mixed_forms_rejected(self):
        card = schedule_form_card(self.scope, projects=[self.project], default_timezone="UTC", plan=self.plan)
        form = form_values(card)
        other = FeishuScope("app", "oc_group", ScopeKind.TOPIC, "omt_other")
        with self.assertRaises(CardActionError):
            decode_schedule_action(scope=other, value=None, form=form)
        mixed = {**form, "project_mode": "create"}
        with self.assertRaises(CardActionError):
            decode_schedule_action(scope=self.scope, value=None, form=mixed)
        detail = schedule_manager_card(self.scope, {"plans": [self.plan]}, selected={"plan": self.plan},
            backend_name=CODEX_POLICY.display_name)
        value = callback(detail, "暂停")
        with self.assertRaises(CardActionError):
            decode_schedule_action(scope=other, value=value)
        malformed = copy.deepcopy(value)
        malformed["v"] = True
        with self.assertRaises(CardActionError):
            decode_schedule_action(scope=self.scope, value=malformed)

    def test_manager_default_and_filter_choices_reset_selection_and_cursor(self):
        card = schedule_manager_card(self.scope, {"plans": [self.plan]}, backend_name=CODEX_POLICY.display_name)
        default = decode_schedule_action(scope=self.scope, value=None, form=manager_form(card, "cron_filter"))
        self.assertEqual(default.navigation, {"filter": "current_enabled"})
        self.assertEqual(schedule_query(default.navigation), {"enabled": True, "ended": False})
        self.assertEqual(manager_form(card, "cron_manage").popitem()[1], "")
        for selected, query in (("current", {}), ("current_enabled", {"enabled": True, "ended": False}),
                ("current_paused", {"enabled": False}), ("all", {"all": True}),
                ("all_enabled", {"all": True, "enabled": True, "ended": False}), ("all_paused", {"all": True, "enabled": False})):
            with self.subTest(filter=selected):
                drawn = schedule_manager_card(self.scope, {"plans": [self.plan]},
                    navigation={"filter": "all", "cursor": "old-page", "plan_id": self.plan["id"]}, selected={"plan": self.plan},
                    backend_name=CODEX_POLICY.display_name)
                action = decode_schedule_action(scope=self.scope, value=None, form=manager_form(drawn, "cron_filter", option=selected))
                self.assertEqual(action.action, "list")
                self.assertEqual(action.payload, {})
                self.assertEqual(action.navigation, {"filter": selected})
                self.assertEqual(schedule_query(action.navigation), query)

    def test_selection_and_pagination_keep_navigation_out_of_mutation_payload(self):
        state = {"filter": "all_enabled", "cursor": "this-page"}
        card = schedule_manager_card(self.scope, {"plans": [self.plan], "next_cursor": "page-two"}, navigation=state,
            backend_name=CODEX_POLICY.display_name)
        selected = decode_schedule_action(scope=self.scope, value=None, form=manager_form(card, "cron_manage", plan_id=self.plan["id"]))
        self.assertEqual(selected.navigation, {**state, "plan_id": self.plan["id"]})
        self.assertEqual(selected.payload, {})
        following = decode_schedule_action(scope=self.scope, value=callback(card, "下一页任务"))
        self.assertEqual(following.navigation, {"filter": "all_enabled", "cursor": "page-two"})
        first = decode_schedule_action(scope=self.scope, value=callback(card, "回到首页"))
        self.assertEqual(first.navigation, {"filter": "all_enabled"})
        detail = schedule_manager_card(self.scope, {"plans": [self.plan]}, navigation=selected.navigation, selected={"plan": self.plan},
            backend_name=CODEX_POLICY.display_name)
        pause = decode_schedule_action(scope=self.scope, value=callback(detail, "暂停"))
        self.assertEqual(pause.payload, {"plan_id": self.plan["id"], "expected_revision": 2, "enabled": False})
        self.assertEqual(pause.navigation, selected.navigation)

    def test_manager_shows_only_selected_details_and_repeated_selection_has_new_identity(self):
        other = {**self.plan, "id": "plan-two", "name": "其他计划", "instructions": "另一项完整指令"}
        plans = {"plans": [self.plan, other]}
        initial = schedule_manager_card(self.scope, plans, backend_name=CODEX_POLICY.display_name)
        self.assertNotIn("刷新任务", [item["text"]["content"] for item in elements(initial.card, "button")])
        self.assertNotIn(self.plan["instructions"], str(initial.card))
        self.assertNotIn(other["instructions"], str(initial.card))
        callbacks = []
        state = None
        for chosen in (self.plan, other, self.plan):
            card = schedule_manager_card(self.scope, plans, navigation=state, backend_name=CODEX_POLICY.display_name)
            values = manager_form(card, "cron_manage", plan_id=chosen["id"])
            callbacks.append(values)
            state = decode_schedule_action(scope=self.scope, value=None, form=values).navigation
            detail = schedule_manager_card(self.scope, plans, navigation=state, selected={"plan": chosen},
                backend_name=CODEX_POLICY.display_name)
            self.assertIn(chosen["instructions"], str(detail.card))
            self.assertNotIn((other if chosen is self.plan else self.plan)["instructions"], str(detail.card))
            self.assertEqual(len(elements(detail.card, "select_static")), 2)
            refresh = decode_schedule_action(scope=self.scope, value=callback(detail, "刷新任务"))
            self.assertEqual(refresh.action, "view")
            self.assertEqual(refresh.payload, {"plan_id": chosen["id"]})
            body = detail.card["body"]["elements"]
            self.assertEqual(body[-2]["tag"], "hr")
            self.assertEqual(body[-1]["text"]["content"], "新建独立话题任务")
            self.assertEqual(body[-1]["type"], "primary_filled")
        self.assertNotEqual(callbacks[0], callbacks[2])
        self.assertEqual([option_value(next(iter(value.values())))["plan_id"] for value in callbacks],
            [self.plan["id"], other["id"], self.plan["id"]])

    def test_navigation_rejects_unknown_malformed_mixed_and_cross_scope_values(self):
        for value in (True, "all", [], {"filter": True}, {"filter": "private"}, {"all": True},
                {"cursor": ""}, {"cursor": "a" * 513}, {"plan_id": ""}, {"plan_id": "a" * 65}, {"plan_id": 1}):
            with self.subTest(value=value), self.assertRaises(CardActionError):
                schedule_navigation(value)
        card = schedule_manager_card(self.scope, {"plans": [self.plan]}, backend_name=CODEX_POLICY.display_name)
        chosen = manager_form(card, "cron_manage", plan_id=self.plan["id"])
        other_scope = FeishuScope("app", "oc_other", ScopeKind.GROUP)
        with self.assertRaises(CardActionError):
            decode_schedule_action(scope=other_scope, value=None, form=chosen)
        for values in ({**chosen, "other": "mixed"}, {next(iter(chosen)): "bad-value"},
                {**chosen, **manager_form(card, "cron_filter")}):
            with self.subTest(values=values), self.assertRaises(CardActionError):
                decode_schedule_action(scope=self.scope, value=None, form=values)
        value = callback(card, "新建独立话题任务")
        for malformed in ({key: item for key, item in value.items() if key != "navigation"},
                {**value, "v": 1}, {**value, "v": 2}, {**value, "navigation": {"filter": "bad"}},
                {**value, "action": "list", "payload": {"all": True}},
                {**value, "payload": {"kind": "daily"}}, {**value, "payload": {"draft": {}}},
                {**value, "action": "save", "payload": {"draft": {}, "write_request_id": "old-save"}},
                {**value, "action": "edit", "payload": {"plan_id": self.plan["id"], "expected_revision": 2, "kind": "daily"}}):
            with self.subTest(value=malformed), self.assertRaises(CardActionError):
                decode_schedule_action(scope=self.scope, value=malformed)

    def test_form_navigation_survives_frequency_selection_without_entering_write_payload(self):
        navigation = {"filter": "all_paused", "cursor": "page-two", "plan_id": self.plan["id"]}
        form = schedule_form_card(self.scope, projects=[self.project], default_timezone="UTC",
            plan=self.plan, navigation=navigation)
        decoded = decode_schedule_action(scope=self.scope, value=None, form=form_values(form))
        self.assertEqual(decoded.navigation, navigation)
        self.assertEqual(decoded.payload["project"], self.project.alias)
        self.assertNotIn("navigation", decoded.payload)
        self.assertEqual(callback(form, "取消")["navigation"], navigation)
        self.assertEqual(callback(form, "取消")["payload"], {"plan_id": self.plan["id"]})
        values = form_values(form)
        values["cron_kind"] = "weekly"
        repeated = decode_schedule_action(scope=self.scope, value=None, form=values)
        self.assertEqual(repeated.navigation, navigation)
        self.assertEqual(repeated.payload, {**decoded.payload,
            "schedule": {**decoded.payload["schedule"], "kind": "weekly", "weekdays": [0, 1, 2, 3, 4]}})

    def test_self_assessment_in_summary_and_recent_runs(self):
        plan = {**self.plan, "latest_run": {"due_local": "09:00", "agent_self_assessment": "failed"}}
        card = schedule_manager_card(self.scope, {"plans": [plan]}, selected={"plan": plan},
            runs={"runs": [{"status": "failed", "agent_self_assessment": "succeeded"},
                           {"status": "completed", "agent_self_assessment": "unreported"},
                           {"status": "starting", "agent_self_assessment": None}]}, backend_name=CODEX_POLICY.display_name)
        for label in ("目标达成", "目标未达成", "未自评"):
            self.assertEqual(str(card.card).count("Agent 自评：" + label), 1)

    def test_delete_uses_exact_native_confirmation_and_runs_stay_in_manager(self):
        detail = schedule_manager_card(self.scope, {"plans": [self.plan]}, selected={"plan": self.plan, "inflight": True},
            backend_name=CODEX_POLICY.display_name)
        delete = decode_schedule_action(scope=self.scope, value=callback(detail, "删除计划"))
        self.assertEqual(delete.action, "delete")
        self.assertEqual(delete.payload, {"plan_id": "plan-one", "expected_revision": 2})
        button = next(item for item in elements(detail.card, "button") if item.get("text", {}).get("content") == "删除计划")
        self.assertIn("保留已有 Agent 会话", str(button["confirm"]))
        runs = schedule_manager_card(self.scope, {"plans": [self.plan]}, selected={"plan": self.plan},
            runs={"runs": [{"status": "starting"}, {"status": "completed", "feishu_url": "https://applink.feishu.cn/client/chat/open?chatId=oc_group", "delivery_state": "sent"}], "next_cursor": "more"},
            backend_name=CODEX_POLICY.display_name)
        panel = next(item for item in elements(runs.card, "collapsible_panel") if item["header"]["title"]["content"] == "最近执行")
        self.assertTrue(panel["expanded"])
        self.assertIn("正在启动", str(panel))
        self.assertNotIn("open_url", str(panel))
        following = decode_schedule_action(scope=self.scope, value=callback(runs, "更早执行"))
        self.assertEqual(following.payload, {"plan_id": "plan-one", "cursor": "more"})
        self.assertEqual(following.navigation, {"filter": "current_enabled", "plan_id": "plan-one"})
        self.assertEqual(len(elements(runs.card, "select_static")), 2)
        self.assertNotIn("返回计划", str(runs.card))

    def test_large_existing_plan_keeps_controls_and_explicitly_routes_editing(self):
        self.plan["instructions"] = "汉" * 32000
        card = schedule_form_card(self.scope, projects=[self.project], default_timezone="UTC", plan=self.plan)
        self.assertNotIn("cron_plan", [item["name"] for item in elements(card.card, "form")])
        self.assertIn("内容节选", str(card.card))
        self.assertIn("通过 Admin 或自然语言修改", str(card.card))
        self.assertEqual(callback(card, "暂停")["action"], "enabled")
        self.assertEqual(callback(card, "删除计划")["action"], "delete")
        self.assertEqual(self.plan["instructions"], "汉" * 32000)


class ScheduleCardCapacityTest(unittest.IsolatedAsyncioTestCase):
    def test_group_snapshot_pages_keep_full_options_and_one_callback_snapshot(self):
        scope = FeishuScope("app", "oc_group", ScopeKind.TOPIC, "omt_topic")
        groups = tuple(AvailableChat(f"oc_result_{index}", f"研发群 {index}", "group", False) for index in range(25))
        snapshot = ChatSearchSnapshot("研发", groups, {chat.chat_id: f"img_{index}" for index, chat in enumerate(groups)})
        projects = [Project("work", Path("/tmp"), True, 1)]
        initial = schedule_form_card(scope, projects=projects, default_timezone="UTC")
        draft = read_schedule_form(scope, form_values(initial), form_view=CODEX_FORM)
        retained = replace(draft, target=replace(draft.target, mode="group", choice=groups[0].chat_id))
        for state in (draft, retained):
            for page in range(3):
                with self.subTest(selected=state.target.choice, page=page):
                    rendered = schedule_draft_card(state, projects=projects, chat_snapshot=snapshot, chat_page=page)
                    self.assertLessEqual(_element_count(rendered.card), 200)
                    choices = next(item for item in elements(rendered.card, "select_static") if item["name"] == "cron_group_id")
                    expected = {chat.chat_id for chat in groups[page * 10:(page + 1) * 10]} | ({state.target.choice} if state.target.choice else set())
                    self.assertEqual({item["value"] for item in choices["options"]}, expected)
                    actions = [behavior["value"] for button in elements(rendered.card, "button")
                        for behavior in button.get("behaviors", ())]
                    self.assertEqual(sum("snapshot" in action["payload"] for action in actions), 1)
                    self.assertEqual(len(elements(rendered.card, "form")), 1)
                    selected_page = next(item for item in elements(rendered.card, "select_static") if item["name"] == "cron_chat_page")
                    self.assertEqual(selected_page["initial_option"], str(page))

    def test_fixed_group_page_rejects_capacity_without_removing_model_choices(self):
        scope = FeishuScope("app", "oc_group", ScopeKind.TOPIC, "omt_topic")
        projects = [Project(f"project-{index}", Path("/tmp"), True, index) for index in range(16)]
        catalog = ModelCatalog(tuple(ModelOption(f"model-{index}", f"model-{index}", f"Model {index}", "", index == 0,
            "high", "priority", (EffortOption("low", "", "low"), EffortOption("high", "", "high")),
            (ServiceTierOption("priority", "Fast", ""),)) for index in range(16)))
        initial = schedule_form_card(scope, projects=projects, default_timezone="UTC", catalog=catalog, allow_context_mode=True)
        draft = read_schedule_form(scope, form_values(initial), form_view=CODEX_FORM)
        snapshot = ChatSearchSnapshot("研发", tuple(AvailableChat(f"oc_{index}", f"研发群 {index}", "group", False)
            for index in range(21)), {})
        with self.assertRaisesRegex(CardActionError, "细化关键词或填写聊天 ID"):
            schedule_draft_card(draft, projects=projects, catalog=catalog, chat_snapshot=snapshot)
        self.assertEqual(len(next(item["options"] for item in elements(initial.card, "select_static")
            if item["name"] == "cron_session_model")), 17)

    def test_capacity_validates_later_pages_before_exposing_first_page(self):
        scope = FeishuScope("app", "oc_group", ScopeKind.TOPIC, "omt_topic")
        projects = [Project("work", Path("/tmp"), True, 1)]
        snapshot = ChatSearchSnapshot("", tuple(AvailableChat(f"oc_{index}", "短" if index < 10 else "长" * 100,
            "group", False) for index in range(20)), {})
        draft = read_schedule_form(scope, form_values(schedule_form_card(scope, projects=projects, default_timezone="UTC")),
            form_view=CODEX_FORM)
        pages = [schedule_draft_card(draft, projects=projects, chat_snapshot=snapshot, chat_page=page) for page in range(2)]
        sizes = [len(json.dumps(page.card, ensure_ascii=False).encode("utf-8")) for page in pages]
        self.assertLess(sizes[0], sizes[1])
        with patch("netizen_cli.cards.scheduled.SCHEDULE_CARD_JSON_LIMIT_BYTES", (sizes[0] + sizes[1]) // 2):
            with self.assertRaisesRegex(CardActionError, "细化关键词"):
                schedule_draft_card(draft, projects=projects, chat_snapshot=snapshot, chat_page=0)

    def test_capacity_reserves_future_selected_caption_even_on_single_page(self):
        scope = FeishuScope("app", "oc_group", ScopeKind.TOPIC, "omt_topic")
        projects = [Project("work", Path("/tmp"), True, 1)]
        snapshot = ChatSearchSnapshot("", (AvailableChat("oc_long", "长群名" * 100, "group", False),), {})
        draft = read_schedule_form(scope, form_values(schedule_form_card(scope, projects=projects, default_timezone="UTC")),
            form_view=CODEX_FORM)
        selected = replace(draft, target=replace(draft.target, choice="oc_long"))
        before = schedule_draft_card(draft, projects=projects, chat_snapshot=snapshot)
        after = schedule_draft_card(selected, projects=projects, chat_snapshot=snapshot)
        sizes = [len(json.dumps(card.card, ensure_ascii=False).encode("utf-8")) for card in (before, after)]
        self.assertLess(sizes[0], sizes[1])
        with patch("netizen_cli.cards.scheduled.SCHEDULE_CARD_JSON_LIMIT_BYTES", (sizes[0] + sizes[1]) // 2):
            with self.assertRaisesRegex(CardActionError, "细化关键词"):
                schedule_draft_card(draft, projects=projects, chat_snapshot=snapshot)

    def test_full_form_with_deadline_stays_within_component_budget(self):
        scope = FeishuScope("app", "oc_group", ScopeKind.TOPIC, "omt_topic")
        projects = [Project(f"project-{index}", Path("/tmp"), True, index) for index in range(16)]
        catalog = ModelCatalog(tuple(ModelOption(f"model-{index}", f"model-{index}", f"Model {index}", "", index == 0,
            "high", "priority", (EffortOption("low", "", "low"), EffortOption("high", "", "high")),
            (ServiceTierOption("priority", "Fast", ""),)) for index in range(16)))
        card = schedule_form_card(scope, projects=projects, default_timezone="Asia/Shanghai", catalog=catalog, allow_context_mode=True)
        def tagged_count(value):
            if isinstance(value, dict):
                return int("tag" in value) + sum(tagged_count(child) for child in value.values())
            return sum(tagged_count(child) for child in value) if isinstance(value, list) else 0
        # Count even option/label plain_text nodes, a conservative upper bound
        # on the platform's 200-component ceiling.
        self.assertLessEqual(tagged_count(card.card), 200)
        self.assertEqual(len(elements(card.card, "form")), 1)
        form = form_values(card)
        self.assertTrue({"cron_end_date", "cron_end_time"} <= set(form))
        self.assertEqual((form["cron_end_date"], form["cron_end_time"]), ("", ""))
        for panel in elements(card.card, "collapsible_panel"):
            self.assertNotIn("cron_end_date", str(panel))

    def test_fifty_plan_options_remain_compact_with_one_full_detail_and_runs(self):
        scope = FeishuScope("app", "oc_group", ScopeKind.TOPIC, "omt_topic")
        plans = [{"id": f"00000000-0000-0000-0000-{index:012d}", "revision": 1,
            "name": "名称" * 100, "instructions": "\x01" * 1999, "project_alias": "p" * 64,
            "chat_id": "oc_" + "a" * 32, "enabled": True,
            "schedule": {"kind": "daily", "timezone": "Asia/Shanghai", "at": "09:00"},
            "session_settings": SessionSettings().to_dict()} for index in range(50)]
        # This is the longest normal cursor emitted by the service: exact UUID
        # plus its filter fingerprint, rather than an arbitrary oversized token.
        cursor = base64.urlsafe_b64encode(json.dumps([plans[0]["id"], "f" * 24]).encode()).decode().rstrip("=")
        navigation = {"filter": "all", "cursor": cursor}
        result = {"plans": plans, "next_cursor": cursor}
        initial = schedule_manager_card(scope, result, navigation=navigation, backend_name=CODEX_POLICY.display_name)
        detailed = schedule_manager_card(scope, result, navigation=navigation, selected={"plan": plans[-1]},
            runs={"runs": [{"status": "completed", "delivery_state": "sent", "due_at": 1900000000,
                "feishu_url": "https://applink.feishu.cn/client/chat/open?chatId=" + "a" * 64} for _ in range(5)]},
            backend_name=CODEX_POLICY.display_name)
        for card in (initial, detailed):
            with self.subTest(selected=card is detailed):
                forms = elements(card.card, "form")
                selector = next(item for item in forms if item["name"] == "cron_manage")
                self.assertEqual(len(elements(selector, "select_static")[0]["options"]), 50)
                self.assertLess(len(card.card["body"]["elements"]), 15)
                self.assertLessEqual(len(json.dumps(card.card, ensure_ascii=False).encode()), SCHEDULE_CARD_JSON_LIMIT_BYTES)
        self.assertNotIn(plans[-1]["instructions"], str(initial.card))
        self.assertEqual(len([item for item in elements(detailed.card, "collapsible_panel")
            if item["header"]["title"]["content"] == "执行指令"]), 1)

    async def test_sdk_serialization_at_ascii_utf8_and_json_escape_boundaries(self):
        captured = []
        async def capture(**request):
            captured.append(request)
            return {"code": 0, "data": {"message_id": "om_wire_fixture"}}
        sender = OutboundSender(SimpleNamespace(create_message=capture, reply_message=capture))
        scope = FeishuScope("app", "oc_group", ScopeKind.TOPIC, "omt_topic")
        project = Project("work", Path("/tmp"), True, 1)
        settings = SessionSettings().merge({"turn_settings": {"model_id": "m" * 128, "effort_id": "e" * 128, "service_tier_id": "s" * 128},
            "reaction_pulse_enabled": True, "progress_card_enabled": True, "completion_mention_enabled": True, "message_context_mode": "catch-up"}).to_dict()
        for instructions in ("a" * 1000, "汉" * 1000, "😀" * 1000, "\x01" * 1000):
            with self.subTest(utf8_bytes=len(instructions.encode("utf-8"))):
                plan = {"id": "plan-one", "revision": 1, "name": "名称" * 100,
                    "instructions": instructions, "project_alias": "work", "chat_id": "oc_group", "enabled": True,
                    "schedule": {"kind": "weekly", "timezone": "Asia/Shanghai", "at": "09:00", "weekdays": list(range(7)),
                        "end_at": "2030-09-10T09:00+08:00"}, "session_settings": settings}
                form_card = schedule_form_card(scope, projects=[project], default_timezone="UTC", plan=plan, allow_context_mode=True)
                action = decode_schedule_action(scope=scope, value=None, form=form_values(form_card))
                self.assertTrue(all(len(name) <= 100 for name in form_values(form_card)))
                for card in (form_card, schedule_manager_card(scope, {"plans": [plan]}, selected={"plan": plan},
                    backend_name=CODEX_POLICY.display_name)):
                    result = await sender.send(card, receive_id="oc_group", receive_id_type="chat_id", uuid_="wire-fixture")
                    self.assertTrue(result.success)
                    encoded = captured[-1]["content"]
                    self.assertEqual(encoded, json.dumps(card.card, ensure_ascii=False))
                    self.assertLessEqual(len(encoded.encode("utf-8")), SCHEDULE_CARD_JSON_LIMIT_BYTES)
                # Save retains every byte; no truncation is used to meet capacity.
                self.assertEqual(action.payload["instructions"], instructions)
                self.assertEqual(action.payload["session_settings"], settings)
                self.assertEqual(action.payload["schedule"], plan["schedule"])

    def test_over_capacity_input_is_rejected_before_a_save_action_exists(self):
        scope = FeishuScope("app", "oc_group", ScopeKind.GROUP)
        card = schedule_form_card(scope, projects=[Project("work", Path("/tmp"), True, 1)], default_timezone="UTC")
        form = form_values(card)
        form["cron_kind"] = "daily"
        form[next(key for key in form if key.startswith("cron_name"))] = "名称"
        for instructions in ("汉" * 4000, "😀" * 3000, "\x01" * 2000):
            form["cron_instructions"] = instructions
            with self.subTest(text_bytes=len(instructions.encode("utf-8"))), self.assertRaises(CardActionError):
                decode_schedule_action(scope=scope, value=None, form=form)


if __name__ == "__main__":
    unittest.main()
