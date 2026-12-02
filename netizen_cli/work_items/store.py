"""Work item writes on the BindingStore writer; page reads on its snapshot reader."""
from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Callable, Iterable, Sequence
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, TypeVar

from ..sessions.location import session_location
from ..sessions.policy import SessionAccessRule
from .errors import WorkItemError
from .models import RELATIONS, DependencyFilter, RelationType, Status, item_number
from .pages import MAX_RESULT_BYTES, PageCursor, add_page, canonical
from .schema import CreateItem, RelateItems, UpdateItem, label_set, normalize_label, search_words

if TYPE_CHECKING:
    from ..bindings import BindingStore

T = TypeVar("T")


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="microseconds")


def _get(db: sqlite3.Connection, app_id: str, number: int) -> sqlite3.Row:
    row = db.execute("SELECT * FROM work_items WHERE app_id=? AND item_id=?", (app_id, number)).fetchone()
    if row is None:
        raise WorkItemError("item_not_found", "Item was not found in this app.")
    return row


def _labels(db: sqlite3.Connection, number: int) -> dict[str, str]:
    return dict(db.execute("SELECT label_key,spelling FROM work_item_labels WHERE item_id=? ORDER BY label_key", (number,)))


def _add_labels(db: sqlite3.Connection, app_id: str, number: int, labels: dict[str, str]) -> None:
    db.executemany("""
        INSERT INTO work_item_labels(item_id,label_key,spelling)
        VALUES(?,?,coalesce((SELECT l.spelling FROM work_item_labels l JOIN work_items i USING(item_id)
            WHERE l.label_key=? AND i.app_id=? LIMIT 1),?))
    """, ((number, key, key, app_id, spelling) for key, spelling in labels.items()))


def _item(row: sqlite3.Row) -> dict[str, Any]:
    return {"itemId": f"T-{row['item_id']}", "title": row["title"], "description": row["description"],
            "status": row["status"], "revision": row["revision"], "createdAt": row["created_at"],
            "updatedAt": row["updated_at"]}


def _linked(db: sqlite3.Connection, number: int, binding_id: str | None) -> bool | None:
    if binding_id is None:
        return None
    return db.execute("SELECT 1 FROM work_item_sessions WHERE item_id=? AND binding_id=?",
                      (number, binding_id)).fetchone() is not None


_LINKED_NEXT_STEPS = {
    Status.TODO.value: ("If you start working on this item, set in_progress first. If you need the user's input first, "
                        "set needs_user before you ask."),
    Status.IN_PROGRESS.value: ("When the work is ready to check or you need anything from the user, set needs_user "
                               "before you reply. Don't leave it in_progress."),
    Status.NEEDS_USER.value: "Set in_progress if you resume work, or done once the user confirms.",
}


def _next_step(status: str, linked: bool | None) -> str | None:
    linked_step = _LINKED_NEXT_STEPS.get(status)
    if linked is None or linked_step is None:
        return None
    if linked:
        return linked_step
    return ("If the user asked you to work on this item, link this session now, even if you need to ask "
            "a question first. Viewing alone needs no link.")


def _result(db: sqlite3.Connection, row: sqlite3.Row, caller: str | None) -> dict[str, Any]:
    linked = _linked(db, row["item_id"], caller)
    result: dict[str, Any] = {"item": {**_item(row), "labels": list(_labels(db, row["item_id"]).values())},
                              "currentSessionLinked": linked}
    hint = _next_step(row["status"], linked)
    if hint is not None:
        result["nextStep"] = hint
    return result


def _binding(db: sqlite3.Connection, app_id: str, binding_id: str) -> sqlite3.Row:
    row = db.execute("SELECT b.native_thread_id,s.chat_id FROM bindings b JOIN scopes s USING(scope_key) "
                     "WHERE b.binding_id=? AND s.app_id=?", (binding_id, app_id)).fetchone()
    if row is None:
        raise WorkItemError("target_not_registered", "Session was not found in this app.")
    return row


