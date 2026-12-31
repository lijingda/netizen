#!/usr/bin/env python3
"""Manage ordinary sessions through this instance's limited Admin login."""

import argparse
import hashlib
import html
import http.client
import ipaddress
import json
import math
import os
import re
import sys
import tempfile
import time
from datetime import datetime, timezone
from http.cookies import SimpleCookie
from pathlib import Path
from urllib.parse import urlencode, urlsplit


STATES = {"active": "active", "archived": "archived", "unstarted": "lazy"}
ACTIONS = {"archive": "归档", "unarchive": "恢复", "delete": "删除"}
FIELDS = ("bindingId", "nativeThreadId", "title", "preview", "project", "chatLabel", "chatId",
          "chatType", "sessionType", "createdAt", "updatedAt", "current", "running", "state")
LIMITS = {"archive": 1000, "unarchive": 20, "delete": 100}  # Restoring also loads each session.
POST_TIMEOUT = 180
SESSIONS = "/api/v1/sessions"


class Error(Exception):
    """Only fixed local diagnostics may reach the caller."""


class Rejected(Error):
    def __init__(self, status, code, detail=""):
        self.status, self.code = status, code
        message = {
            400: "请求参数无效，请核对筛选条件和时间格式。",
            401: "登录无效或已过期，请重新授权并重新生成清单。",
            403: "授权范围或请求来源不符。",
            404: "未找到指定会话。",
            409: "操作凭据或会话状态已变化。",
        }.get(status, "管理服务未完成请求。")
        if code == "backend_unsupported":
            message = "当前实例不支持这项操作或筛选条件。"
        elif code == "action_capacity":
            message = "短时间内处理的会话过多，请约 10 分钟后重新生成清单。"
        elif code == "operation_rejected" and detail:
            # The server says what happened, including a restore that only partly succeeded.
            message = detail
        super().__init__(message)


def encode(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False)


def save(path, data):
    temp = tempfile.NamedTemporaryFile(dir=path.parent, delete=False, mode="w", encoding="utf-8")
    try:
        with temp:
            temp.write(encode(data))
        os.replace(temp.name, path)
    finally:
        Path(temp.name).unlink(missing_ok=True)


class Admin:
    def __init__(self, work):
        url, root = os.getenv("NETIZEN_ADMIN_URL"), os.getenv("NETIZEN_ROOT")
        if not url or not root:
            raise Error("缺少 NETIZEN_ADMIN_URL 或 NETIZEN_ROOT，无法定位当前实例。")
        self.url = urlsplit(url)
        if (self.url.scheme != "http" or self.url.path not in ("", "/") or self.url.username is not None
                or self.url.query or self.url.fragment or not self.url.port or not Path(root).is_absolute()):
            raise Error("当前实例的管理地址或目录无效。")
        ipaddress.ip_address(self.url.hostname)
        self.instance = {"url": "http://" + self.url.netloc, "root": root}
        self.work = work.resolve() if work else Path(tempfile.mkdtemp(prefix="netizen-admin-")).resolve()
        self.path = self.work / "credential.json"
        self.credential = {"instance": self.instance, "cookies": {}}
        if work:
            self.credential = json.loads(self.path.read_text(encoding="utf-8"))
            if self.credential["instance"] != self.instance:
                raise Error("授权与当前实例不符。")

    def request(self, path, *, query=None, body=None, timeout=60):
        # HTTPConnection uses the exact socket endpoint. No ambient proxies, redirects or retries.
        connection = http.client.HTTPConnection(self.url.hostname, self.url.port, timeout=timeout)
        headers = {"Host": self.url.netloc, "Connection": "close"}
        cookies = self.credential["cookies"]
        if cookies:
            headers["Cookie"] = "; ".join(k + "=" + v for k, v in cookies.items())
        if query:
            path += "?" + urlencode(query, doseq=True)
        if body is not None:
            headers.update({"Content-Type": "application/json", "Origin": self.instance["url"]})
        try:
            connection.request("GET" if body is None else "POST", path,
                               None if body is None else encode(body).encode(), headers)
            response = connection.getresponse()
            raw = response.read()
            for header in response.headers.get_all("Set-Cookie", []):
                for name, cookie in SimpleCookie(header).items():
                    if cookie.value:
                        cookies[name] = cookie.value
                    else:
                        cookies.pop(name, None)
            if path == "/login" and response.status == 200:
                return raw.decode()
            if path == "/logout" and response.status == 204:
                return
            data = json.loads(raw)
            if not isinstance(data, dict):
                raise Error("管理服务响应格式无效。")
            if response.status != 200:
                if not isinstance(data.get("code"), str) or not isinstance(data.get("message"), str):
                    raise Error("管理服务响应格式无效。")
                raise Rejected(response.status, data["code"], data["message"])
            return data
        finally:
            connection.close()


