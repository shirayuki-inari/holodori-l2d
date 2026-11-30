"""Prepare, publish and archive Live2D model exports."""

from __future__ import annotations

import filecmp
import hashlib
import importlib.util
import re
import shutil
import tempfile
from datetime import datetime
from pathlib import Path

from . import assets, catalog, search
from .icon import card_thumbnail_name, save_icon, select_thumbnail
from .naming import (EXPORT_INFO, card_model_id, export_key, export_names, export_owner, model_id_from_input,
                     read_export_info, same_export_owner, validate_name)
from .rebuild import rebuild
from .search import character_label, downloadable
from .util import (display_path, filesystem_path, json_bytes, output_dir, report_item, report_summary,
                   status, summarize, without_windows_prefix, write_atomic, write_zip)
from .vtube import ensure_config


MOTION_LEVEL = re.compile(r"lv[0-9]{2}")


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
        if "\0" in name:
            continue
        relative = Path(name)
        if (relative in current or relative.is_absolute() or relative.drive or ".." in relative.parts or relative.as_posix() != name
                or name == EXPORT_INFO or name.endswith(".vtube.json")):
            continue
        path = folder / relative
        try:
            if path.resolve() == path and path.is_file():
                stale.append(name)
        except (OSError, RuntimeError):  # Unreadable paths and symlink loops in old records.
            continue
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


def _selected_assets(
    names: set[str], model_id: str, character: str, motion_level: str | None
) -> tuple[list[str], list[str]]:
    if f"live2d_mdl_{model_id}" not in names:
        raise ValueError(f"游戏资源索引中找不到模型：live2d_mdl_{model_id}")
    expressions = sorted(n for n in names if re.fullmatch(rf"live2d_exp_.+_{character}_000", n))
    if not motion_level:
        return expressions, []
    motions = sorted(n for n in names if re.fullmatch(rf"live2d_mot_.+_{motion_level}(?:_lp)?", n))
    if not motions:
        raise ValueError(f"游戏资源索引中找不到 {motion_level} 动作")
    return expressions, motions


def zip_exports(folders: list[Path], destination: Path, *, force: bool) -> tuple[Path, bool]:
    """Archive exported folders into one ZIP; return it and whether it was written."""
    if filesystem_path(destination).exists() and not force:
        return destination, False
    status.update("打包 ZIP……")
    return write_zip(destination, folders), True


def bundle_exports(results: list[dict], root: Path, name: str, *, force: bool) -> Path | None:
    """Pack all successful exports together: one model as <folder>.zip, several as <name>.zip."""
    folders = [Path(item["result"]["output_dir"]) for item in results if item["status"] == "ok"]
    if not folders:
        return None
    destination = (folders[0].with_name(folders[0].name + ".zip") if len(folders) == 1
                   else root / f"{name}.zip")
    archive, written = zip_exports(folders, destination, force=force)
    status.print(f"压缩包：{display_path(archive)}" if written
                 else f"压缩包已存在，未覆盖：{display_path(archive)}（需要更新时加 --force）")
    return archive


def prefetch(models: list[tuple[str, str | None]], *, cache_root: Path | None = None,
             catalog_path: Path | None = None, motion_level: str | None = None,
             catalog_revision: int = 0, **_: object) -> None:
    """Download several models' assets in one upstream call.

    ``models`` holds (asset ID, card ID) pairs. Failures are only reported here:
    each model's ``prepare`` retries what is still missing and records the error.
    """
    if motion_level is not None and not MOTION_LEVEL.fullmatch(motion_level):
        raise ValueError("动作等级应为 lv05 这样的格式")
    if len(models) < 2 or importlib.util.find_spec("holodori_asset_tools") is None:
        return
    try:
        cache_root, catalog_file = catalog.cache_paths(cache_root, catalog_path)
        parsed = [(*model_id_from_input(asset_id), card_id) for asset_id, card_id in models]
        wanted = [f"live2d_mdl_{model_id}" for model_id, _, _ in parsed]
        snapshot = catalog.load_catalog(catalog_file, wanted, refreshable=catalog_path is None,
                                        min_revision=catalog_revision)
        names = snapshot.names
        selected = []
        for model_id, character, card_id in parsed:
            try:
                expressions, motions = _selected_assets(names, model_id, character, motion_level)
            except ValueError:
                continue
            thumbnail = select_thumbnail(names, card_id)
            selected += [f"live2d_mdl_{model_id}", *expressions, *motions, *([thumbnail] if thumbnail else [])]
        with status.scope(f"{len(models)} 个模型"):
            assets.download(cache_root, snapshot, list(dict.fromkeys(selected)))
    except Exception as error:  # Best effort only: prepare() retries and reports per model.
        status.print(f"批量下载未全部完成，将逐个重试：{error}")


