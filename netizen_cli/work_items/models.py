"""Work-item vocabulary shared by storage, agent tools and Admin."""
from __future__ import annotations

import re
from enum import StrEnum
from typing import Self


class Status(StrEnum):
    label: str
    order: int
    ended: bool

    def __new__(cls, value: str, label: str, order: int, ended: bool) -> Self:
        member = str.__new__(cls, value)
        member._value_ = value
        member.label, member.order, member.ended = label, order, ended
        return member

    TODO = "todo", "待开始", 0, False
    IN_PROGRESS = "in_progress", "进行中", 1, False
    NEEDS_USER = "needs_user", "待用户处理", 2, False
    DONE = "done", "已完成", 3, True
    CANCELLED = "cancelled", "已取消", 4, True


class DependencyFilter(StrEnum):
    label: str

    def __new__(cls, value: str, label: str) -> Self:
        member = str.__new__(cls, value)
        member._value_ = value
        member.label = label
        return member

    MET = "met", "已满足"
    UNMET = "unmet", "有未完成"


class RelationType(StrEnum):
    forward_label: str
    reverse_label: str
    directed: bool
    acyclic: bool

    def __new__(cls, value: str, forward: str, reverse: str, directed: bool, acyclic: bool) -> Self:
        member = str.__new__(cls, value)
        member._value_ = value
        member.forward_label, member.reverse_label = forward, reverse
        member.directed, member.acyclic = directed, acyclic
        return member

    PART_OF = "part_of", "属于", "包含", True, True
    DEPENDS_ON = "depends_on", "依赖", "被依赖", True, True
    RELATED_TO = "related_to", "相关", "相关", False, False


RELATIONS = {r.value: r for r in RelationType}


def item_number(value: str) -> int:
    if (not re.fullmatch(r"T-[1-9][0-9]{0,18}", value)
            or int(value[2:]) > 2**63 - 1):
        raise ValueError("Use T- followed by a positive SQLite integer without leading zeros.")
    return int(value[2:])

