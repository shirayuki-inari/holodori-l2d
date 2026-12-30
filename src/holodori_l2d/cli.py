"""搜索卡牌，光标多选并下载 Live2D 模型；也支持 ID 和批量文件。"""

from __future__ import annotations

import argparse
import json
import sys
from contextlib import nullcontext, redirect_stdout
from pathlib import Path

import httpx

from . import __version__, catalog
from .export import MOTION_LEVEL, bundle_exports, prepare
from .export import prefetch as prefetch
from .export import zip_exports as zip_exports
from .master import APP_VERSION
from .naming import model_id_from_input, validate_name
from .util import (cache_dir, display_path, filename_key, filesystem_path, output_dir, report_item, report_summary,
                   status, summarize, use_utf8_stdio, without_windows_prefix)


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


def prepare_batch(batch_file: Path, *, make_zip: bool = False, output_root: Path | None = None,
                  cache_root: Path | None = None, catalog_path: Path | None = None,
                  catalog_revision: int = 0, language: str = "chs", motion_level: str | None = None,
                  force: bool = False, model_name: str | None = None, card_info: dict | None = None) -> dict:
    """Process card/custom-folder pairs; report all line-level failures.

    With ``make_zip`` all successful folders go into one ZIP named after the batch file.
    """
    batch_file = filesystem_path(batch_file)
    if make_zip:
        validate_name(batch_file.stem)
    entries = [(number, line.strip())
               for number, line in enumerate(batch_file.read_text(encoding="utf-8-sig").splitlines(), 1)
               if line.strip() and not line.strip().startswith("#")]
    if not entries:
        raise ValueError("批量文件没有可处理的记录")
    results = []
    used_names = set()
    for line_number, line in entries:
        fields = line.split(maxsplit=1)
        item: dict = {"line": line_number, **dict(zip(("card_id", "output_name"), fields, strict=False))}
        try:
            if len(fields) != 2:
                raise ValueError("每行应为：卡牌/模型ID 自定义保存文件夹名")
            card_id, output_name = fields
            _batch_entry(card_id, output_name)
            key = filename_key(output_name)
            if key in used_names:
                raise ValueError(f"保存文件夹名重复：{output_name}")
            used_names.add(key)
        except ValueError as error:
            item.update(status="error", error=str(error))
        results.append(item)

    if card_info is None:
        prefetch([(item["card_id"], item["card_id"]) for item in results if "error" not in item],
                 cache_root=cache_root, catalog_path=catalog_path, motion_level=motion_level,
                 catalog_revision=catalog_revision, language=language)
    for position, item in enumerate(results, 1):
        line_number = item["line"]
        label = f"[{position}/{len(results)}] 第 {line_number} 行 {item.get('output_name', item['card_id'])}"
        if "error" not in item:
            with status.scope(label):
                try:
                    result = prepare(item["card_id"], output_name=item["output_name"], model_name=model_name,
                                     card_info=card_info, output_root=output_root, cache_root=cache_root,
                                     catalog_path=catalog_path, catalog_revision=catalog_revision, language=language,
                                     motion_level=motion_level, force=force)
                    item.update(result=result, status="ok")
                except Exception as error:
                    item.update(status="error", error=str(error))
        report_item(label, item)
    summary = summarize(results)
    report_summary(summary)
    if make_zip:
        archive = bundle_exports(results, output_dir(output_root), batch_file.stem, force=force, single_folder_name=False)
        if archive is not None:
            summary["zip"] = str(without_windows_prefix(archive))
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
    add("--app-version", help="游戏客户端版本（默认 auto，过期时自动查询官方商店）")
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
    direct_id = args.asset_id is not None and _is_id(args.asset_id)
    scripted = direct_id or args.batch is not None or args.pack_character is not None
    if args.json and not scripted:
        parser.error("--json 仅适用于卡牌/模型 ID、--batch 或 --pack-character")
    if args.character is not None and scripted:
        parser.error("--character 仅适用于交互搜索")
    if args.app_version is not None and (direct_id or args.batch is not None):
        parser.error("--app-version 仅适用于交互搜索或 --pack-character")
    app_version = args.app_version if args.app_version is not None else APP_VERSION
    with redirect_stdout(sys.stderr) if args.json and scripted else nullcontext():
        try:
            if args.refresh and args.catalog is None and (direct_id or args.batch is not None):
                _, catalog_file = catalog.cache_paths(args.cache_root)
                catalog.load_catalog(catalog_file, refresh=True)
            if args.pack_character is not None:
                from . import search
                from .character_pack import download_character, resolve_character
                status.update("正在加载卡牌目录……")
                index = search.load_index(cache_dir(args.cache_root) / "master", language=args.lang,
                                          refresh=args.refresh, app_version=app_version, catalog_path=args.catalog)
                result = download_character(resolve_character(index, args.pack_character), index, **options)
            elif args.batch is not None:
                result = prepare_batch(args.batch, language=args.lang, **options)
            elif direct_id:
                with status.scope(args.asset_id):
                    result = prepare(args.asset_id, language=args.lang, **options)
                if not args.json:
                    _report_single(result)
            else:
                from .interactive import run
                interactive_result = run(args.asset_id, language=args.lang, character=args.character,
                                         refresh=args.refresh, app_version=app_version, **options)
                if interactive_result and interactive_result.get("failed"):
                    parser.exit(1)
                return
        except (KeyboardInterrupt, EOFError):
            status.print("\n已取消。")
            if scripted:
                parser.exit(130)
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
