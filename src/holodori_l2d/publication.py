"""Publish staged model files while preserving existing output on failure."""

from __future__ import annotations

import filecmp
import shutil
import tempfile
from pathlib import Path

from .util import has_link


def check_output_folder(destination: Path) -> None:
    if has_link(destination) or (destination.exists() and not destination.is_dir()):
        raise ValueError(f"输出路径不是普通目录：{destination}")


def _prune(path: Path, root: Path) -> None:
    for parent in path.parents:
        if parent == root:
            break
        try:
            parent.rmdir()
        except OSError:
            break  # A directory may be nonempty, in use, or already gone.


def _install(staged: Path, destination: Path, changed: list[str], stale: list[str], record: str | None) -> None:
    # Backups outlive the staging directory if restoration fails or is interrupted.
    backups = Path(tempfile.mkdtemp(prefix=".holodori-backup-", dir=destination.parent))
    applied: list[tuple[Path, Path | None]] = []
    new_parents: list[Path] = []
    changes: list[tuple[str, Path | None]] = [(name, staged / name) for name in changed]
    changes.extend((name, None) for name in stale)
    if record is not None:
        changes.append((record, staged / record))
    keep_backups = True
    try:
        for name, source in changes:
            target = destination / name
            backup = None
            if target.exists():
                backup = backups / name
                backup.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(target, backup)
            if source is None:
                target.unlink()
            else:
                if not target.parent.exists():
                    new_parents.append(target)
                    target.parent.mkdir(parents=True, exist_ok=True)
                source.replace(target)
            applied.append((target, backup))
    except BaseException as error:
        failed = []
        for target, backup in reversed(applied):
            try:
                if backup is None:
                    target.unlink(missing_ok=True)
                else:
                    backup.replace(target)
            except OSError:
                failed.append(str(target))
        for path in reversed(new_parents):
            _prune(path, destination)
        if failed:
            raise RuntimeError(f"导出回滚未完成，备份保留在 {backups}。未恢复：{', '.join(failed)}") from error
        keep_backups = False
        raise
    else:
        keep_backups = False
        for name in stale:
            _prune(destination / name, destination)
    finally:
        if not keep_backups:
            shutil.rmtree(backups, ignore_errors=True)


def publish_files(staged: Path, destination: Path, files: list[str], *, force: bool,
                  stale: list[str] | None = None, record: str | None = None) -> None:
    """Preflight conflicts under the caller's lock and publish staged files."""
    check_output_folder(destination)
    if not destination.exists():
        staged.rename(destination)
        return

    changed = []
    for name in [*files, *([record] if record is not None else [])]:
        target = destination / name
        if has_link(target, root=destination) or (target.exists() and not target.is_file()):
            raise ValueError(f"输出路径不是普通文件：{target}")
        if target.is_file():
            if filecmp.cmp(staged / name, target, shallow=False):
                if name == record:
                    record = None
                continue
            if not force and name != record:
                raise ValueError(f"输出文件已存在且内容不同（可使用 --force）：{target}")
        if name != record:
            changed.append(name)
    if changed or stale or record is not None:
        _install(staged, destination, changed, stale or [], record)