def login(admin, args):
    page = admin.request("/login")
    nonce = re.search(r'id="login-nonce"[^>]*value="([^"]+)"', page)
    if not nonce or not admin.credential["cookies"]:
        raise Error("未取得登录凭据，请稍后再试。")
    data = admin.request("/api/v1/login/start", body={"nonce": nonce[1], "scope": "sessions"})
    admin.credential.update(nonce=nonce[1], nextPoll=time.time() + data["interval"],
                            expiresAt=data["expiresAt"])
    save(admin.path, admin.credential)
    return {"message": "请本实例管理员打开链接并核对用户码。授权仅限会话管理，有效期 30 分钟。",
            "workDir": str(admin.work), "verificationUri": data["verificationUri"],
            "userCode": data["userCode"], "expiresAt": data["expiresAt"]}


def login_status(admin, args):
    credential = admin.credential
    end = time.monotonic() + args.wait
    state = "pending"
    if "sessionUntil" in credential:
        # The preauth cookie was consumed. Check revocation without issuing action grants.
        try:
            admin.request(SESSIONS, query={"inventoryState": "lazy", "pageSize": 10})
            state = "authenticated"
        except Rejected as error:
            if error.status != 401:
                raise
            state = "expired"
    while state == "pending":
        delay = credential["nextPoll"] - time.time()
        if time.time() >= credential["expiresAt"]:
            state = "expired"
            break
        if delay > 0:
            if delay > end - time.monotonic():
                break
            time.sleep(delay)
        # Let a started poll finish. Dropping it can lose an approval the server has just redeemed.
        data = admin.request("/api/v1/login/state")
        state = data["state"]
        if state == "authenticated":
            if data.get("scope") != "sessions" or not 0 < data["expiresInSeconds"] <= 1800:
                raise Error("未取得仅限会话管理的授权。")
            credential["sessionUntil"] = time.time() + data["expiresInSeconds"]
            credential.pop("nonce")
        elif state == "pending":
            credential["nextPoll"] = time.time() + max(1, data["interval"])
        save(admin.path, credential)
    messages = {"pending": "等待管理员在飞书确认。", "authenticated": "已获得会话管理授权。",
                "denied": "未获授权，请确认账号在管理员名单中。", "expired": "授权已过期。",
                "idle": "没有待确认的授权。", "failed": "登录未完成。"}
    remaining = credential.get("sessionUntil", credential["expiresAt"]) - time.time()
    return {"state": state, "message": messages[state],
            "minutesLeft": max(0, math.ceil(remaining / 60)) if state in ("authenticated", "pending") else 0}


def logout(admin, args):
    try:
        if "nonce" in admin.credential:
            admin.request("/api/v1/login/cancel", body={"nonce": admin.credential["nonce"]})
        else:
            admin.request("/logout", body={})
    except Exception:
        raise Error("未能确认服务端退出，已移除本地凭据。授权到期后失效。") from None
    finally:
        admin.path.unlink(missing_ok=True)
    return {"message": "已退出并移除本地凭据。清单和结果文件已保留。"}


def rows(admin, state, **filters):
    query = {"inventoryState": STATES[state], "pageSize": 100, **filters}
    seen = set()
    while True:
        page = admin.request(SESSIONS, query=query)
        if not isinstance(page["items"], list):
            raise Error("会话列表格式无效。")
        for row in page["items"]:
            if row["catalogState"] != STATES[state]:
                raise Error("会话目录状态不一致。")
            yield row
        cursor = page["nextCursor"]
        if cursor is None:
            return
        if not isinstance(cursor, str) or not cursor or cursor in seen:
            raise Error("会话分页游标无效。")
        seen.add(cursor)
        query["cursor"] = cursor


