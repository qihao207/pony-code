"""Workspace root validation and path sandboxing."""

from __future__ import annotations

from pathlib import Path

from src.security.workspace_paths import resolve_workspace


class WorkspaceSandbox:
    """Validated workspace directory rejecting filesystem roots, home dirs, and files."""

    def __init__(self, path: str | Path) -> None:
        raw = Path(path).expanduser()
        if not raw.exists() or not raw.is_dir():
            raise ValueError(f"Workspace must be an existing directory: {raw}")
        resolved = raw.resolve(strict=True)
        anchor = Path(resolved.anchor).resolve() if resolved.anchor else resolved
        home = Path.home().resolve()
        if resolved == anchor or resolved == home or resolved.parent == resolved:
            raise ValueError(f"Refusing overbroad workspace root: {resolved}")
        self.root: Path = resolved

    def resolve(self, relative_path: str, *, for_write: bool = False) -> Path:
        return resolve_workspace(relative_path, self.root, for_write=for_write)
