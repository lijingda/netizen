"""Render prepared Channel material into public Codex SDK inputs."""

from dataclasses import dataclass
from pathlib import Path

from openai_codex import ImageInput, TextInput

from ...prompt_inputs import PreparedPrompt
from ...skill_references import SelectedSkill
from .sdk_gap_adapter import SkillCatalog
from ..contracts import SkillReferenceError


def to_codex_input(prompt: PreparedPrompt) -> str | list[TextInput | ImageInput]:
    if not prompt.images:
        return prompt.text
    items: list[TextInput | ImageInput] = []
    for image in prompt.images:
        items.append(TextInput(image.label))
        items.append(ImageInput(image.data_url))
    items.append(TextInput(prompt.text))
    return items


@dataclass(frozen=True, slots=True)
class CodexSkillSelection:
    catalog: SkillCatalog

    async def select(self, cwd: Path, names: tuple[str, ...]) -> tuple[SelectedSkill, ...]:
        snapshot = await self.catalog.list(cwd, force_reload=True)
        if snapshot.errors:
            raise SkillReferenceError(
                "Codex 扫描当前 Project 的 Skills 时报告错误："
                + "；".join(snapshot.errors)[:1_000]
            )
        resolved: list[SelectedSkill] = []
        for name in names:
            matches = tuple(skill for skill in snapshot.skills if skill.name == name)
            if not matches:
                raise SkillReferenceError(
                    f"当前 Project 中找不到 Skill ${name}；本条消息未执行。"
                )
            if len(matches) != 1:
                raise SkillReferenceError(
                    f"Skill ${name} 在当前目录中存在歧义；本条消息未执行。"
                )
            skill = matches[0]
            if not skill.enabled:
                raise SkillReferenceError(
                    f"Skill ${name} 当前未启用；本条消息未执行。"
                )
            resolved.append(SelectedSkill(name=skill.name, path=skill.path))
        return tuple(resolved)
