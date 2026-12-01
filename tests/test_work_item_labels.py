from __future__ import annotations

from collections import Counter
from random import Random
import sqlite3
import unittest
from unittest.mock import patch

from netizen_cli.bindings import BindingStore
from netizen_cli.domain import FeishuScope, ScopeKind
from netizen_cli.work_items.errors import WorkItemError
from netizen_cli.work_items.models import DependencyFilter, Status
from netizen_cli.work_items.schema import CreateItem, UpdateItem, normalize_label, parse


class WorkItemLabelsTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        owner = BindingStore()
        self.addCleanup(owner.close)
        owner.bootstrap_project(alias="p", cwd="/p")
        self.items = owner.work_items
        self.db = owner._connection
        self.callers = {}
        for app in ("a", "b"):
            caller = owner.create_channel_binding(scope=FeishuScope(app, "chat", ScopeKind.GROUP),
                                                  project_alias="p", creator_id="user")
            owner.assign_native_thread_id(caller.id, app)
            self.callers[app] = caller.id
        self.clock = self.enterContext(patch("netizen_cli.work_items.store._now", return_value="start"))

    def create(self, app, request, labels, **extra):
        args = CreateItem.model_validate(dict(title=request, requestId=request, labels=labels, **extra))
        return self.items.create(app, self.callers[app], app, args)

    def update(self, app, item, **changes):
        args = UpdateItem.model_validate(dict(itemId=item["itemId"], expectedRevision=item["revision"], **changes))
        return self.items.update(app, self.callers[app], args)["item"]

    def test_normalization_cases_and_single_line_rejections(self):
        for value, key, spelling in [
            ("　ＡＢ　 :　 ｘ　　Ｙ  ", "ab:x y", "AB:x Y"),
            (" Ｐ：　Ａ ", "p:a", "P:A"), (" 标签 : 高 ", "标签:高", "标签:高"),
            ("a\u00a0  b", "a b", "a b"), ("Straße", "strasse", "Straße"),
            ("ǰ", "ǰ", "ǰ"), ("ß"*40, "ss"*40, "ß"*40), (" Ｘ"*20, (" x"*20).strip(), (" X"*20).strip()),
        ]:
            self.assertEqual(normalize_label(value), (key, spelling))
        for codepoint in [*range(32), *range(127, 160), *range(0xd800, 0xe000), 0x2028, 0x2029]:
            with self.subTest(codepoint=codepoint), self.assertRaises(ValueError):
                normalize_label("x"+chr(codepoint)+"y")
        for value in ("　", "Ｆ"*41, "ﬃ"*14):
            with self.assertRaises(ValueError):
                normalize_label(value)

    async def test_app_spelling_lifetime_replay_and_atomic_content_updates(self):
        self.create("b", "foreign", ["STRASSE", "Ｐ：B"])
        first = self.create("a", "first", ["Straße", " 優先 ： 高", "STRASSE"])["item"]
        self.assertEqual(first["labels"], ["Straße", "優先:高"])
        second = self.create("a", "second", ["strasse"])["item"]
        self.assertEqual(second["labels"], ["Straße"])
        self.clock.return_value = "changed"
        updated = self.update("a", first, removeLabels=["straße"], addLabels=["alpha"], title="changed")
        self.assertEqual((updated["revision"], updated["updatedAt"], updated["labels"]), (2, "changed", ["alpha", "優先:高"]))
        replay = self.create("a", "first", ["優先:高", "strasse"])
        self.assertEqual((replay["replayed"], replay["item"]), (True, updated))
        with self.assertRaises(WorkItemError) as conflict:
            self.create("a", "first", ["strasse"])
        self.assertEqual(conflict.exception.code, "request_conflict")
        with self.assertRaises(WorkItemError) as conflict:
            self.update("a", first, addLabels=["stale"])
        self.assertEqual(conflict.exception.details["item"], updated)
        self.clock.return_value = "later"
        self.assertEqual(self.update("a", updated, addLabels=["ＡLPHA"], removeLabels=["missing"]), updated)
        self.update("a", second, removeLabels=["strasse"])
        renewed = self.create("a", "renew", ["strasse"])["item"]
        self.assertEqual(renewed["labels"], ["strasse"])
        labels = [str(n) for n in range(10)]
        full = self.create("a", "full", labels)["item"]
        snapshot = (await self.items.view_item("a", full["itemId"]))["item"]
        with self.assertRaises(WorkItemError) as absent_removal:
            self.update("a", full, addLabels=["extra"], removeLabels=["absent"], title="over limit")
        self.assertEqual(absent_removal.exception.code, "invalid_arguments")
        self.assertEqual((await self.items.view_item("a", full["itemId"]))["item"], snapshot)
        with self.assertRaises(WorkItemError):
            self.update("a", full, addLabels=["extra"], title="must roll back")
        self.assertEqual((await self.items.view_item("a", full["itemId"]))["item"]["title"], "full")
        rotated = self.update("a", full, addLabels=["extra"], removeLabels=["2"])
        self.assertEqual(rotated["revision"], 2)
        self.assertEqual(rotated["labels"], sorted((set(labels)-{"2"}) | {"extra"}))
        self.db.execute("""CREATE TEMP TRIGGER fail_update AFTER UPDATE ON work_items
                           BEGIN SELECT RAISE(ABORT, 'injected failure'); END""")
        with self.assertRaisesRegex(sqlite3.IntegrityError, "injected failure"):
            self.update("a", rotated, addLabels=["new"], removeLabels=["extra"], title="rejected")
        self.assertEqual((await self.items.view_item("a", rotated["itemId"]))["item"]["labels"], rotated["labels"])
        self.assertEqual(self.db.execute("SELECT title,revision FROM work_items WHERE create_request_id='full'").fetchone()[:],
                         ("full", rotated["revision"]))
        with self.assertRaises(WorkItemError):
            self.create("a", "failed", ["orphan"], relations=[dict(type="depends_on", targetItemId="T-999")])
        self.assertEqual((await self.items.list_labels("a", keyword="orphan"))["labels"], [])

    async def test_labels_and_other_filters_bind_totals_and_cursors(self):
        parent = self.create("a", "parent", ["parent label"])["item"]["itemId"]
        both = [dict(type=k, targetItemId=parent) for k in ("part_of", "depends_on")]
        expected = []
        for i in range(7):
            item = self.create("a", f"match-{i}", ["Tag", "b"], relations=both)["item"]
            expected.append(item["itemId"])
        self.create("a", "match-half", ["tag"], relations=both)
        self.create("a", "other", ["tag", "b"], relations=both)
        self.create("a", "match-done", ["tag", "b"], status="done", relations=both)
        self.create("a", "match-free", ["tag", "b"])
        query = dict(statuses=[Status.TODO], part_of=parent, dependencies=DependencyFilter.UNMET,
                     keyword="match", binding_id=self.callers["a"], limit=2)
        cursor, seen = None, []
        for i in range(4):
            labels = ["TAG", "b"] if i == 0 else ["Ｂ", "tag", "Tag"]
            page = await self.items.list_items("a", labels=labels, cursor=cursor, **query)
            self.assertEqual(page["total"], 7)
            for row in page["items"]:
                self.assertEqual(row["parents"], [{"itemId": parent, "title": "parent"}])
            seen.extend(row["itemId"] for row in page["items"])
            cursor = page["nextCursor"]
            if i == 0:
                for different in ([], ["tag"], ["unused"]):
                    with self.assertRaises(WorkItemError) as rejected:
                        await self.items.list_items("a", labels=different, cursor=cursor, **query)
                    self.assertEqual(rejected.exception.code, "invalid_cursor")
        self.assertIsNone(cursor)
        self.assertEqual(seen, expected[::-1])
        detail = await self.items.view_item("a", expected[0])
        self.assertEqual(detail["item"]["labels"], ["b", "Tag"])
        self.assertEqual(len(detail["relations"]), 2)
        for relation in detail["relations"]:
            self.assertNotIn("labels", relation)
        self.assertEqual((await self.items.list_items("a", labels=["unused"]))["total"], 0)
        self.assertEqual(await self.items.list_items("a", labels=[]), await self.items.list_items("a"))
        for invalid in (None, "tag", b"", [{}], [1], ["x"]*11):
            with self.assertRaises(WorkItemError):
                await self.items.list_items("a", labels=invalid)

    async def test_random_label_operations_match_app_model(self):
        rng = Random(52191)
        # Only the test model decides which spelling should survive each operation.
        model = {"a": {}, "b": {}}
        creates = {"a": {}, "b": {}}
        variants = {s: (s, s.upper()) for s in ("alpha", "beta", "gamma", "delta", "epsilon")}
        for step in range(100):
            app = rng.choice(list(model))
            rows = model[app]
            spelling = {k: v for labels, _, _ in rows.values() for k, v in labels.items()}
            selected = rng.sample(list(variants), rng.randrange(1, 4))
            proposed = {k: rng.choice(variants[k]) for k in selected}
            now = self.clock.return_value = str(step)
            if not rows or rng.random() < .35:
                status = rng.choice(list(Status))
                result = self.create(app, str(step), list(proposed.values()), status=status.value)["item"]
                state = {k: spelling.get(k, v) for k, v in proposed.items()}
                revision = 1
                creates[app][result["itemId"]] = (str(step), status, list(proposed))
            else:
                item_id = rng.choice(list(rows))
                before, revision, previous = rows[item_id]
                add = rng.randrange(len(selected)+1)
                add_labels = [proposed[k] for k in selected[:add]]
                remove_labels = selected[add:]
                state = {k: v for k, v in before.items() if k not in remove_labels}
                state.update({k: spelling.get(k, proposed[k]) for k in selected[:add]})
                result = self.update(app, dict(itemId=item_id, revision=revision), addLabels=add_labels, removeLabels=remove_labels)
                if state != before:
                    revision += 1
                else:
                    now = previous
            self.assertEqual((result["labels"], result["revision"], result["updatedAt"]),
                             ([state[k] for k in sorted(state)], revision, now))
            rows[result["itemId"]] = state, revision, now
            sampled = rng.choice(list(rows))
            original_request, status, original_labels = creates[app][sampled]
            replay = self.create(app, original_request, [k.upper() for k in reversed(original_labels)], status=status.value)
            snapshot = replay["item"]
            keys, rev, updated_at = rows[sampled]
            self.assertEqual((replay["replayed"], snapshot["labels"], snapshot["revision"], snapshot["updatedAt"]),
                             (True, [keys[k] for k in sorted(keys)], rev, updated_at))
            with self.assertRaises(WorkItemError) as conflict:
                self.update(app, {**snapshot, "revision": rev+1}, addLabels=["x"])
            self.assertEqual(conflict.exception.details["item"], snapshot)
            if keys:
                with self.assertRaises(WorkItemError) as too_many:
                    self.update(app, snapshot, addLabels=[str(i) for i in range(10)])
                self.assertEqual(too_many.exception.code, "invalid_arguments")
            for owner, inventory in model.items():
                counts = Counter(v for record, _, _ in inventory.values() for v in record.values())
                catalog = await self.items.list_labels(owner)
                self.assertEqual(catalog["labels"], [dict(label=v, itemCount=counts[v]) for v in sorted(counts, key=str.casefold)])
                keyword = rng.choice(list(variants))[1:3]
                self.assertEqual((await self.items.list_labels(owner, keyword=keyword))["labels"],
                                 [r for r in catalog["labels"] if keyword in r["label"].casefold()])
                matches = {n for n, (labels, _, _) in inventory.items()
                           if set(selected) <= labels.keys() and creates[owner][n][1] == status}
                seen, cursor = [], None
                for _ in range(len(matches) + 1):
                    page = await self.items.list_items(owner, labels=list(proposed.values()), statuses=[status],
                                                       binding_id=self.callers[owner], limit=2, cursor=cursor)
                    self.assertEqual(page["total"], len(matches))
                    seen.extend(i["itemId"] for i in page["items"])
                    cursor = page["nextCursor"]
                    if cursor is None:
                        break
                self.assertIsNone(cursor)
                self.assertCountEqual(seen, matches)

    def test_label_argument_errors(self):
        for field in ("addLabels", "removeLabels"):
            for value in (None, "one", [3], ["x\n"], ["１"*41], ["ok"]*11, []):
                with self.assertRaises(WorkItemError):
                    parse("update_item", {"itemId":"T-1", "expectedRevision":1, field:value})
        with self.assertRaises(WorkItemError):
            parse("update_item", dict(itemId="T-1", expectedRevision=1, addLabels=["Ｐ：Ａ"], removeLabels=["p:a"]))
