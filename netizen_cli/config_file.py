"""Atomic updates to the instance configuration file and its shared snapshot."""

from __future__ import annotations

import contextlib
import os
import stat
import tempfile
import threading
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Generic, Protocol, TypeVar

import yaml


class AdminPortConfigurationError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class ConfigFileSnapshot:
    path: Path
    content: bytes = field(repr=False)
    identity: tuple[int, ...]

    @classmethod
    def read(cls, path: Path) -> "ConfigFileSnapshot":
        if not stat.S_ISREG(path.lstat().st_mode):
            raise AdminPortConfigurationError(f"configuration must be a regular file: {path}")
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
        with os.fdopen(descriptor, "rb") as source:
            before = os.fstat(source.fileno())
            if not stat.S_ISREG(before.st_mode):
                raise AdminPortConfigurationError(f"configuration must be a regular file: {path}")
            content = source.read()
            after = os.fstat(source.fileno())
        identity = _identity(before)
        if identity != _identity(after) or identity != _identity(path.lstat()):
            raise AdminPortConfigurationError(f"configuration changed while reading: {path}")
        return cls(path, content, identity)

    def require_unchanged(self) -> None:
        if self != self.read(self.path):
            raise AdminPortConfigurationError(
                f"configuration changed since startup; retry with the current configuration: {self.path}"
            )


class ConfigFileEditor:
    """Serialize instance-owned section edits against one exact file snapshot.

    Settings services share this object so their successful writes do not make
    each other stale. External edits still conflict with the complete snapshot;
    they are never silently merged or made effective in the running service.
    """

    def __init__(self, snapshot: ConfigFileSnapshot) -> None:
        self._snapshot = snapshot
        self._lock = threading.RLock()

    def update_section(self, name: str, value: object) -> None:
        with self._lock:
            loaded = yaml.safe_load(self._snapshot.content)
            if not isinstance(loaded, dict):
                raise AdminPortConfigurationError("configuration root must be a mapping")
            loaded[name] = value
            self._snapshot = write_configuration(self._snapshot, loaded)


class ConfigUnavailable(ValueError):
    pass


class ConfigConflict(ValueError):
    pass


class _SectionValue(Protocol):
    def to_dict(self) -> dict[str, Any]: ...


SectionT = TypeVar("SectionT", bound=_SectionValue)


class ConfigSection(Generic[SectionT]):
    """Publish immutable snapshots after serialized writes to the existing YAML."""

    def __init__(self, value: SectionT, *, section: str, editor: ConfigFileEditor | None,
                 conflict_message: str) -> None:
        self._snapshot = (value, uuid.uuid4().hex)
        self._editor, self._section = editor, section
        self._conflict_message = conflict_message
        self._write_lock = threading.Lock()

    def snapshot(self) -> tuple[SectionT, str]:
        # Readers never wait for file I/O.
        return self._snapshot

    @property
    def current(self) -> SectionT:
        return self._snapshot[0]

    @property
    def revision(self) -> str:
        return self._snapshot[1]

    @property
    def editable(self) -> bool:
        return self._editor is not None

    def update(self, value: SectionT, *, expected_revision: str) -> None:
        with self._write_lock:
            if expected_revision != self.revision:
                raise ConfigConflict(self._conflict_message)
            self._publish(value)

    def modify(self, change: Callable[[SectionT], SectionT | None]) -> tuple[SectionT, bool]:
        with self._write_lock:
            value = change(self.current)
            if value is None:
                return self.current, False
            self._publish(value)
            return value, True

    def _publish(self, value: SectionT) -> None:
        if self._editor is None:
            raise ConfigUnavailable("instance configuration is unavailable")
        self._editor.update_section(self._section, value.to_dict())
        # Every successful save invalidates grants/cursors, even if unchanged.
        self._snapshot = (value, uuid.uuid4().hex)


def _identity(metadata: os.stat_result) -> tuple[int, ...]:
    return (
        metadata.st_dev, metadata.st_ino, metadata.st_mode, metadata.st_size,
        metadata.st_mtime_ns, metadata.st_ctime_ns,
    )


def persist_admin_port(snapshot: ConfigFileSnapshot, port: int) -> ConfigFileSnapshot:
    """Preserve all YAML values and refuse a detected concurrent human edit.

    The caller retains its listening socket and instance lifetime lock. This
    deliberately does not acquire the CLI maintenance lock (the CLI may still
    be waiting for this startup). Only the previously absent port is added.
    """

    _validate_port(port)
    loaded = yaml.safe_load(snapshot.content)
    if not isinstance(loaded, dict):
        raise AdminPortConfigurationError("configuration root must be a mapping")
    values = loaded.setdefault("adminWeb", {})
    if not isinstance(values, dict) or "port" in values:
        raise AdminPortConfigurationError("Admin port allocation requires an absent port")
    # YAML aliases may share this mapping with another key. Updating Admin
    # must not mutate those unrelated values through Python object identity.
    values = dict(values)
    loaded["adminWeb"] = values
    values["port"] = port
    return write_configuration(snapshot, loaded)


def _validate_port(port: int) -> None:
    if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
        raise AdminPortConfigurationError("Admin port must be from 1 to 65535")


def write_configuration(snapshot: ConfigFileSnapshot, loaded: dict) -> ConfigFileSnapshot:
    """Replace the existing instance YAML after checking its exact snapshot."""
    content = yaml.safe_dump(loaded, allow_unicode=True, sort_keys=False).encode("utf-8")
    snapshot.require_unchanged()
    descriptor, temporary_name = tempfile.mkstemp(prefix=".netizen-config-", dir=snapshot.path.parent)
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "wb") as output:
            os.fchmod(output.fileno(), 0o600)
            output.write(content)
            output.flush()
            os.fsync(output.fileno())
        snapshot.require_unchanged()
        os.replace(temporary, snapshot.path)
    finally:
        with contextlib.suppress(FileNotFoundError):
            temporary.unlink()
    return ConfigFileSnapshot.read(snapshot.path)
