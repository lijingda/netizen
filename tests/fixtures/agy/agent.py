"""Test-only stdio peer. Steps and barrier files belong to a temporary test directory."""

import json
import os
from pathlib import Path
import signal
import sys
import time


def send(frame):
    print(json.dumps({"jsonrpc": "2.0", **frame}), flush=True)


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
            ids[step["expect"]] = frame.get("id")
        elif "reply" in step:
            send({"id": ids[step["reply"]], "result": step["result"]})
        elif "update" in step:
            send({"method": "session/update", "params": {"sessionId": "s", "update": step["update"]}})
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