def _relation(db: sqlite3.Connection, app_id: str, source: int, target: int, kind: RelationType,
              *, remove: bool, note: str | None, replace_note: bool, now: str) -> None:
    _get(db, app_id, target)
    if source == target:
        raise WorkItemError("invalid_relation", "Both endpoints must be different items.")
    if not kind.directed and target < source:
        source, target = target, source
    key = (source, target, kind.value)
    if remove:
        db.execute("DELETE FROM work_item_relations WHERE source_item_id=? AND target_item_id=? AND type=?", key)
        return
    if kind.acyclic and db.execute("""
        WITH RECURSIVE reachable(id) AS (
            SELECT ? UNION SELECT r.target_item_id FROM work_item_relations r
            JOIN reachable p ON r.source_item_id=p.id WHERE r.type=?
        ) SELECT 1 FROM reachable WHERE id=? LIMIT 1
    """, (target, kind.value, source)).fetchone():
        raise WorkItemError("relation_cycle", "This relation would create a cycle within its type.")
    db.execute("""
        INSERT INTO work_item_relations(source_item_id,target_item_id,type,note,created_at)
        VALUES(?,?,?,?,?) ON CONFLICT(source_item_id,target_item_id,type)
        DO UPDATE SET note=excluded.note WHERE ? AND note IS NOT excluded.note
    """, (*key, note, now, replace_note))


