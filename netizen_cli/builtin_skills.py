"""Locate and validate package-local Skills without touching user Codex state."""

from __future__ import annotations

from importlib.metadata import distributions
import json
from pathlib import Path
from typing import Protocol
from urllib.parse import unquote, urlsplit

from markdown_it import MarkdownIt
import yaml


BUILTIN_SKILL_NAMES = ("netizen-user-guide", "netizen-lark", "netizen-bulk-sessions")


class BuiltinSkillError(RuntimeError):
    """The imported installation cannot provide its complete built-in Skills."""


class SkillRootPreparation(Protocol):
    async def prepare_root(self, skills_directory: Path) -> None: ...


async def prepare_builtin_skills(port: SkillRootPreparation) -> None:
    await port.prepare_root(builtin_skill_root())


def builtin_skill_root(
    *,
    package_file: Path | None = None,
) -> Path:
    """Resolve from the actual imported package, never cwd, PATH or an instance.

    Wheels and sdists carry the packaged tree. An editable install builds
    the same tree beside its source. A bare checkout can register its canonical
    skills/ directly with Codex.
    """
    module = (package_file or Path(__file__)).resolve()
    source = module.parent.parent
    resources = module.parent / "resources"
    if not (resources.exists() or resources.is_symlink()):
        if module.parent.name != "netizen_cli" or not (source / "pyproject.toml").is_file():
            raise BuiltinSkillError("cannot identify the installed Netizen resources")
        resources = source / "build/editable/netizen_cli/resources"
        if not (resources.exists() or resources.is_symlink()):
            for dist in distributions(name="netizen-cli"):
                origin = json.loads(dist.read_text("direct_url.json") or "{}")
                if origin.get("dir_info", {}).get("editable") and origin.get("url") == source.as_uri():
                    raise BuiltinSkillError(f"editable installation is missing its built-in Skills: {resources}")
            return validate_builtin_skills(source)
    parent = resources / "skill-root" / ".agents"
    if parent.resolve() != parent:
        raise BuiltinSkillError(f"package Skill resources contain a symlink: {parent}")
    return validate_builtin_skills(parent)


def validate_builtin_skills(source_root: Path) -> Path:
    """Require every built-in Skill tree, including referenced resources."""
    raw_root = source_root.resolve() / "skills"
    if raw_root.is_symlink() or not raw_root.is_dir():
        raise BuiltinSkillError(f"built-in Skills directory is unavailable: {raw_root}")
    for name in BUILTIN_SKILL_NAMES:
        skill = raw_root / name
        if skill.is_symlink() or not skill.is_dir():
            raise BuiltinSkillError(f"built-in Skill is unavailable: {skill}")
        if name == "netizen-bulk-sessions" and not (skill / "scripts/bulk_sessions.py").is_file():
            raise BuiltinSkillError(f"missing Admin Skill script: {skill}")
        entry = skill / "SKILL.md"
        if entry.is_symlink():
            raise BuiltinSkillError(f"built-in Skill contains a symlink: {entry}")
        try:
            text = entry.read_text(encoding="utf-8")
            sections = text.split("---", 2)
            metadata = yaml.safe_load(sections[1]) if text.startswith("---\n") else None
        except (OSError, IndexError, UnicodeError, yaml.YAMLError) as error:
            raise BuiltinSkillError(f"invalid built-in Skill: {entry}") from error
        if (
            not isinstance(metadata, dict)
            or metadata.get("name") != name
            or not isinstance(metadata.get("description"), str)
            or not metadata["description"].strip()
        ):
            raise BuiltinSkillError(f"invalid built-in Skill metadata: {entry}")
        for path in skill.rglob("*"):
            if path.is_symlink():
                raise BuiltinSkillError(f"built-in Skill contains a symlink: {path}")
            if path.is_file():
                try:
                    if not path.read_bytes():
                        raise BuiltinSkillError(f"built-in Skill contains an empty file: {path}")
                    if path.suffix.lower() == ".md":
                        _validate_resources(skill, path)
                except (OSError, UnicodeError) as error:
                    raise BuiltinSkillError(f"built-in Skill resource is unreadable: {path}") from error
    return raw_root


def _validate_resources(skill: Path, document: Path) -> None:
    for block in MarkdownIt().parse(document.read_text(encoding="utf-8")):
        for token in block.children or ():
            target = token.attrGet("href") or token.attrGet("src")
            if not target:
                continue
            url = urlsplit(target)
            if url.scheme or url.netloc or not url.path:
                continue
            resource = (document.parent / unquote(url.path)).resolve()
            if not resource.is_relative_to(skill) or not resource.exists():
                raise BuiltinSkillError(
                    f"built-in Skill reference is missing or outside its tree: {document} -> {target}"
                )
