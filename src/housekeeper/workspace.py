"""Workspace validation shared by the CLI and browser."""

from __future__ import annotations

import os
import shlex
import shutil
from dataclasses import dataclass, field
from pathlib import Path

MIN_FREE_BYTES = 64 * 1024 * 1024


def cli_command(workspace: Path, subcommand: str = "gui") -> str:
    """Copyable CLI command with the workspace given explicitly."""
    return shlex.join(["housekeeper", "--workspace", str(workspace), subcommand])


@dataclass
class WorkspaceCheck:
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors


def _inside(child: Path, parent: Path) -> bool:
    return child == parent or parent in child.parents


def check_workspace(
    workspace: Path,
    sources: tuple[Path, ...] | list[Path] = (),
    *,
    read_only: bool = False,
    must_exist: bool = False,
) -> WorkspaceCheck:
    """Validate a candidate workspace without creating or modifying anything."""
    result = WorkspaceCheck()
    try:
        ws = Path(workspace).expanduser().resolve()
    except (OSError, RuntimeError, ValueError) as exc:
        result.errors.append(f"invalid workspace path {workspace}: {exc}")
        return result
    if ws.exists() and not ws.is_dir():
        result.errors.append(f"workspace {ws} is not a directory")
        return result
    if not ws.exists():
        if must_exist or read_only:
            result.errors.append(f"workspace {ws} does not exist")
            return result
        anchor = next((p for p in ws.parents if p.exists()), None)
        if anchor is None or not anchor.is_dir():
            result.errors.append(f"no existing parent for workspace {ws}")
            return result
        probe = anchor
    else:
        probe = ws
        if not os.access(ws, os.R_OK | os.X_OK):
            result.errors.append(f"workspace {ws} is not readable")
            return result
    if not read_only and not os.access(probe, os.W_OK):
        result.errors.append(f"cannot write to {probe}; choose a writable workspace")
        return result
    try:
        free = shutil.disk_usage(probe).free
        if free < MIN_FREE_BYTES:
            result.errors.append(f"only {free // (1024 * 1024)} MiB free at {probe}")
    except OSError:
        result.warnings.append(f"could not determine free space at {probe}")
    for source in sources:
        try:
            src = Path(source).expanduser().resolve()
        except (OSError, RuntimeError, ValueError):
            continue
        if _inside(ws, src):
            result.errors.append(f"workspace {ws} is inside scanned source {src}")
        elif _inside(src, ws):
            result.errors.append(f"scanned source {src} is inside workspace {ws}")
        else:
            try:
                if os.stat(probe).st_dev == os.stat(src).st_dev:
                    result.warnings.append(
                        f"workspace shares a device with source {src}; consider relocating it"
                    )
            except OSError:
                pass
    return result
