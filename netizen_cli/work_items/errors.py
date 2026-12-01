from __future__ import annotations

from typing import Any


class WorkItemError(ValueError):
    def __init__(self, code: str, message: str, **details: object):
        super().__init__(message)
        self.code = code
        self.details = details

    def result(self) -> dict[str, Any]:
        return {"error": {"code": self.code, "message": f"{self} Nothing was written.", **self.details}}