def lookup(admin, ids, first="active"):
    # Match Binding IDs exactly even when another row has one of these native IDs.
    found = {}
    for state in sorted(STATES, key=lambda state: state != first):
        missing = [key for key in ids if key not in found]
        if not missing:
            break
        try:
            for row in rows(admin, state, identity=missing):
                if row["bindingId"] in missing:
                    found[row["bindingId"]] = row
        except Rejected as error:
            if state != "archived" or error.status != 409 or error.code != "backend_unsupported":
                raise
    return found


def running(row):
    runtime = row["runtime"]
    return bool(runtime and (runtime["primaryStatusResolution"] in ("local", "deferred", "unavailable")
                             or runtime["primaryStatus"] == "goal-active"))


def iso(value):
    return None if value is None else datetime.fromtimestamp(value, timezone.utc).isoformat()


def project(row):
    lazy = row["catalogState"] == "lazy"
    return {"bindingId": row["bindingId"], "nativeThreadId": row["nativeThreadId"],
            "title": row["nativeTitle"] or ("未开始的会话" if lazy else "未命名会话"),
            "preview": row["nativePreview"], "project": row["projectAlias"], "chatLabel": row["chatLabel"],
            "chatId": row["chatId"], "chatType": row["chatType"], "sessionType": row["sessionType"],
            "createdAt": row["registeredAt"] if lazy else iso(row["createdAt"]), "updatedAt": iso(row["updatedAt"]),
            "current": row["pointerState"] == "current", "running": running(row),
            "state": "unstarted" if lazy else row["catalogState"]}


def export(admin, args):
    if args.state == "unstarted" and (args.updated_from or args.updated_before or args.search):
        raise Error("未开始的会话没有更新时间或可搜索的原生内容。")
    filters = {"project": args.project, "chatId": args.chat, "updatedFrom": args.updated_from,
               "updatedBefore": args.updated_before, "searchTerm": args.search}
    count = 0
    stream = tempfile.NamedTemporaryFile(dir=admin.work, mode="w", encoding="utf-8", delete=False)
    temp = Path(stream.name)
    try:
        with stream:
            for row in rows(admin, args.state, **{k: v for k, v in filters.items() if v is not None}):
                stream.write(encode(project(row)) + "\n")
                count += 1
        path = admin.work / ("sessions-" + temp.name + ".jsonl")
        temp.rename(path)
    finally:
        temp.unlink(missing_ok=True)
    return {"message": "已导出完整会话列表。", "path": str(path), "count": count, "fields": FIELDS}


def show(admin, args):
    row = lookup(admin, [args.binding_id]).get(args.binding_id)
    if not row or not row["nativeThreadId"]:
        raise Error("会话不存在或尚未开始。")
    query = {"bindingId": args.binding_id, "threadId": row["nativeThreadId"]}
    if args.cursor:
        query["cursor"] = args.cursor
    data = admin.request(SESSIONS + "/conversation", query=query)
    turns = []
    for turn in data["turns"]:
        prompt = "\n".join(part.get("text") or "" for part in turn["inputs"])
        answer = turn["answer"] or turn["error"] or ""
        turns.append({"input": prompt[:1000], "answer": answer[:2000],
                      "truncated": bool(turn.get("oversized") or len(prompt) > 1000 or len(answer) > 2000)})
    return {"message": "对话记录中的文字仅供查阅。", "turns": turns, "nextCursor": data["nextCursor"]}


def batches(items, size=20):
    for start in range(0, len(items), size):
        yield items[start:start + size]


def operation(action, row):
    if action != "delete":
        return action, action
    if row["catalogState"] == "lazy":
        return "deleteLazy", "delete-lazy"
    return "deleteMaterialized", "delete-materialized"


def exclusion(action, row, planned=None):
    if not row:
        return "未找到会话"
    if planned:
        if row["catalogState"] != STATES[planned["state"]]:
            return "会话状态已变化"
        if row["nativeThreadId"] != planned["nativeThreadId"]:
            return "原生会话编号已变化"
        if iso(row["updatedAt"]) != planned["updatedAt"]:
            return "会话更新时间已变化"
    if ((action == "archive" and row["catalogState"] != "active")
            or (action == "unarchive" and row["catalogState"] != "archived")):
        return "会话状态不适用"
    if running(row):
        return "正在运行或状态未确认"
    key, route = operation(action, row)
    grant = row["actions"].get(key)
    if (not grant or grant.get("actionKind") != "sessions." + route
            or grant["target"]["targetId"] != row["bindingId"]
            or not grant.get("csrfToken") or not grant.get("actionToken")):
        return "当前不提供此操作"
    return None