class WorkItemStore:
    def __init__(self, owner: BindingStore):
        self._owner = owner

    def create(self, app_id: str, caller: str, thread_id: str, args: CreateItem) -> dict[str, Any]:
        arguments = args.model_dump(mode="json", exclude={"requestId"})
        labels = label_set(args.labels)
        arguments["labels"] = sorted(labels)
        arguments["relations"].sort(key=lambda edge: (edge["type"], edge["targetItemId"]))
        digest = hashlib.sha256(canonical([app_id, thread_id, arguments])).hexdigest()
        db = self._owner._connection
        with self._owner._transaction():
            row = db.execute("SELECT * FROM work_items WHERE app_id=? AND create_request_id=?",
                             (app_id, args.requestId)).fetchone()
            if row is not None:
                if digest != row["create_request_digest"]:
                    raise WorkItemError("request_conflict", "This requestId already identifies a different create.")
                return {**_result(db, row, caller), "replayed": True}
            if _binding(db, app_id, caller)["native_thread_id"] != thread_id:
                raise WorkItemError("invalid_call_context", "The calling session identity changed.")
            now = _now()
            number = db.execute("""
                INSERT INTO work_items(app_id,revision,title,description,status,create_request_id,
                                       create_request_digest,created_at,updated_at)
                VALUES(?,1,?,?,?,?,?,?,?)
            """, (app_id, args.title, args.description, args.status.value, args.requestId,
                  digest, now, now)).lastrowid
            assert number is not None
            db.execute("INSERT INTO work_item_sessions(item_id,binding_id,created_at) VALUES(?,?,?)", (number, caller, now))
            _add_labels(db, app_id, number, labels)
            seen: set[tuple[RelationType, int]] = set()
            for relation in args.relations:
                target = item_number(relation.targetItemId)
                key = relation.type, target
                if key in seen:
                    raise WorkItemError("duplicate_relation", "Each initial relation must be distinct.")
                seen.add(key)
                _relation(db, app_id, number, target, relation.type, remove=False,
                          note=relation.note, replace_note=True, now=now)
            return {**_result(db, _get(db, app_id, number), caller), "replayed": False}

    def update(self, app_id: str, caller: str | None, args: UpdateItem) -> dict[str, Any]:
        db = self._owner._connection
        number = item_number(args.itemId)
        with self._owner._transaction():
            row = _get(db, app_id, number)
            if row["revision"] != args.expectedRevision:
                raise WorkItemError("revision_conflict", "Read the current revision before updating.",
                                    **_result(db, row, caller))
            title = row["title"] if args.title is None else args.title
            description = row["description"] if args.description is None else args.description
            status = row["status"] if args.status is None else args.status.value
            added, removed = label_set(args.addLabels), label_set(args.removeLabels)
            existing = _labels(db, number)
            additions = {k: v for k, v in added.items() if k not in existing}
            removals = existing.keys() & removed.keys()
            if len(existing) - len(removals) + len(additions) > 10:
                raise WorkItemError("invalid_arguments", "An item can have at most 10 labels.")
            if additions or removals or (title, description, status) != (row["title"], row["description"], row["status"]):
                db.executemany("DELETE FROM work_item_labels WHERE item_id=? AND label_key=?",
                               ((number, key) for key in removals))
                _add_labels(db, app_id, number, additions)
                db.execute("UPDATE work_items SET title=?, description=?, status=?, revision=revision+1,"
                           " updated_at=? WHERE item_id=?", (title, description, status, _now(), number))
                row = _get(db, app_id, number)
            return _result(db, row, caller)

    def link_session(self, app_id: str, caller: str, item_id: str, target: str, *, link: bool,
                     read_send: SessionAccessRule) -> dict[str, Any]:
        db = self._owner._connection
        number = item_number(item_id)
        with self._owner._transaction():
            row = _get(db, app_id, number)
            binding = _binding(db, app_id, target)
            if target != caller and not read_send.allows(binding["chat_id"]):
                raise WorkItemError("access_denied", "Read/send access is required for this target chat.")
            if link:
                db.execute("INSERT INTO work_item_sessions(item_id,binding_id,created_at) VALUES(?,?,?) ON CONFLICT(item_id,binding_id) DO NOTHING",
                           (number, target, _now()))
            else:
                db.execute("DELETE FROM work_item_sessions WHERE item_id=? AND binding_id=?", (number, target))
            return {**_result(db, row, caller), "targetSessionLinked": link}

    def relate_items(self, app_id: str, args: RelateItems) -> dict[str, Any]:
        db = self._owner._connection
        source, target = item_number(args.itemId), item_number(args.targetItemId)
        with self._owner._transaction():
            _get(db, app_id, source)
            _relation(db, app_id, source, target, args.type, remove=args.action == "remove",
                      note=args.note, replace_note="note" in args.model_fields_set, now=_now())
            return {"itemId": args.itemId, "targetItemId": args.targetItemId,
                    "type": args.type.value, "related": args.action == "set"}

    def _release_binding(self, binding_id: str) -> None:
        self._owner._connection.execute("DELETE FROM work_item_sessions WHERE binding_id=?", (binding_id,))

    async def _read(self, query: Callable[[sqlite3.Connection], T]) -> T:
        def snapshot(db: sqlite3.Connection) -> T:
            db.execute("BEGIN")
            try:
                return query(db)
            finally:
                db.rollback()
        return await self._owner._submit_query(snapshot, deadline_seconds=5.0)

    async def list_items(self, app_id: str, *, statuses: Iterable[Status] | None = None,
                         keyword: str | None = None, part_of: str | None = None,
                         dependencies: DependencyFilter | None = None,
                         labels: Sequence[str] = (),
                         binding_id: str | None = None, cursor: str | None = None,
                         limit: int = 20, tool: bool = False) -> dict[str, Any]:
        if not 1 <= limit <= 50:
            raise WorkItemError("invalid_limit", "Choose a limit between 1 and 50.")
        values = None if statuses is None else sorted({s.value for s in statuses})
        keys = sorted(label_set(labels))
        words = search_words(keyword)
        page = PageCursor(["items", app_id, values, words, part_of, binding_id, dependencies, keys])
        after = page.decode(cursor)
        where = ["i.app_id=?"]
        params: list[object] = [app_id]
        if values is not None:
            where.append("i.status IN (SELECT value FROM json_each(?))")
            params.append(json.dumps(values))
        for word in words:
            where.append("(instr(lower(i.title),lower(?))>0 OR instr(lower(i.description),lower(?))>0 "
                         "OR 'T-'||i.item_id=?)")
            params.extend([word]*3)
        if part_of is not None:
            where.append("EXISTS(SELECT 1 FROM work_item_relations r WHERE r.source_item_id=i.item_id "
                         "AND r.type='part_of' AND r.target_item_id=?)")
            params.append(item_number(part_of))
        if binding_id is not None:
            where.append("EXISTS(SELECT 1 FROM work_item_sessions s WHERE s.item_id=i.item_id AND s.binding_id=?)")
            params.append(binding_id)
        if dependencies is not None:
            operator = "EXISTS" if dependencies == DependencyFilter.UNMET else "NOT EXISTS"
            where.append(f"{operator}(SELECT 1 {_UNMET_DEPENDENCIES})")
        for key in keys:
            where.append("EXISTS(SELECT 1 FROM work_item_labels l WHERE l.item_id=i.item_id AND l.label_key=?)")
            params.append(key)
        criteria = " FROM work_items i WHERE " + " AND ".join(where)

        def read(db: sqlite3.Connection) -> dict[str, Any]:
            total = db.execute("SELECT count(*)" + criteria, params).fetchone()[0]
            query = "SELECT i.*, " + _SUMMARY + criteria
            rows = db.execute(query + (" AND (i.updated_at,i.item_id)<(?,?)" if after else "")
                              + " ORDER BY i.updated_at DESC,i.item_id DESC LIMIT ?",
                              (*params, *(after or ()), limit + 1))
            entries = [(_summary(row, tool), (row["updated_at"], row["item_id"])) for row in rows]
            result = {"total": total}
            add_page(result, entries, "items", "nextCursor", page, limit, MAX_RESULT_BYTES if tool else None)
            return result
        return await self._read(read)

    async def list_labels(self, app_id: str, *, keyword: str | None = None, cursor: str | None = None,
                          limit: int = 20, tool: bool = False) -> dict[str, Any]:
        if not 1 <= limit <= 50:
            raise WorkItemError("invalid_limit", "Choose a limit between 1 and 50.")
        key = normalize_label(keyword)[0] if keyword is not None else None
        page = PageCursor(["labels", app_id, key])
        after = page.decode(cursor)
        where = ["i.app_id=?"]
        params: list[object] = [app_id]
        if key is not None:
            where.append("instr(l.label_key,?)>0")
            params.append(key)
        if after:
            where.append("l.label_key>?")
            params.extend(after)

        def read(db: sqlite3.Connection) -> dict[str, Any]:
            rows = db.execute("SELECT l.label_key,l.spelling,count(*) FROM work_item_labels l "
                              "JOIN work_items i USING(item_id) WHERE " + " AND ".join(where) +
                              " GROUP BY l.label_key ORDER BY l.label_key LIMIT ?", (*params, limit + 1))
            entries = [({"label": spelling, "itemCount": count}, (key,)) for key, spelling, count in rows]
            result: dict[str, Any] = {}
            add_page(result, entries, "labels", "nextCursor", page, limit, MAX_RESULT_BYTES if tool else None)
            return result
        return await self._read(read)

    async def view_item(self, app_id: str, item_id: str, *, caller: str | None = None,
                        discovery: SessionAccessRule | None = None, relation_cursor: str | None = None,
                        session_cursor: str | None = None, limit: int = 20, section: str | None = None) -> dict[str, Any]:
        if not 1 <= limit <= 50:
            raise WorkItemError("invalid_limit", "Choose a limit between 1 and 50.")
        number = item_number(item_id)
        relations = PageCursor(["relations", app_id, number])
        sessions = PageCursor(["sessions", app_id, number, discovery.to_dict() if discovery else None])
        rel_after = relations.decode(relation_cursor)
        sess_after = sessions.decode(session_cursor)
        tool = discovery is not None
        allowed, access_params = _access(discovery)

        def read(db: sqlite3.Connection) -> dict[str, Any]:
            row = _get(db, app_id, number)
            result = _result(db, row, caller) if section is None else {}
            if not tool and section is None:
                result["item"]["linkedSessionCount"] = db.execute(
                    "SELECT count(*) FROM work_item_sessions WHERE item_id=?", (number,)).fetchone()[0]
            session_from = (" FROM work_item_sessions l JOIN bindings b USING(binding_id) JOIN scopes s USING(scope_key)"
                            " WHERE l.item_id=? AND s.app_id=?")
            if tool:
                result["hiddenSessions"] = bool(db.execute("SELECT 1" + session_from +
                    " AND NOT (" + allowed + ") LIMIT 1", (number, app_id, *access_params)).fetchone())
            budget = MAX_RESULT_BYTES if tool else None
            if section != "relations":
                rows = db.execute("SELECT b.binding_id,b.native_thread_id,b.project_alias,s.chat_id,s.topic_id,s.active_binding_id"
                                  + session_from + " AND (" + allowed + ")" + (" AND b.binding_id>?" if sess_after else "")
                                  + " ORDER BY b.binding_id LIMIT ?", (number, app_id, *access_params, *(sess_after or ()), limit+1))
                linked = [({"id": r["native_thread_id"], "netizen": session_location(*r)}, (r["binding_id"],)) for r in rows]
                if tool:
                    # Reserve the actual first visible session and its cursor; both independent pages advance.
                    add_page(result, linked, "sessions", "nextSessionCursor", sessions, 1, budget)
            if section != "sessions":
                rows = db.execute("""
                    WITH edges AS (
                        SELECT type,note,'forward' AS direction,target_item_id AS other FROM work_item_relations WHERE source_item_id=?
                        UNION ALL SELECT type,note,'reverse',source_item_id FROM work_item_relations WHERE target_item_id=?
                    ) SELECT e.*,i.title,i.status FROM edges e JOIN work_items i ON i.item_id=e.other
                    WHERE i.app_id=? """ + (" AND (other,type,direction)>(?,?,?)" if rel_after else "") +
                    " ORDER BY other,type,direction LIMIT ?", (number, number, app_id, *(rel_after or ()), limit+1))
                edges = [({"type": r["type"], "direction": r["direction"] if RELATIONS[r["type"]].directed else "undirected",
                           "note": r["note"], "itemId": f"T-{r['other']}", "title": r["title"], "status": r["status"]},
                          (r["other"], r["type"], r["direction"])) for r in rows]
                add_page(result, edges, "relations", "nextRelationCursor", relations, limit, budget)
            if section != "relations":
                add_page(result, linked, "sessions", "nextSessionCursor", sessions, limit, budget)
            return result
        return await self._read(read)


