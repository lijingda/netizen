"""Exit status for the isolated setup account check."""

import os

from openai_codex import Codex


def main() -> int:
    with Codex() as client:
        state = client.account()
        if state.account is not None or state.requires_openai_auth is False:
            return 0
        return os.EX_NOPERM


if __name__ == "__main__":
    raise SystemExit(main())