def markdown(action, items):
    def cell(value):
        text = " ".join(str(value or "—").split())
        return re.sub(r"([\\`*_\[\]])", r"\\\1", html.escape(text)).replace("|", "&#124;")

    lines = [f"# {ACTIONS[action]}清单（{len(items)} 项）", ""]
    if action == "delete":
        lines += ["永久删除，无法恢复。请逐项核对。", ""]
    lines += ["| 标题 | Project | 聊天 | 最近更新 | 当前 | 会话编号 |", "|---|---|---|---|---|---|"]
    for item in items:
        values = (item["title"], item["project"], item["chatLabel"] or item["chatId"],
                  item["updatedAt"], "是" if item["current"] else "否", item["bindingId"])
        lines.append("| " + " | ".join(map(cell, values)) + " |")
    return "\n".join(lines) + "\n"


def check_ids(action, ids):
    limit = LIMITS[action]
    if not 1 <= len(ids) <= limit or len(set(ids)) != len(ids):
        raise Error(f"请提供 1 至 {limit} 个不同的准确会话编号。")


def plan(admin, args):
    ids = list(dict.fromkeys(line.strip() for line in args.ids.read_text(encoding="utf-8").splitlines()
                             if line.strip()))
    check_ids(args.action, ids)
    items, excluded = [], []
    for batch in batches(ids):
        found = lookup(admin, batch, "archived" if args.action == "unarchive" else "active")
        for key in batch:
            row = found.get(key)
            reason = exclusion(args.action, row)
            if reason:
                excluded.append({"bindingId": key, "reason": reason})
            else:
                item = project(row)
                del item["preview"]
                items.append(item)
    data = {"version": 1, "action": args.action, "instance": admin.instance, "items": items,
            "createdAt": datetime.now(timezone.utc).isoformat(), "workDir": str(admin.work)}
    content = encode(data).encode()
    path = admin.work / ("plan-" + hashlib.sha256(content).hexdigest() + ".json")
    doc = path.with_suffix(".md")
    with path.open("xb") as stream:
        stream.write(content)
    path.chmod(0o400)
    doc.write_text(markdown(args.action, items), encoding="utf-8")
    doc.chmod(0o400)
    return {"message": "请先核对并确认本次清单，删除须单独确认。", "action": args.action,
            "count": len(items), "excludedCount": len(excluded), "excluded": excluded,
            "planPath": str(path), "markdownPath": str(doc), **({"items": items} if len(items) <= 100 else {})}


def read_plan(admin, path):
    content = path.read_bytes()
    data = json.loads(content)
    if (path != admin.work / ("plan-" + hashlib.sha256(content).hexdigest() + ".json")
            or data.get("version") != 1 or data.get("action") not in ACTIONS
            or data.get("instance") != admin.instance or data.get("workDir") != str(admin.work)):
        raise Error("清单已修改、格式无效或不属于本次授权和实例。")
    check_ids(data["action"], [item["bindingId"] for item in data["items"]])
    for item in data["items"]:
        if set(item) != set(FIELDS) - {"preview"} or item["state"] not in STATES:
            raise Error("清单条目格式无效。")
    return data


def post(admin, action, row):
    key, route = operation(action, row)
    grant = row["actions"][key]
    body = {k: grant[k] for k in ("target", "csrfToken", "actionToken")}
    if action == "unarchive":
        body["actionKind"] = grant["actionKind"]
    try:
        response = admin.request(SESSIONS + "/" + route, body=body, timeout=POST_TIMEOUT)
        if response.get("bindingId") == row["bindingId"]:
            return "done", None
    except Rejected as error:
        if error.status in (409, 404):
            return "notDone", str(error)
        if error.status == 401:
            return "notExecuted", str(error)
    except Exception:
        pass
    return "unknown", "结果未确认，请在 Admin 中核对，勿重试。"