def _access(rule: SessionAccessRule | None) -> tuple[str, tuple[str, ...]]:
    if rule is None or rule.mode == "all":
        return "1", ()
    if rule.mode == "disabled":
        return "0", ()
    operator = "IN" if rule.mode == "only" else "NOT IN"
    return f"s.chat_id {operator} (SELECT value FROM json_each(?))", (json.dumps(rule.chat_ids),)


_UNMET_DEPENDENCIES = """
    FROM work_item_relations r JOIN work_items d ON d.item_id=r.target_item_id
    WHERE r.source_item_id=i.item_id AND r.type='depends_on' AND d.status!='done'
"""

# Correlate each indexed aggregate with the bounded, ordered page of item IDs.
_SUMMARY = f"""
    (SELECT json_group_array(spelling) FROM (SELECT spelling FROM work_item_labels l
      WHERE l.item_id=i.item_id ORDER BY l.label_key)) AS labels,
    (SELECT json_group_array(json_object('itemId','T-'||p.item_id,'title',p.title))
     FROM (SELECT i2.item_id,i2.title FROM work_item_relations r JOIN work_items i2 ON i2.item_id=r.target_item_id
           WHERE r.source_item_id=i.item_id AND r.type='part_of' ORDER BY r.target_item_id LIMIT 3) p) AS parents,
    (SELECT count(*) FROM work_item_relations WHERE source_item_id=i.item_id AND type='part_of') AS parent_count,
    (SELECT json_array(count(*) FILTER (WHERE m.status='done'),count(*) FILTER (WHERE m.status!='cancelled'))
     FROM work_item_relations r JOIN work_items m ON m.item_id=r.source_item_id
     WHERE r.target_item_id=i.item_id AND r.type='part_of') AS members,
    (SELECT json_array(count(*),count(*) FILTER (WHERE d.status='cancelled')) {_UNMET_DEPENDENCIES}) AS dependencies,
    (SELECT count(*) FROM work_item_sessions WHERE item_id=i.item_id) AS linked_count
"""


def _summary(row: sqlite3.Row, tool: bool) -> dict[str, Any]:
    done, members = json.loads(row["members"])
    unmet, cancelled = json.loads(row["dependencies"])
    result = _item(row)
    result["labels"] = json.loads(row["labels"])
    del result["description"]
    result.update(parents=json.loads(row["parents"]), parentCount=row["parent_count"],
                  membersDone=done, membersNotCancelled=members,
                  dependenciesUnmet=unmet, dependenciesCancelled=cancelled)
    if not tool:
        result["linkedSessionCount"] = row["linked_count"]
    return result

