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


def main():
    directory = Path(os.environ["SCRIPTED_ACP_DIR"])
    assert sys.argv[1:] == ["acp", "--dangerously-skip-permissions"]
    assert os.environ["SCRIPTED_LOGIN_VALUE"] == "from-launcher"
    steps = json.loads((directory / "steps.json").read_text())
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
            expected = step["receive"].copy()
            while expected:
                frame = json.loads(sys.stdin.readline())
                assert frame.pop("jsonrpc") == "2.0"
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
