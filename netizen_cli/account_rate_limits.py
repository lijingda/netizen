"""Shared account quota values and read port."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Literal, Protocol


class AccountRateLimitsUnavailable(RuntimeError):
    """The response cannot supply a trustworthy quota projection."""


@dataclass(frozen=True, slots=True)
class AccountRateLimitWindow:
    used_percent: int
    window_duration_mins: int | None
    resets_at: int | None


@dataclass(frozen=True, slots=True)
class AccountCredits:
    has_credits: bool
    unlimited: bool
    balance: int | None


@dataclass(frozen=True, slots=True)
class AccountMonthlyCreditLimit:
    limit: int | Decimal | None
    used: int | Decimal
    remaining_percent: int
    resets_at: int
    unit: Literal["credit", "usd"] = "credit"


@dataclass(frozen=True, slots=True)
class AccountRateLimitBucket:
    limit_id: str | None
    limit_name: str | None
    primary: AccountRateLimitWindow | None
    secondary: AccountRateLimitWindow | None
    credits: AccountCredits | None = None
    monthly_limit: AccountMonthlyCreditLimit | None = None


@dataclass(frozen=True, slots=True)
class AccountRateLimitsSnapshot:
    buckets: tuple[AccountRateLimitBucket, ...]


class AccountRateLimits(Protocol):
    async def read(self) -> AccountRateLimitsSnapshot: ...
