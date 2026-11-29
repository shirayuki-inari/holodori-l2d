"""Validate export ownership and publish a fully staged model."""

from __future__ import annotations

import filecmp
import hashlib
import shutil
from pathlib import Path

from .naming import EXPORT_INFO, export_owner, read_export_info, same_export_owner
from .util import json_bytes, write_atomic
from .vtube import ensure_config


def check_destination(destination: Path, owner: str, *, force: bool) -> bool:
    if destination.resolve() != destination or (destination.exists() and not destination.is_dir()):
        raise ValueError(f"输出路径不是普通目录：{destination}")
    previous_owner = export_owner(destination)
    if same_export_owner(previous_owner, owner):
        return True
    if previous_owner is not None and not force:
        raise ValueError(f"输出目录属于其他导出（{previous_owner}），请换一个目录或使用 --force：{destination}")
    return False


def _stale_files(folder: Path, files: list[str]) -> list[str]:
    recorded = read_export_info(folder).get("files", [])
    if not isinstance(recorded, list):
        return []
    current = {Path(name) for name in files}
    candidates = {item for item in recorded if isinstance(item, str)}
    stale = []
    for name in sorted(candidates):
        relative = Path(name)
        if (relative in current or relative.is_absolute() or relative.drive or ".." in relative.parts or relative.as_posix() != name
                or name == EXPORT_INFO or name.endswith(".vtube.json")):
            continue
        path = folder / relative
        if path.resolve() == path and path.is_file():
            stale.append(name)
    return stale


def _prune(path: Path, root: Path) -> None:
    for parent in path.parents:
        if parent == root or not parent.is_dir() or any(parent.iterdir()):
            break
        parent.rmdir()


def _install(staged: Path, destination: Path, changed: list[str], stale: list[str]) -> None:
    """Replace generated files, keeping backups until the new record is in place."""
    backups = staged.parent / "previous"
    applied: list[tuple[Path, Path | None]] = []
    new_parents = []
    changes = [(name, staged / name) for name in changed]
    changes.extend((name, None) for name in stale)
    changes.append((EXPORT_INFO, staged / EXPORT_INFO))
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
    except BaseException:
        for target, backup in reversed(applied):
            if backup is None:
                target.unlink(missing_ok=True)
            else:
                backup.replace(target)
        for path in reversed(new_parents):
            _prune(path, destination)
        raise
    for name in stale:
        _prune(destination / name, destination)


def publish_export(staged: Path, destination: Path, files: list[str], model: Path,
                   info: dict, *, force: bool) -> tuple[Path, list[str]]:
    """Publish a complete export after checking ownership and every output path."""
    lock_id = hashlib.sha256(destination.name.casefold().encode("utf-8")).hexdigest()
    lock = destination.parent / f".holodori-export-{lock_id}.lock"
    try:
        lock.mkdir()
    except FileExistsError as error:
        raise ValueError(f"另一次导出正在使用目录，请稍后重试：{destination}") from error
    try:
        same_owner = check_destination(destination, info["export_id"], force=force)
        config = destination / (model.name.removesuffix(".model3.json") + ".vtube.json")
        if config.exists():
            if not config.is_file():
                raise ValueError(f"VTube Studio 配置路径不是文件：{config}")
        elif not config.is_symlink():
            ensure_config(model, existing_icon=(destination / "icon.jpg").is_file())
            files = [*files, config.name]
        else:
            raise ValueError(f"VTube Studio 配置路径不是文件：{config}")

        write_atomic(staged / EXPORT_INFO, json_bytes(info))
        if not destination.exists():
            staged.rename(destination)
            return config, []

        changed = []
        for name in [*files, EXPORT_INFO]:
            target = destination / name
            if target.resolve() != target or (target.exists() and not target.is_file()):
                raise ValueError(f"输出路径不是普通文件：{target}")
            if name == EXPORT_INFO:
                continue
            if target.is_file():
                if filecmp.cmp(staged / name, target, shallow=False):
                    continue
                if not force:
                    raise ValueError(f"输出文件已存在且内容不同（可使用 --force）：{target}")
            changed.append(name)
        stale = _stale_files(destination, files) if same_owner else []
        _install(staged, destination, changed, stale)
        return config, stale
    finally:
        lock.rmdir()
