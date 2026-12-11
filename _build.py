"""Setuptools hooks for the physical, package-local built-in Skill directory."""

from pathlib import Path
import shutil

from setuptools.command.build_py import build_py
from setuptools.command.sdist import sdist


_SKILLS = Path("netizen_cli/resources/skill-root/.agents/skills")
_NAMES = ("netizen-lark", "netizen-user-guide", "netizen-runtime-guidance")


def _copy_skills(source: Path, target: Path) -> None:
    for name in _NAMES:
        skill = source / name
        if not (skill / "SKILL.md").is_file():
            raise ValueError(f"missing built-in Skill: {skill}")
        for item in (skill, *skill.rglob("*")):
            if item.is_symlink() or not (item.is_dir() or item.is_file()):
                raise ValueError(f"unsupported built-in Skill resource: {item}")
        shutil.copytree(skill, target / name)


class BuildPy(build_py):
    def run(self) -> None:
        super().run()
        source = Path(__file__).resolve().parent
        # PEP 660 discards build_lib. Keep its generated data in the checkout's
        # build directory so the editable module can find the same physical layout.
        build = source / "build" / "editable" if self.editable_mode else Path(self.build_lib).resolve()
        destination = build / "netizen_cli" / "resources"
        packaged = source / _SKILLS
        if destination.resolve() != destination or destination == packaged.parents[2] or destination.is_relative_to(source / "skills"):
            raise ValueError("package resource output overlaps source resources")
        if destination.exists():
            shutil.rmtree(destination)
        destination.mkdir(parents=True)
        _copy_skills(source / "skills" if (source / "skills").is_dir() else packaged, build / _SKILLS)
        shutil.copyfile(source / "config.example.yaml", destination / "config.example.yaml")


class BuildSdist(sdist):
    def make_release_tree(self, base_dir, files) -> None:
        super().make_release_tree(base_dir, files)
        tree = Path(base_dir)
        source = tree / "skills"
        if source.is_dir():
            _copy_skills(Path(__file__).resolve().parent / "skills", tree / _SKILLS)
            shutil.rmtree(source)
