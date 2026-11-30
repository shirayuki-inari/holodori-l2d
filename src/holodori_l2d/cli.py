"""搜索卡牌，光标多选并下载 Live2D 模型；也支持 ID 和批量文件。"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import platform
import re
import sys
import tempfile
import threading
import time
import types
from concurrent.futures import ThreadPoolExecutor, wait
from dataclasses import asdict
from pathlib import Path
from typing import TYPE_CHECKING

import httpx

from . import __version__
from .export import check_destination, publish_export
from .icon import card_thumbnail_name, save_icon, select_thumbnail
from .master import APP_VERSION
from .naming import card_model_id, model_id_from_input, validate_name
from .rebuild import rebuild
from .util import (atomic_destination, cache_dir, display_path, filesystem_path, format_size, json_bytes, output_dir,
                   report_item, report_summary, status, summarize, use_utf8_stdio, without_windows_prefix,
                   write_atomic, write_zip)

if TYPE_CHECKING:
    from holodori_asset_tools.catalog import Catalog, Entry

MOTION_LEVEL = re.compile(r"lv[0-9]{2}")


class BundleIntegrityError(ValueError):
    """The response does not match the asset catalog."""


def _is_id(value: str) -> bool:
    try:
        model_id_from_input(value)
        return True
    except ValueError:
        return False


def _batch_entry(card_id: str, folder_name: str) -> None:
    if not _is_id(card_id):
        raise ValueError(f"卡牌或模型 ID 格式不正确：{card_id}")
    validate_name(folder_name)


def _fetch_bundles(jobs: list[tuple[Entry, Path]], *, workers: int = 8) -> None:
    """Download, validate and decrypt uncached asset bundles in parallel."""
    from holodori_asset_tools import crypto

    if not jobs:
        return
    total = sum(entry.size for entry, _ in jobs)
    received = 0
    lock = threading.Lock()

    def fetch(client: httpx.Client, entry: Entry, destination: Path) -> None:
        nonlocal received
        for attempt in range(3):
            size = 0
            expected_md5 = entry.md5.lower()
            raw_md5 = hashlib.md5(usedforsecurity=False)
            decoded_md5 = hashlib.md5(usedforsecurity=False)
            try:
                with atomic_destination(destination) as temporary:
                    with temporary.open("wb") as output, client.stream("GET", entry.url) as response:
                        response.raise_for_status()
                        for number, chunk in enumerate(response.iter_bytes(chunk_size=64 * 1024)):
                            size += len(chunk)
                            with lock:
                                received += len(chunk)
                            if entry.size > 0 and size > entry.size:
                                raise BundleIntegrityError(f"资源大小超过预期的 {entry.size} 字节")
                            # Upstream decryption changes only the header, which fits in the first chunk.
                            decoded = crypto.decrypt(chunk, entry.name) if number == 0 else chunk
                            if expected_md5:
                                raw_md5.update(chunk)
                                decoded_md5.update(decoded)
                            output.write(decoded)
                    if entry.size > 0 and size != entry.size:
                        raise BundleIntegrityError(f"资源大小不符（应为 {entry.size}，实际 {size}）")
                    if not size:
                        raise BundleIntegrityError("资源响应为空")
                    if expected_md5 and expected_md5 not in (raw_md5.hexdigest(), decoded_md5.hexdigest()):
                        raise BundleIntegrityError("资源 MD5 校验失败")
            except (httpx.TransportError, httpx.HTTPStatusError, BundleIntegrityError) as failure:
                with lock:
                    received -= size
                retryable = not isinstance(failure, httpx.HTTPStatusError) or failure.response.status_code >= 500
                if not retryable or attempt == 2:
                    raise RuntimeError(str(failure)) from failure
                time.sleep(0.2 * 2**attempt)
                continue
            return

    def show(done: int) -> None:
        size = format_size(received) + (f"/{format_size(total)}" if total else "")
        status.update(f"下载资源 {done}/{len(jobs)} · {size}")

    with httpx.Client(http2=True, timeout=120, follow_redirects=True) as client:
        pool = ThreadPoolExecutor(max_workers=workers)
        futures = [pool.submit(fetch, client, entry, path) for entry, path in jobs]
        pending = set(futures)
        try:
            while pending:
                _, pending = wait(pending, timeout=0.2)
                show(len(jobs) - len(pending))
        except BaseException:
            pool.shutdown(wait=False, cancel_futures=True)
            raise
        pool.shutdown()
    errors = [f"{entry.name}：{error}" for (entry, _), future in zip(jobs, futures, strict=True)
              if (error := future.exception()) is not None]
    if errors:
        raise RuntimeError("下载失败：" + "；".join(errors[:3]) + ("……" if len(errors) > 3 else ""))


def _extract_bundle(source: Path, destination: Path) -> None:
    from holodori_asset_tools.entrypoint.extract import AssetBundle

    if platform.system() == "Android":
        # UnityPy imports the FMOD audio toolkit while loading its texture converter.
        # FMOD has no Android build, but these Live2D bundles contain no audio.
        sys.modules.setdefault("fmod_toolkit", types.ModuleType("fmod_toolkit"))
    try:
        AssetBundle(source, source.name).extract(destination)
    except Exception as error:
        raise RuntimeError(f"资源包提取失败：{source.name}：{error}") from error


def _load_catalog(catalog: Path, wanted: list[str], *, refreshable: bool,
                  min_revision: int = 0, refresh: bool = False) -> Catalog:
    from holodori_asset_tools import catalog as upstream_catalog

    if not refreshable:
        return upstream_catalog.Catalog.load(catalog)
    try:
        cached = upstream_catalog.Catalog.load(catalog)
    except (FileNotFoundError, ValueError, TypeError, KeyError, AttributeError):
        cached = None
    if (cached is not None and not refresh and cached.revisionId >= min_revision
            and set(wanted) <= {entry.name for entry in cached.assetBundles}):
        return cached

    status.update("更新游戏资源索引……")
    updated = upstream_catalog.fetch()
    if cached is not None and updated.revisionId < cached.revisionId:
        updated = cached
    if updated.revisionId < min_revision:
        raise RuntimeError(f"资源索引版本 {updated.revisionId} 低于卡牌目录版本 {min_revision}")
    if updated is not cached:
        write_atomic(catalog, json_bytes(asdict(updated)))
    return updated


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


def _nonempty(path: Path) -> bool:
    return path.is_file() and path.stat().st_size > 0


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


def _cache_paths(cache_root: Path | None, catalog_path: Path | None) -> tuple[Path, Path]:
    cache_root = filesystem_path(cache_dir(cache_root)).resolve()
    cache_root.mkdir(parents=True, exist_ok=True)
    return cache_root, filesystem_path(catalog_path or cache_root / "octo_list.json").resolve()


def _download(cache_root: Path, catalog: Catalog, names: list[str]) -> dict[str, Path]:
    """Locate or fetch bundles by catalog identity and return the paths for this revision."""
    entries = {entry.name: entry for entry in catalog.assetBundles}
    paths = {}
    jobs = []
    for name in dict.fromkeys(names):
        validate_name(name)
        entry = entries[name]
        # Isolate revisions so a concurrent download cannot replace the file we are using.
        # When no content hash is available, the catalog revision also identifies the file.
        identity = (entry.size, entry.md5.lower() or (catalog.revisionId, entry.objectName, entry.url))
        version = hashlib.sha256(json_bytes(identity)).hexdigest()
        path = cache_root / "raw" / "assetbundles" / version / name
        paths[name] = path
        if not _nonempty(path):
            jobs.append((entry, path))
    if jobs:
        _fetch_bundles(jobs)
    missing = [name for name, path in paths.items() if not _nonempty(path)]
    if missing:
        raise RuntimeError("下载后仍缺少资源：" + ", ".join(missing))
    return paths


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
        cache_root, catalog_file = _cache_paths(cache_root, catalog_path)
        parsed = [(*model_id_from_input(asset_id), card_id) for asset_id, card_id in models]
        wanted = [f"live2d_mdl_{model_id}" for model_id, _, _ in parsed]
        catalog = _load_catalog(catalog_file, wanted, refreshable=catalog_path is None,
                                min_revision=catalog_revision)
        names = {entry.name for entry in catalog.assetBundles}
        selected = []
        for model_id, character, card_id in parsed:
            try:
                expressions, motions = _selected_assets(names, model_id, character, motion_level)
            except ValueError:
                continue
            thumbnail = select_thumbnail(names, card_id)
            selected += [f"live2d_mdl_{model_id}", *expressions, *motions, *([thumbnail] if thumbnail else [])]
        with status.scope(f"{len(models)} 个模型"):
            _download(cache_root, catalog, list(dict.fromkeys(selected)))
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
        _batch_entry(asset_id, output_name)
    if model_name is not None:
        validate_name(model_name)

    model_id, character = model_id_from_input(asset_id)
    bundle = f"live2d_mdl_{model_id}"
    card_id = card_info.get("card_id") if card_info is not None else asset_id
    destination = filesystem_path(output_dir(output_root)).resolve() / (output_name or f"live2d_{model_id}")
    owner = ((card_info or {}).get("export_id") or (card_info or {}).get("card_id")
             or (asset_id if card_model_id(asset_id) is not None else bundle))
    check_destination(destination, owner, force=force)
    cache_root, catalog_file = _cache_paths(cache_root, catalog_path)
    notes = []

    status.update("读取资源索引……")
    wanted = [bundle, *filter(None, [card_thumbnail_name(card_id)])]
    catalog = _load_catalog(catalog_file, wanted, refreshable=catalog_path is None,
                            min_revision=catalog_revision)
    names = {entry.name for entry in catalog.assetBundles}
    expressions, motions = _selected_assets(names, model_id, character, motion_level)
    thumbnail = select_thumbnail(names, card_id)
    if thumbnail is None and card_thumbnail_name(card_id) is not None:
        notes.append("未找到卡牌缩略图，未生成 icon.jpg")  # Outfit-only models never have one.
    thumbnails = [thumbnail] if thumbnail else []
    bundles = _download(cache_root, catalog, [bundle, *expressions, *motions, *thumbnails])

    destination.parent.mkdir(parents=True, exist_ok=True)
    with (tempfile.TemporaryDirectory(prefix="live2d-extract-", dir=cache_root) as temp,
          tempfile.TemporaryDirectory(prefix=".holodori-export-", dir=destination.parent) as stage_dir):
        extracted = Path(temp)
        staged = Path(stage_dir) / "model"
        to_extract = [bundle, *expressions, *thumbnails]
        for number, name in enumerate(to_extract, 1):
            status.update(f"提取资源 {number}/{len(to_extract)}")
            _extract_bundle(bundles[name], extracted)
        model_dir = extracted / bundle
        if not model_dir.is_dir() or not any(model_dir.glob("*.png")):
            raise RuntimeError(f"模型包提取失败：{bundle}")
        missing = [name for name in expressions if not _nonempty(extracted / name / f"{name}.json")]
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


def prepare_batch(batch_file: Path, *, make_zip: bool = False, **options: object) -> dict:
    """Process card/custom-folder pairs; report all line-level failures.

    With ``make_zip`` all successful folders go into one ZIP named after the batch file.
    """
    batch_file = filesystem_path(batch_file)
    entries = [(number, line.strip())
               for number, line in enumerate(batch_file.read_text(encoding="utf-8-sig").splitlines(), 1)
               if line.strip() and not line.strip().startswith("#")]
    if not entries:
        raise ValueError("批量文件没有可处理的记录")
    results = []
    used_names = set()
    for position, (line_number, line) in enumerate(entries, 1):
        fields = line.split(maxsplit=1)
        item: dict = {"line": line_number, **dict(zip(("card_id", "output_name"), fields, strict=False))}
        label = f"[{position}/{len(entries)}] 第 {line_number} 行 {fields[-1]}"
        with status.scope(label):
            try:
                if len(fields) != 2:
                    raise ValueError("每行应为：卡牌/模型ID 自定义保存文件夹名")
                card_id, output_name = fields
                _batch_entry(card_id, output_name)
                if output_name.casefold() in used_names:
                    raise ValueError(f"保存文件夹名重复：{output_name}")
                used_names.add(output_name.casefold())
                item.update(result=prepare(card_id, output_name=output_name, **options), status="ok")
            except Exception as error:
                item.update(status="error", error=str(error))
        results.append(item)
        report_item(label, item)
    summary = summarize(results)
    report_summary(summary)
    if make_zip:
        archive = bundle_exports(results, output_dir(options.get("output_root")), batch_file.stem,
                                 force=bool(options.get("force")))
        if archive is not None:
            summary["zip"] = str(archive)
    return summary


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    add = parser.add_argument
    add("--version", action="version", version=f"%(prog)s {__version__}")
    add("asset_id", nargs="?", help="卡牌名或角色名搜索词；也可直接输入卡牌/模型 ID")
    add("--lang", choices=("chs", "cht"), default="chs", help="搜索语言：简中/繁中")
    add("--character", help="按角色名或编号筛选搜索结果")
    add("--pack-character", metavar="角色名或编号", help="下载角色全部模型，生成角色名.zip")
    add("--refresh", action="store_true", help="刷新卡牌目录，或在 ID / 批量模式下刷新资源索引")
    add("--app-version", default=APP_VERSION, help="游戏客户端版本（默认 auto，过期时自动查询官方商店）")
    add("--batch", type=Path, help="批量清单：每行一个卡牌/模型 ID 和自定义保存文件夹名（允许空格）")
    add("-o", "--output-root", type=Path, help="输出根目录（默认当前目录/output）")
    add("--cache-root", type=Path, help="下载和查询缓存（默认系统的 holodori-l2d 用户缓存目录）")
    add("--catalog", type=Path, help="指定游戏资源索引文件")
    add("--experimental-motions", action="store_true",
        help="实验性：额外导出候选动作（由游戏动画近似重建，可能与游戏内不一致）")
    add("--motion-level", help="配合 --experimental-motions 选择候选动作等级，默认 lv05")
    # Motions used to be on by default; keep the old opt-out flag working as a no-op.
    add("--no-motions", dest="experimental_motions", action="store_false", help=argparse.SUPPRESS)
    add("--zip", action="store_true",
        help="额外生成 ZIP；一次下载多个模型时全部打包进同一个 ZIP（交互模式下也可按 Z 切换）")
    # ZIPs used to be on by default; keep the old opt-out flag working.
    add("--no-zip", dest="zip", action="store_false", help=argparse.SUPPRESS)
    add("--force", action="store_true", help="覆盖已有的生成文件")
    add("--json", action="store_true", help="结束后以 JSON 输出详细结果（ID / --batch / --pack-character）")
    return parser


def _report_single(result: dict) -> None:
    report_item("完成", {"status": "ok", "result": result})
    if "zip" in result:
        status.print(f"压缩包：{display_path(result['zip'])}")


def main() -> None:
    use_utf8_stdio()
    parser = _parser()
    args = parser.parse_args()
    if args.batch is not None and args.asset_id is not None:
        parser.error("--batch 与单项 ID 不能同时使用")
    if args.pack_character is not None and (args.batch is not None or args.asset_id is not None):
        parser.error("--pack-character 不能与搜索词或 --batch 同时使用")
    if args.motion_level is not None:
        if not args.experimental_motions:
            parser.error("--motion-level 需要配合 --experimental-motions 使用")
        if not MOTION_LEVEL.fullmatch(args.motion_level):
            parser.error("--motion-level 应为 lv05 这样的格式")
    options = dict(
        output_root=args.output_root,
        cache_root=args.cache_root,
        catalog_path=args.catalog,
        motion_level=(args.motion_level or "lv05") if args.experimental_motions else None,
        force=args.force,
        make_zip=args.zip,
    )
    try:
        direct_id = args.asset_id is not None and _is_id(args.asset_id)
        if args.refresh and args.catalog is None and (direct_id or args.batch is not None):
            _, catalog_file = _cache_paths(args.cache_root, None)
            _load_catalog(catalog_file, [], refreshable=True, refresh=True)
        if args.pack_character is not None:
            from . import search
            from .character_pack import download_character, resolve_character
            status.update("正在加载卡牌目录……")
            index = search.load_index(cache_dir(args.cache_root) / "master", language=args.lang,
                                      refresh=args.refresh, app_version=args.app_version)
            result = download_character(resolve_character(index, args.pack_character), index, **options)
        elif args.batch is not None:
            result = prepare_batch(args.batch, **options)
        elif direct_id:
            with status.scope(args.asset_id):
                result = prepare(args.asset_id, **options)
            if not args.json:
                _report_single(result)
        else:
            from .interactive import run
            result = run(args.asset_id, language=args.lang, character=args.character,
                         refresh=args.refresh, app_version=args.app_version, **options)
            if result and result.get("failed"):
                parser.exit(1)
            return
    except (KeyboardInterrupt, EOFError):
        status.print("\n已取消。")
        return
    except ModuleNotFoundError as error:
        if error.name not in {"holodori_asset_tools", "UnityPy", "PIL", "cricodecs", "fmod_toolkit", "pyfmodex"}:
            raise
        status.clear()
        parser.exit(1, f"缺少资源依赖 {error.name}，请按 README 的安装命令安装 [assets]。\n")
    except (ValueError, RuntimeError, OSError, httpx.HTTPError) as error:
        status.clear()
        parser.exit(1, f"错误：{error}\n")
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    if result.get("failed"):
        parser.exit(1)


if __name__ == "__main__":
    main()
