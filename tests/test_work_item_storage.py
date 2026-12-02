"""Bounded interleavings compared with an independent app-scoped item graph."""

from __future__ import annotations

import hashlib
import itertools
import json
import random
import sqlite3
import unittest
from unittest.mock import patch

from netizen_cli.bindings import BindingStore
from netizen_cli.domain import FeishuScope, ScopeKind
from netizen_cli.migrations.v24 import validate
from netizen_cli.sessions.policy import SessionAccessRule
from netizen_cli.work_items.errors import WorkItemError
from netizen_cli.work_items.models import DependencyFilter, RelationType, Status
from netizen_cli.work_items.schema import CreateItem, RelateItems, UpdateItem


def reaches(edges, source, target, kind):
    pending = [source]
    seen = set()
    while pending:
        item = pending.pop()
        if item == target:
            return True
        if item not in seen:
            seen.add(item)
            pending.extend(b for a, b, k in edges if a == item and k == kind)
    return False


class ItemStorageTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.owner = BindingStore()
        self.addCleanup(self.owner.close)
        self.db = self.owner._connection
        self.store = self.owner.work_items
        self.owner.bootstrap_project(alias="p", cwd="/p")
        self.bindings = {}
        for app, chat in itertools.product(("a", "b"), range(4)):
            binding = self.owner.create_channel_binding(
                scope=FeishuScope(app, str(chat), ScopeKind.GROUP), project_alias="p", creator_id="creator"
            )
            self.owner.assign_native_thread_id(binding.id, app + str(chat))
            self.bindings[binding.id] = (app, app + str(chat))
        self.items, self.links, self.edges, self.requests = {}, {}, {}, {}
        self.clock = self.enterContext(patch("netizen_cli.work_items.store._now", return_value="00"))

    def binding(self, app):
        return next(k for k, v in self.bindings.items() if v[0] == app)

    def create(self, app, *, relations=None, status="todo"):
        number = len(self.items) + 1
        binding = self.binding(app)
        thread_id = self.bindings[binding][1]
        args = {
            "requestId": f"request{number}",
            "title": f" item%{number} ",
            "description": f"desc_{number % 3}",
            "status": status,
            "relations": relations or [],
        }
        response = self.store.create(app, binding, thread_id, CreateItem.model_validate(args))
        self.assertFalse(response["replayed"])
        self.assertTrue(response["currentSessionLinked"])
        self.assertEqual(response["item"]["itemId"], f"T-{number}")
        edges = [{"type": r["type"], "targetItemId": r["targetItemId"], "note": r.get("note")} for r in args["relations"]]
        payload = [app, thread_id, {
            "title": args["title"].strip(), "description": args["description"], "status": status, "labels": [],
            "relations": sorted(edges, key=lambda r: (r["type"], r["targetItemId"])),
        }]
        digest = hashlib.sha256(
            json.dumps(payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode()
        ).hexdigest()
        now = self.clock.return_value
        self.items[number] = [
            app,
            1,
            args["title"].strip(),
            args["description"],
            status,
            args["requestId"],
            digest,
            now,
            now,
        ]
        self.links[number, binding] = now
        self.requests[number] = (binding, thread_id, args)
        for edge in args["relations"]:
            target = int(edge["targetItemId"][2:])
            src, dst = sorted((number, target)) if edge["type"] == "related_to" else (number, target)
            self.edges[src, dst, edge["type"]] = (edge.get("note"), now)
        return number

    def state(self):
        self.assertEqual(self.items, {r[0]: list(r[1:]) for r in self.db.execute("SELECT * FROM work_items")})
        self.assertEqual(
            self.links, {(a, b): t for a, b, t in self.db.execute("SELECT item_id,binding_id,created_at FROM work_item_sessions")}
        )
        self.assertEqual(
            self.edges,
            {(a, b, k): (n, t) for a, b, k, n, t in self.db.execute("SELECT * FROM work_item_relations")},
        )
        self.assertFalse(self.db.execute("PRAGMA foreign_key_check").fetchall())
        for a, b, kind in self.edges:
            self.assertEqual(self.items[a][0], self.items[b][0])
            if kind != "related_to":
                self.assertFalse(reaches(self.edges, b, a, kind))
        for item, binding in self.links:
            self.assertEqual(self.bindings[binding][0], self.items[item][0])

    def link(self, number, binding, link):
        app = self.items[number][0]
        fn = lambda: self.store.link_session(
            app, self.binding(app), f"T-{number}", binding, link=link, read_send=SessionAccessRule()
        )
        if self.bindings[binding][0] != app:
            with self.assertRaises(WorkItemError):
                fn()
        else:
            result = fn()
            self.assertEqual(result["targetSessionLinked"], link)
            if link:
                self.links.setdefault((number, binding), self.clock.return_value)
            else:
                self.links.pop((number, binding), None)

    def relate(self, a, b, kind, action="set", **kwargs):
        app = self.items[a][0]
        args = RelateItems.model_validate(
            dict(itemId=f"T-{a}", targetItemId=f"T-{b}", type=kind, action=action, **kwargs)
        )
        invalid = (
            a == b
            or self.items[b][0] != app
            or action == "set"
            and kind != "related_to"
            and reaches(self.edges, b, a, kind)
        )
        if invalid:
            with self.assertRaises(WorkItemError):
                self.store.relate_items(app, args)
            return
        self.store.relate_items(app, args)
        if kind == "related_to" and a > b:
            a, b = b, a
        key = (a, b, kind)
        if action == "remove":
            self.edges.pop(key, None)
        else:
            note, created = self.edges.get(key, (None, self.clock.return_value))
            self.edges[key] = (kwargs.get("note", note), created)

    def replay(self, number, conflict):
        binding, thread, args = self.requests[number]
        if binding not in self.bindings:
            return
        args = {**args, **({"description": "different"} if conflict else {})}
        app = self.items[number][0]
        if conflict:
            with self.assertRaisesRegex(WorkItemError, "requestId"):
                self.store.create(app, binding, thread, CreateItem.model_validate(args))
        else:
            reply = self.store.create(app, binding, thread, CreateItem.model_validate(args))
            self.assertTrue(reply["replayed"])
            self.assertEqual(reply["currentSessionLinked"], (number, binding) in self.links)
            self.assertEqual(reply["item"]["revision"], self.items[number][1])

    def delete_binding(self, binding):
        self.owner.delete_binding(binding)
        del self.bindings[binding]
        self.links = {k: t for k, t in self.links.items() if k[1] != binding}

    def test_rebuilt_session_table_column_order(self):
        self.db.executescript("""
            DROP TABLE work_item_sessions;
            CREATE TABLE work_item_sessions (
                created_at TEXT NOT NULL CHECK(typeof(created_at)='text'),
                binding_id TEXT NOT NULL REFERENCES bindings(binding_id) CHECK(typeof(binding_id)='text'),
                item_id INTEGER NOT NULL REFERENCES work_items(item_id) CHECK(typeof(item_id)='integer'),
                PRIMARY KEY(item_id,binding_id)
            );
            CREATE INDEX work_item_binding ON work_item_sessions(binding_id,item_id);
        """)
        validate(self.db)
        number = self.create("a")
        other = next(b for b, (app, _) in self.bindings.items() if app == "a" and b != self.binding("a"))
        self.link(number, other, True)
        self.state()

    def test_ordering_explorer(self):
        for i in range(6):
            self.create("ab"[i % 2])
            self.state()
        self.relate(1, 3, "part_of")
        self.relate(3, 5, "part_of")
        self.relate(5, 1, "part_of")
        self.relate(3, 1, "depends_on")
        self.relate(1, 2, "related_to")
        self.link(1, self.binding("a"), False)
        self.replay(1, False)
        self.state()
        for seed in (17, 153):
            rng = random.Random(seed)
            for step in range(120):
                self.clock.return_value = f"{seed:03}-{step // 4:03}"
                number = rng.choice(list(self.items))
                row = self.items[number]
                app = row[0]
                action = rng.choice(
                    ("create", "replay", "conflict", "update", "link", "unlink", "set", "remove", "delete")
                )
                with self.subTest(seed=seed, step=step, action=action):
                    if action == "create":
                        self.create(app, status=rng.choice(list(Status)).value)
                    elif action in {"replay", "conflict"}:
                        self.replay(number, action == "conflict")
                    elif action == "update":
                        status = rng.choice(list(Status)).value
                        revision = row[1] + rng.choice((0, 0, 1))
                        update = UpdateItem.model_validate(
                            dict(itemId=f"T-{number}", expectedRevision=revision, status=status)
                        )
                        if revision != row[1]:
                            with self.assertRaises(WorkItemError) as caught:
                                self.store.update(app, self.binding(app), update)
                            self.assertEqual(caught.exception.details["item"]["revision"], row[1])
                        else:
                            self.store.update(app, self.binding(app), update)
                            if row[4] != status:
                                row[4], row[1], row[8] = status, revision + 1, self.clock.return_value
                    elif action in {"link", "unlink"}:
                        self.link(number, rng.choice(list(self.bindings)), action == "link")
                    elif action in {"set", "remove"}:
                        self.relate(
                            number,
                            rng.choice(list(self.items)),
                            rng.choice(list(RelationType)).value,
                            action,
                            **rng.choice(({}, {"note": None}, {"note": "why"})),
                        )
                    else:
                        candidates = [
                            b for b in self.bindings if b not in {self.binding("a"), self.binding("b")}
                        ]
                        if candidates:
                            binding = rng.choice(candidates)
                            self.link(
                                next(i for i, r in self.items.items() if r[0] == self.bindings[binding][0]),
                                binding,
                                True,
                            )
                            self.delete_binding(binding)
                    self.state()

    def test_atomic_create_and_replay(self):
        a, b = self.create("a"), self.create("b")
        edge = {"type": "depends_on", "targetItemId": f"T-{a}"}
        n = self.create("a", relations=[edge])
        self.relate(n, a, "depends_on", "remove")
        self.link(n, self.binding("a"), False)
        self.replay(n, False)
        self.state()
        for invalid in (
            [edge, edge],
            [edge, {**edge, "targetItemId": f"T-{b}"}],
            [edge, {**edge, "targetItemId": "T-888"}],
        ):
            with self.assertRaises(WorkItemError):
                self.create("a", relations=invalid)
            self.state()
        self.db.execute("""CREATE TEMP TRIGGER injected BEFORE INSERT ON work_item_relations
                           BEGIN SELECT RAISE(ABORT,'injected'); END""")
        with self.assertRaisesRegex(sqlite3.IntegrityError, "injected"):
            self.create("a", relations=[edge])
        self.state()
        self.db.execute("DROP TRIGGER injected")
        self.create("a", relations=[edge])
        self.state()

    def test_relation_normalization_and_note_updates(self):
        a, b = self.create("a"), self.create("a")
        self.relate(a, b, "related_to", note="initial")
        self.relate(b, a, "related_to", note="updated")
        self.relate(a, b, "related_to")
        self.state()
        self.relate(b, a, "related_to", note=None)
        self.state()
        self.relate(b, a, "related_to", "remove")
        self.state()
        self.relate(b, a, "related_to", "remove")
        self.state()

    def test_create_digest_uses_normalized_stored_values(self):
        a, b = self.create("a"), self.create("a")
        binding = self.binding("a")
        thread = self.bindings[binding][1]
        edges = [{"type": "related_to", "targetItemId": f"T-{a}"},
                 {"type": "depends_on", "targetItemId": f"T-{b}", "note": "why"}]
        for initial in ([], edges):
            implicit = {"title": "  同一事项　", **({"relations": initial} if initial else {})}
            explicit = {"title": "同一事项", "description": "", "status": "todo",
                        "relations": [{"note": None, **r} for r in reversed(initial)]}
            for i, (first, retry) in enumerate(((implicit, explicit), (explicit, implicit))):
                request = f"retry-{len(initial)}-{i}"

                def create(data):
                    return self.store.create("a", binding, thread, CreateItem.model_validate({**data, "requestId": request}))

                created = create(first)
                self.assertEqual(created["item"]["title"], explicit["title"])
                self.assertEqual(create(retry), {**created, "replayed": True})
                changes = [{"title": "different"}, {"description": "new"}, {"status": "done"}]
                if initial:
                    changes.extend([
                        {"relations": initial[1:]},
                        {"relations": [{**initial[0], "note": "new"}, initial[1]]},
                        {"relations": [{**initial[0], "targetItemId": f"T-{b}"}, initial[1]]},
                        {"relations": [{**initial[0], "type": "part_of"}, initial[1]]},
                    ])
                for change in changes:
                    with self.subTest(change=change), self.assertRaises(WorkItemError) as caught:
                        create({**retry, **change})
                    self.assertEqual(caught.exception.code, "request_conflict")
                self.assertEqual(create(first), {**created, "replayed": True})

    async def test_keyword_search_uses_ascii_case_folding(self):
        binding = self.binding("a")
        for title, description in (("Vite 100% Élan", "Camel_Case"), ("Other", "No matches")):
            self.store.create("a", binding, self.bindings[binding][1],
                              CreateItem(title=title, description=description, requestId=title))
        for keyword, expected in (
                ("vITe", ["T-1"]), ("cAMEL_cASE", ["T-1"]), ("ÉLAN", ["T-1"]), ("élan", []),
                ("%", ["T-1"]), ("_", ["T-1"]), ("T-2", ["T-2"]), ("t-2", []), ("T-02", [])):
            with self.subTest(keyword=keyword):
                page = await self.store.list_items("a", keyword=keyword)
                self.assertEqual([item["itemId"] for item in page["items"]], expected)

    async def test_word_search_matches_reference_filtered_pages(self):
        rng = random.Random(63217)
        caller, other = [binding for binding, (app, _) in self.bindings.items() if app == "a"][:2]
        parent = f"T-{self.create('a')}"
        words = ["README", "常见问题", "Camel_Case", "100%", "Élan", "extra"]
        records = []
        for i in range(48):
            title, body = (rng.sample(words, 3) for _ in range(2))
            if i < 9:
                title, body = ["README", "补充常见问题"], ["Camel_Case", "100%"]
            qualifies = i < 9
            status = Status.TODO if qualifies else rng.choice(list(Status))
            labels = ["core"] if qualifies or rng.choice([True, False]) else []
            binding = caller if qualifies or rng.choice([True, False]) else other
            edges = [kind for kind in ("part_of", "depends_on") if qualifies or rng.choice([True, False])]
            args = CreateItem.model_validate(dict(title=" ".join(title), description=" ".join(body), status=status,
                labels=labels, requestId=f"word-{i}", relations=[dict(type=k, targetItemId=parent) for k in edges]))
            item = self.store.create("a", binding, self.bindings[binding][1], args)["item"]
            records.append((item["itemId"], args.title, args.description, status, binding, labels, edges))

        # SQLite lower() on these columns folds ASCII only.
        fold = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")
        samples = ["常见问题　readme", "_\u2003%\tReAdMe", "问题 readme 问题", "élan", "ÉLAN",
                   records[0][0] + " README", "t-2 readme", "missing value"]
        samples.extend(" ".join(rng.choices(words, k=3)) for _ in range(15))
        for keyword, combined in itertools.product(samples, (False, True)):
            tokens = keyword.split()
            matches = [n for n, title, body, status, binding, labels, edges in reversed(records)
                       if all(w == n or any(w.translate(fold) in text.translate(fold) for text in (title, body))
                              for w in tokens)
                       and (not combined or (status == Status.TODO and binding == caller and "core" in labels
                                             and {"part_of", "depends_on"} <= set(edges)))]
            filters = dict(statuses=[Status.TODO], binding_id=caller, labels=["CORE"], part_of=parent,
                           dependencies=DependencyFilter.UNMET) if combined else {}
            seen, cursor = [], None
            for _ in range(len(matches) + 1):
                page = await self.store.list_items("a", keyword=keyword if cursor is None else "\u3000".join(tokens),
                                                   cursor=cursor, limit=3, **filters)
                self.assertEqual(page["total"], len(matches), (keyword, combined))
                seen.extend(item["itemId"] for item in page["items"])
                cursor = page["nextCursor"]
                if cursor is None:
                    break
                with self.assertRaises(WorkItemError) as mismatch:
                    await self.store.list_items("a", keyword="other words", cursor=cursor, **filters)
                self.assertEqual(mismatch.exception.code, "invalid_cursor")
            self.assertEqual(seen, matches)
            self.assertIsNone(cursor)

    async def test_dependencies_follow_direct_prerequisite_status(self):
        done = self.create("a", status="done")
        pending = self.create("a")
        cancelled = self.create("a", status="cancelled")
        mixed, all_done, cancelled_only, member = [self.create("a") for _ in range(4)]
        self.relate(mixed, done, "depends_on")
        self.relate(mixed, pending, "depends_on")
        self.relate(all_done, done, "depends_on")
        self.relate(cancelled_only, cancelled, "depends_on")
        self.relate(member, mixed, "part_of")
        self.relate(all_done, pending, "related_to")
        self.relate(done, cancelled_only, "depends_on")

        async def check(unmet):
            for mode, expected in ((DependencyFilter.UNMET, unmet), (DependencyFilter.MET, self.items.keys() - unmet)):
                page = await self.store.list_items("a", dependencies=mode)
                self.assertEqual(page["total"], len(expected))
                self.assertEqual({row["itemId"] for row in page["items"]}, {f"T-{n}" for n in expected})

        await check({mixed, cancelled_only, done})
        for revision, status, unmet in [(1, Status.DONE, {cancelled_only, done}),
                                       (2, Status.IN_PROGRESS, {mixed, cancelled_only, done})]:
            self.store.update("a", None, UpdateItem(itemId=f"T-{pending}", expectedRevision=revision, status=status))
            await check(unmet)

    async def test_dependency_filters_partition_app_graphs_and_bind_cursors(self):
        rng = random.Random(3701)
        for app in ("a", "b"):
            nodes = []
            for _ in range(32):
                n = self.create(app, status=rng.choice(list(Status)).value)
                for target in rng.sample(nodes, rng.randrange(min(5, len(nodes)) + 1)):
                    self.relate(n, target, rng.choice(list(RelationType)).value)
                nodes.append(n)

        for app in ("a", "b"):
            full = await self.store.list_items(app, limit=50)
            self.assertEqual({r["itemId"] for r in full["items"]},
                             {f"T-{n}" for n, item in self.items.items() if item[0] == app})
            for mode in DependencyFilter:
                expected = [r for r in full["items"] if (r["dependenciesUnmet"] > 0) == (mode == DependencyFilter.UNMET)]
                page = await self.store.list_items(app, dependencies=mode, limit=50)
                self.assertEqual(page["items"], expected)
                self.assertEqual(page["total"], len(expected))

            for original, other in itertools.permutations((None, *DependencyFilter), 2):
                first = await self.store.list_items(app, dependencies=original, limit=1)
                self.assertIsNotNone(first["nextCursor"])
                with self.assertRaises(WorkItemError) as caught:
                    await self.store.list_items(app, dependencies=other, cursor=first["nextCursor"])
                self.assertEqual(caught.exception.code, "invalid_cursor")

    async def test_list_pages_match_graph(self):
        for s in list(Status) * 2:
            self.create("a", status=s.value)
        self.create("b")
        for n in range(2, 11):
            self.relate(n, 1, "part_of")
            self.relate(1, n, "depends_on")
            if n > 5:
                self.link(n, self.binding("a"), False)
        for app, statuses, keyword, parent, binding in itertools.product(
            ("a", "b"),
            (None, [], [Status.DONE, Status.IN_PROGRESS]),
            (None, "%", "_1", "T-3", "absent"),
            (None, 1),
            (None, self.binding("a")),
        ):
            expected = sorted(
                (
                    n
                    for n, r in self.items.items()
                    if r[0] == app
                    and (statuses is None or r[4] in statuses)
                    and (not keyword or keyword in r[2] or keyword in r[3] or keyword == f"T-{n}")
                    and (parent is None or (n, parent, "part_of") in self.edges)
                    and (binding is None or (n, binding) in self.links)
                ),
                key=lambda n: (self.items[n][8], n),
                reverse=True,
            )
            for limit in (1, 3, 20):
                seen, cursor = [], None
                for _ in range(len(expected) + 1):
                    page = await self.store.list_items(
                        app,
                        statuses=statuses,
                        keyword=keyword,
                        binding_id=binding,
                        part_of=f"T-{parent}" if parent else None,
                        limit=limit,
                        cursor=cursor,
                    )
                    self.assertEqual(page["total"], len(expected))
                    for item in page["items"]:
                        n = int(item["itemId"][2:])
                        seen.append(n)
                        members = [self.items[a][4] for a, b, k in self.edges if b == n and k == "part_of"]
                        deps = [self.items[b][4] for a, b, k in self.edges if a == n and k == "depends_on"]
                        parents = sorted(b for a, b, k in self.edges if a == n and k == "part_of")
                        self.assertEqual(item["parentCount"], len(parents))
                        self.assertEqual(
                            [p["itemId"] for p in item["parents"]], [f"T-{p}" for p in parents[:3]]
                        )
                        self.assertEqual(
                            (item["membersDone"], item["membersNotCancelled"]),
                            (members.count("done"), len(members) - members.count("cancelled")),
                        )
                        self.assertEqual(
                            (item["dependenciesUnmet"], item["dependenciesCancelled"]),
                            (len(deps) - deps.count("done"), deps.count("cancelled")),
                        )
                        self.assertEqual(item["linkedSessionCount"], sum(i == n for i, _ in self.links))
                    cursor = page["nextCursor"]
                    if cursor is None:
                        break
                self.assertEqual(seen, expected)
        first = await self.store.list_items("a", limit=1)
        for cursor in ("not-a-cursor", first["nextCursor"]):
            with self.assertRaises(WorkItemError):
                await self.store.list_items("b", cursor=cursor)
