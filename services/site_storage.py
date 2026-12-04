"""Stable storage layout for one configured hospital per process."""

from __future__ import annotations

import hashlib
import os
import re
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class SiteStorage:
    hospital: str
    directory: Path

    @classmethod
    def open(cls, root: Path, hospital: str) -> SiteStorage:
        # Keep the standalone browser worker independent of the research package.
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_:.-]{0,159}", hospital):
            raise ValueError("Expected a hospital identifier")
        directory = root.resolve() / hashlib.sha256(hospital.encode()).hexdigest()
        directory.mkdir(parents=True, exist_ok=True)
        if directory.is_symlink():
            raise ValueError("Expected a dedicated site directory")
        return cls(hospital, directory)

    @classmethod
    def optional(cls) -> SiteStorage | None:
        if "HOSPITALOS_SITE_ROOT" not in os.environ and "HOSPITALOS_SITE_ID" not in os.environ:
            return None
        return cls.configured()

    @classmethod
    def configured(cls) -> SiteStorage:
        root = os.environ.get("HOSPITALOS_SITE_ROOT")
        if not root:
            raise ValueError("HOSPITALOS_SITE_ROOT is required")
        return cls.open(Path(root), os.environ.get("HOSPITALOS_SITE_ID", ""))

    def database(self, name: str) -> Path:
        path = self.directory / (name + ".sqlite")
        if path.is_symlink() or (path.exists() and path.stat().st_nlink != 1):
            raise ValueError("Expected a dedicated site database")
        return path
