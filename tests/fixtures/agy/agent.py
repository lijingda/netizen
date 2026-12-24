"""Test-only stdio peer. Steps and barrier files belong to a temporary test directory."""

import json
import os
from pathlib import Path
import signal
import sys
import time


def packet(step, ids):
    if "request" in step:
        frame = {"method": step["request"], "params": step["params"]}
        if "id" in step:
            frame["id"] = step["id"]
    elif "update" in step:
        frame = {"method": "session/update", "params": {"sessionId": step.get("session", "s"), "update": step["update"]}}
    elif "error" in step:
        frame = {"id": ids[step["reply"]], "error": step["error"]}
    else:
        frame = {"id": ids[step["reply"]], "result": step["result"]}
    return json.dumps({"jsonrpc": "2.0", **frame}) + "\n"


def ordinary_contract():
    """The contract driver advances real, outstanding ACP requests at explicit barriers."""
    pending = {}
    starts = steers = stops = 0
    for line in sys.stdin:
        frame = json.loads(line)
        method, params = frame["method"], frame["params"]
        sid = params.get("sessionId")
        if method == "session/new":
            sid = f"contract-{len(pending)}"
            pending[sid] = []
            result = {"sessionId": sid}
        elif method == "session/prompt":
            if pending[sid]:
                steers += 1
            else:
                starts += 1
            pending[sid].append(frame["id"])
            continue
        elif method == "session/cancel":
            stops += 1
            continue
        elif method == "session/list":
            # The peer's opaque cursor carries a test control. The adapter never uses this value.
            control = json.loads(params["cursor"])
            if control:
                sid = control["session"]
                assert pending[sid]
                chunk = {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": control["answer"]}}
                sys.stdout.write(packet({"session": sid, "update": chunk}, {}))
                for rpc_id in reversed(pending[sid]):
                    sys.stdout.write(packet({"reply": "prompt", "result": {"stopReason": control["reason"]}}, {"prompt": rpc_id}))
                pending[sid].clear()
            result = {"sessions": [], "nextCursor": json.dumps([starts, steers, stops])}
        else:
            raise AssertionError(method)
        sys.stdout.write(packet({"reply": "control", "result": result}, {"control": frame["id"]}))
        sys.stdout.flush()


def main():
    directory = Path(os.environ["SCRIPTED_ACP_DIR"])
    assert os.environ["SCRIPTED_LOGIN_VALUE"] == "from-launcher"
    file_mode = os.environ.get("AGY_CLI_FORCE_FILE_TOKEN_STORAGE")
    with (directory / "environments").open("a") as log:
        print(json.dumps([sys.argv[1], file_mode]), file=log)
    if sys.argv[1:] == ["usage", "--json"]:
        assert Path.cwd() == directory
        assert sys.stdin.read() == ""
        with (directory / "usage-calls").open("a") as calls:
            print(os.getpid(), file=calls)
        mode = (directory / "usage-mode").read_text()
        if mode == "wait":
            signal.pause()
        if mode == "large":
            sys.stdout.buffer.write(b"x" * (4 * 1024 * 1024))
        else:
            sys.stdout.buffer.write((directory / "usage-output").read_bytes())
        sys.exit(5 if mode == "nonzero" else 0)
    if sys.argv[1:3] == ["conversations", "clean"]:
        with (directory / "clean-calls").open("a") as calls:
            print(json.dumps([sys.argv, os.getpid()]), file=calls)
        mode = (directory / "clean-mode").read_text()
        if mode == "signal":
            os.kill(os.getpid(), signal.SIGTERM)
        if mode == "wait":
            signal.pause()
        # Misleading output must never affect the exit-code-only contract.
        print("failure" if mode == "ok" else "success", flush=True)
        sys.exit(0 if mode == "ok" else 5)
    assert sys.argv[1:] == ["acp", "--dangerously-skip-permissions"]
    steps = json.loads((directory / "steps.json").read_text())
    if isinstance(steps, dict):
        steps = steps["file" if file_mode else "native"]
    with (directory / "starts").open("a") as starts:
        print(os.getpid(), file=starts)
    ids = {}
    for step in steps:
        if "expect" in step:
            frame = json.loads(sys.stdin.readline())
            assert frame["method"] == step["expect"]
            for key, value in step.get("params", {}).items():
                assert frame["params"][key] == value
            ids[step.get("as", step["expect"])] = frame.get("id")
        elif "receive" in step:
            # An answer to a request and a cancel notification have no mandated order.
            expected = [
                {"method": "$/cancel_request", "params": {"requestId": ids[item["cancel_request"]]}}
                if "cancel_request" in item else item for item in step["receive"]
            ]
            while expected:
                frame = json.loads(sys.stdin.readline())
                assert frame.pop("jsonrpc") == "2.0"
                if "method" in frame and "id" in frame:
                    ids[frame["method"]] = frame.pop("id")
                expected.remove(frame)
        elif "batch" in step:
            os.write(1, "".join(packet(item, ids) for item in step["batch"]).encode())
        elif "reply" in step or "update" in step or "request" in step:
            sys.stdout.write(packet(step, ids))
            sys.stdout.flush()
        elif "barrier" in step:
            (directory / "waiting").touch()
            while not (directory / step["barrier"]).exists():
                time.sleep(0.01)
        elif step == "ordinary-contract":
            return ordinary_contract()
        elif step == "disconnect":
            os.close(sys.stdout.fileno())
        elif step == "exit":
            return
        elif step == "ignore-terminate":
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
        else:
            raise AssertionError("unknown fixture step")
    # An idle agent stays alive until the owner closes stdin.
    for _ in sys.stdin:
        raise AssertionError("unexpected client frame")


if __name__ == "__main__":
    main()