def prepare(
    asset_id: str,
    *,
    output_name: str | None = None,
    model_name: str | None = None,
    card_info: dict | None = None,
    output_root: Path | None = None,
    cache_root: Path | None = None,
    catalog_path: Path | None = None,
    catalog_revision: int = 0,
    motion_level: str | None = None,
    force: bool = False,
    make_zip: bool = False,
) -> dict:
    """Download, extract and rebuild one model; ``model_name`` renames its files.

    Motions are experimental and exported only when ``motion_level`` (e.g. "lv05") is given.
    """
    if importlib.util.find_spec("holodori_asset_tools") is None:
        raise RuntimeError("缺少资源依赖 holodori_asset_tools，请按 README 的安装命令安装 [assets]。")
    if motion_level is not None and not MOTION_LEVEL.fullmatch(motion_level):
        raise ValueError("动作等级应为 lv05 这样的格式")
    if output_name is not None:
        validate_name(output_name)
    if model_name is not None:
        validate_name(model_name)

    model_id, character = model_id_from_input(asset_id)
    bundle = f"live2d_mdl_{model_id}"
    card_id = card_info.get("card_id") if card_info is not None else asset_id
    destination = filesystem_path(output_dir(output_root)).resolve() / (output_name or f"live2d_{model_id}")
    owner = ((card_info or {}).get("export_id") or (card_info or {}).get("card_id")
             or (asset_id if card_model_id(asset_id) is not None else bundle))
    check_destination(destination, owner, force=force)
    cache_root, catalog_file = catalog.cache_paths(cache_root, catalog_path)
    notes = []

    status.update("读取资源索引……")
    wanted = [bundle, *filter(None, [card_thumbnail_name(card_id)])]
    snapshot = catalog.load_catalog(catalog_file, wanted, refreshable=catalog_path is None,
                                    min_revision=catalog_revision)
    names = snapshot.names
    expressions, motions = _selected_assets(names, model_id, character, motion_level)
    thumbnail = select_thumbnail(names, card_id)
    if thumbnail is None and card_thumbnail_name(card_id) is not None:
        notes.append("未找到卡牌缩略图，未生成 icon.jpg")  # Outfit-only models never have one.
    thumbnails = [thumbnail] if thumbnail else []
    bundles = assets.download(cache_root, snapshot, [bundle, *expressions, *motions, *thumbnails])

    destination.parent.mkdir(parents=True, exist_ok=True)
    with (tempfile.TemporaryDirectory(prefix="live2d-extract-", dir=cache_root) as temp,
          tempfile.TemporaryDirectory(prefix=".holodori-export-", dir=destination.parent) as stage_dir):
        extracted = Path(temp)
        staged = Path(stage_dir) / "model"
        to_extract = [bundle, *expressions, *thumbnails]
        for number, name in enumerate(to_extract, 1):
            status.update(f"提取资源 {number}/{len(to_extract)}")
            assets.extract_bundle(bundles[name], extracted)
        model_dir = extracted / bundle
        if not model_dir.is_dir() or not any(model_dir.glob("*.png")):
            raise RuntimeError(f"模型包提取失败：{bundle}")
        missing = [name for name in expressions if not assets.nonempty(extracted / name / f"{name}.json")]
        if missing:
            raise RuntimeError("表情包提取失败：" + ", ".join(missing))
        status.update("生成模型文件……" if not motions else f"生成模型文件并转换 {len(motions)} 个动作……")
        try:
            summary = rebuild(model_dir, staged, motion_bundles=[bundles[name] for name in motions],
                              model_name=model_name)
        except (KeyError, TypeError, OverflowError) as error:
            raise ValueError(f"模型资源格式无效：{bundle}（{error}）") from error
        files = summary.pop("files")
        generated = files.copy()
        if thumbnail:
            icon = save_icon(extracted / thumbnail, staged)
            generated.append(icon.name)
            summary["icon"] = str(without_windows_prefix(destination / icon.name))
            summary["icon_asset"] = thumbnail

        model = Path(summary["model"])
        config, removed = publish_export(staged, destination, generated, model, {
            **(card_info or {}), "asset_id": model_id, "export_id": owner, "files": files,
        }, force=force)
        summary["model"] = str(without_windows_prefix(destination / model.name))
        summary["vtube"] = str(without_windows_prefix(config))
    if removed:
        summary["removed"] = removed
    summary["asset_id"] = model_id
    if output_name is not None:
        summary.update(card_id=card_id, output_name=output_name)
    summary["output_dir"] = str(without_windows_prefix(destination))
    if make_zip:
        archive, written = zip_exports([destination], destination.with_name(destination.name + ".zip"),
                                       force=force)
        summary["zip"] = str(without_windows_prefix(archive))
        if not written:
            notes.append("压缩包已存在，未覆盖（需要更新时加 --force）")
    if notes:
        summary["notes"] = notes
    return summary


def download_cards(rows: list[dict], index: dict, *, make_zip: bool = False, **options) -> dict:
    """Export each row into its own folder; ``make_zip`` packs all successful ones into one ZIP."""
    options.setdefault("catalog_revision", index.get("catalog_revision") or 0)
    root = output_dir(options.get("output_root"))
    prefetch([(row["resource_name"], row["card_id"]) for row in rows if downloadable(row)], **options)
    names = export_names(rows, search.browse_rows(index), root)
    results = []
    for number, (row, (folder, title)) in enumerate(zip(rows, names, strict=True), 1):
        label = f"[{number}/{len(rows)}] {row['name']} · {character_label(row)}"
        item = {"card_id": row["card_id"], "name": row["name"]}
        with status.scope(label):
            try:
                if not downloadable(row):
                    raise ValueError("资源索引中没有此卡牌的模型")
                card_info = {"card_id": row["card_id"], "export_id": export_key(row),
                             "card_name": row["name"], "resource_name": row["resource_name"]}
                item["result"] = prepare(row["resource_name"], output_name=folder, model_name=title,
                                         card_info=card_info, make_zip=False, **options)
                item["status"] = "ok"
            except Exception as error:
                item.update(status="error", error=str(error))
        results.append(item)
        report_item(label, item)
    summary = summarize(results)
    report_summary(summary)
    if make_zip:
        archive = bundle_exports(results, root, datetime.now().strftime("live2d_%Y%m%d-%H%M%S"),
                                 force=bool(options.get("force")))
        if archive is not None:
            summary["zip"] = str(archive)
    return summary