def apply(admin, args):
    source = args.plan.resolve(strict=True)
    data = read_plan(admin, source)
    path = source.with_suffix(".results.jsonl")
    try:
        output = path.open("x", encoding="utf-8")
    except FileExistsError:
        raise Error("这份清单已使用，请核对原结果，不能重复执行。") from None
    counts = dict(done=0, notDone=0, unknown=0, notExecuted=0)
    reasons = {}
    stop = None
    with output:
        # Deletion is permanent and slower, so read each session again just before deleting it.
        for batch in batches(data["items"], 1 if data["action"] == "delete" else 20):
            if not stop:
                try:
                    found = lookup(admin, [item["bindingId"] for item in batch], batch[0]["state"])
                    # Validate the entire group before attempting its first mutation.
                    checks = []
                    for item in batch:
                        row = found.get(item["bindingId"])
                        checks.append((row, exclusion(data["action"], row, item)))
                except Rejected as error:
                    stop = "重新读取失败，" + str(error)
                except Exception:
                    stop = "重新读取失败，已停止。"
            for index, item in enumerate(batch):
                status, reason = "notExecuted", stop
                if not stop:
                    row, reason = checks[index]
                    if not reason:
                        status, reason = post(admin, data["action"], row)
                        if status in ("unknown", "notExecuted"):
                            stop = "已停止，后续项目未执行。"
                record = {"bindingId": item["bindingId"], "status": status, "reason": reason}
                output.write(encode(record) + "\n")
                output.flush()
                counts[status] += 1
                if reason:
                    reasons[reason] = reasons.get(reason, 0) + 1
    return {"message": "执行已停止，请核对逐项结果。" if stop else "清单已处理，请核对逐项结果。",
            "counts": counts, "reasons": reasons, "resultPath": str(path), "stopped": bool(stop)}


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise Error("命令或参数无效，请使用 --help 查看用法。")

    def print_help(self, file=None):
        print(encode({"message": self.format_help()}))


def main():
    os.umask(0o077)
    parser = Parser(description="经飞书管理员确认后管理当前实例的普通会话。")
    commands = parser.add_subparsers(required=True)
    for name, handler in (("login", login), ("login-status", login_status), ("export", export),
                          ("show", show), ("plan", plan), ("apply", apply), ("logout", logout)):
        sub = commands.add_parser(name)
        sub.set_defaults(run=handler, work=None)
        if name != "login":
            sub.add_argument("--work", type=Path, required=True, help="login 返回的 workDir")
        if name == "login-status":
            sub.add_argument("--wait", type=int, default=0, help="最多等待秒数（0–60）")
        if name == "export":
            sub.add_argument("--state", choices=STATES, default="active")
            sub.add_argument("--project", action="append", help="Project 别名，可重复指定")
            sub.add_argument("--chat", help="聊天 ID")
            sub.add_argument("--updated-from", help="带时区的 ISO 时间，含起点")
            sub.add_argument("--updated-before", help="带时区的 ISO 时间，不含终点")
            sub.add_argument("--search", help="原生会话搜索词")
        if name == "show":
            sub.add_argument("binding_id")
            sub.add_argument("--cursor")
        if name == "plan":
            sub.add_argument("action", choices=ACTIONS)
            sub.add_argument("--ids", type=Path, required=True, help="每行一个完整 bindingId")
        if name == "apply":
            sub.add_argument("plan", type=Path, help="已确认的清单 JSON 路径")
    args = parser.parse_args()
    if not 0 <= getattr(args, "wait", 0) <= 60:
        raise Error("--wait 必须在 0 至 60 秒之间。")
    admin = Admin(args.work)
    if args.run not in (login, login_status, logout) and "sessionUntil" not in admin.credential:
        raise Error("请先运行 login-status 确认授权。")
    return args.run(admin, args)


if __name__ == "__main__":
    try:
        result = main()
    except Error as error:
        result = {"error": True, "message": str(error)}
    except (http.client.HTTPException, ConnectionError, TimeoutError):
        result = {"error": True, "message": "无法连接当前实例的管理服务。"}
    except OSError:
        result = {"error": True, "message": "无法访问管理服务或工作文件，请检查权限和路径。"}
    except Exception:
        result = {"error": True, "message": "地址、文件或管理服务响应格式无效。"}
    print(encode(result))
    sys.exit(int(bool(result.get("error") or result.get("stopped")
                      or result.get("state") in ("denied", "failed", "expired", "idle"))))
