"""Search official localized card/character names and find Live2D model IDs."""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import unicodedata
from datetime import datetime, timezone
from pathlib import Path

from . import catalog, master
from .naming import card_model_id
from .util import cache_dir, filesystem_path, json_bytes, path_lock, status, use_utf8_stdio, write_atomic


SCHEMAS = {
    "Card": {1: "id", 2: "character_id", 3: "name_lang_id", 18: "asset_id", 23: "reward_costume_id"},
    "Costume": {1: "id", 3: "name_lang_id", 5: "asset_id"},
    "Character": {1: "id", 2: "name_lang_id", 4: "name_eng"},
    "Lang": {1: "id", 1000: "text"},
}
LANGUAGES = {"chs": "Chs", "cht": "Cht"}
SCHEMA_VERSION = 3  # 3 adds character_en
READABLE_SCHEMAS = {2, SCHEMA_VERSION}  # Usable offline when an automatic upgrade fails.
TABLES = ("Card", "Costume", "Character", "LangCard", "LangCharacter", "LangCostume")
QUERY_KEYS = ("name", "character", "character_en", "character_id")
CHARACTER_KEYS = ("character", "character_en", "character_id")


def downloadable(row: dict) -> bool:
    return bool(row.get("model_exists") and row.get("resource_name"))


def character_label(row: dict) -> str:
    return row.get("character") or row["character_id"]


def _by_id(rows: list[dict]) -> dict[str, dict]:
    return {row["id"]: row for row in rows}


def _character_names(tables: dict[str, list[dict]]) -> dict[str, tuple[str | None, str | None]]:
    """Map character IDs to (localized name falling back to English, English name)."""
    texts = {row["id"]: row.get("text") for row in tables["LangCharacter"]}
    return {row["id"]: (texts.get(row.get("name_lang_id")) or row.get("name_eng"), row.get("name_eng"))
            for row in tables["Character"]}


def join_cards(tables: dict[str, list[dict]], models: set[str]) -> list[dict]:
    costumes = _by_id(tables["Costume"])
    characters = _character_names(tables)
    names = {row["id"]: row.get("text") for row in tables["LangCard"]}
    results = []
    for card in tables["Card"]:
        if card.get("reward_costume_id"):
            model_id = costumes.get(card["reward_costume_id"], {}).get("asset_id") or None
            source = "reward_costume"
        else:
            model_id = card_model_id(card.get("asset_id", ""))
            source = "card_asset_convention"
        resource = f"live2d_mdl_{model_id}" if model_id else None
        character, english = characters.get(card.get("character_id", ""), (None, None))
        results.append({
            "name": names.get(card.get("name_lang_id")) or None,
            "character": character,
            "character_en": english,
            "character_id": card.get("character_id"),
            "card_id": card["id"],
            "model_id": model_id,
            "resource_name": resource,
            "model_exists": resource in models,
            "mapping_source": source,
        })
    return sorted(results, key=lambda row: row["card_id"])


def join_models(tables: dict[str, list[dict]], models: set[str], cards: list[dict]) -> list[dict]:
    """Include every catalog model, including costumes with no card record."""
    by_resource: dict[str | None, dict] = {}
    for row in cards:
        by_resource.setdefault(row["resource_name"], row)
    costumes = {row["asset_id"]: row for row in tables["Costume"] if row.get("asset_id")}
    characters = _character_names(tables)
    costume_names = {row["id"]: row.get("text") for row in tables["LangCostume"]}
    result = []
    for resource in sorted(models):
        if resource in by_resource:
            result.append(dict(by_resource[resource]))
            continue
        model_id = resource.removeprefix("live2d_mdl_")
        character_id = "chr-" + model_id.split("-", 1)[0]
        costume = costumes.get(model_id, {})
        character, english = characters.get(character_id, (None, None))
        result.append(_costume_model(resource, costume_names.get(costume.get("name_lang_id")), character, english))
    return result


def _costume_model(resource: str, name: str | None, character: str | None, english: str | None) -> dict:
    model_id = resource.removeprefix("live2d_mdl_")
    character_id = "chr-" + model_id.split("-", 1)[0]
    return {
        "name": name or model_id, "character": character or character_id, "character_en": english,
        "character_id": character_id, "card_id": None, "model_id": model_id,
        "resource_name": resource, "model_exists": True, "mapping_source": "catalog_costume",
    }


def _current_models(index: dict, snapshot: catalog.Catalog) -> dict:
    models = snapshot.models
    cards = [{**row, "model_exists": row.get("resource_name") in models} for row in index["cards"]]
    known_models = {row["resource_name"]: row for row in index.get("models", []) if row.get("resource_name")}
    cards_by_resource: dict[str, dict] = {}
    characters: dict[str | None, tuple[str | None, str | None]] = {}
    for row in [*cards, *known_models.values()]:
        if row.get("resource_name") in models:
            cards_by_resource.setdefault(row["resource_name"], row)
        if row.get("character"):
            characters.setdefault(row.get("character_id"), (row["character"], row.get("character_en")))

    current = []
    for resource in sorted(models):
        row = cards_by_resource.get(resource)
        if row is None:
            character_id = "chr-" + resource.removeprefix("live2d_mdl_").split("-", 1)[0]
            row = _costume_model(resource, None, *characters.get(character_id, (None, None)))
        current.append(row)
    return {**index, "cards": cards, "models": current, "catalog_revision": snapshot.revisionId}


def _index_path(root: Path, language: str, override: Path | None = None) -> Path:
    if override is None:
        return root / f"cards-{language}.json"
    key = hashlib.sha256(str(override.resolve()).encode("utf-8")).hexdigest()
    return root / f"cards-{language}-{key}.json"


def _valid_row(row: object, *, card: bool) -> bool:
    if not isinstance(row, dict):
        return False
    if not all(isinstance(row.get(key), str) and row[key] for key in ("name", "character_id")):
        return False
    if not all(key in row and (row[key] is None or isinstance(row[key], str))
               for key in ("card_id", "resource_name")):
        return False
    return (all(row.get(key) is None or isinstance(row[key], str) for key in ("character", "character_en"))
            and isinstance(row.get("model_exists"), bool)
            and bool(row["card_id"] if card else row["resource_name"]))


def _read_index(path: Path, language: str) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if (not isinstance(data, dict) or data.get("language") != language
            or type(data.get("schema_version")) is not int or data["schema_version"] not in READABLE_SCHEMAS
            or not isinstance(data.get("master_version"), str) or not isinstance(data.get("fetched_at"), str)
            or type(data.get("catalog_revision")) is not int or data["catalog_revision"] < 0):
        return {}
    cards, models = data.get("cards"), data.get("models", [])
    if (isinstance(cards, list) and all(_valid_row(row, card=True) for row in cards)
            and isinstance(models, list) and all(_valid_row(row, card=False) for row in models)):
        return data
    return {}


def cached_card(root: Path, card_id: str, language: str, override: Path | None = None) -> dict | None:
    """Resolve a card from master data already on disk, without a network request."""
    wanted = card_id.removeprefix("card-")
    for current in dict.fromkeys([language, *LANGUAGES]):
        scopes = (override, None) if override is not None else (None,)
        for scope in scopes:
            cached = _read_index(_index_path(root, current, scope), current)
            for row in cached.get("cards", []):
                if row["card_id"].removeprefix("card-") == wanted:
                    return row
    return None


def load_index(cache_root: Path, *, language: str = "chs", refresh: bool = False,
               app_version: str = master.APP_VERSION, catalog_path: Path | None = None) -> dict:
    if language not in LANGUAGES:
        raise ValueError("语言应为 chs 或 cht")
    cache_root = filesystem_path(cache_root)
    catalog_root = cache_root.parent if cache_root.name == "master" else cache_root
    catalog_file = filesystem_path(catalog_path) if catalog_path is not None else catalog_root / catalog.CATALOG_FILENAME
    path = _index_path(cache_root, language, catalog_file if catalog_path is not None else None)
    cached = {} if refresh else _read_index(path, language)
    if not refresh and not cached and catalog_path is not None:
        cached = _read_index(_index_path(cache_root, language), language)
    snapshot = catalog.Catalog.load(catalog_file) if catalog_path is not None else None
    if cached.get("schema_version") == SCHEMA_VERSION:
        if snapshot is None:
            snapshot = catalog.read_cached(catalog_file)
        return _current_models(cached, snapshot) if snapshot is not None else cached
    # Rebuild an old or damaged cache automatically; it is replaced only after success.
    try:
        if snapshot is None:
            snapshot = catalog.load_catalog(catalog_file, refresh=refresh)
        with path_lock(path):
            current = _read_index(path, language)
            if not refresh and current.get("schema_version") == SCHEMA_VERSION:
                return _current_models(current, snapshot) if snapshot.revisionId >= current["catalog_revision"] else current
            if current.get("catalog_revision", 0) > snapshot.revisionId:
                newer = catalog.read_cached(catalog_file)
                if newer is not None and newer.revisionId >= current["catalog_revision"]:
                    snapshot = newer
                else:
                    return current
            return _fetch_index(path, cache_root, language, app_version, snapshot)
    except Exception as error:
        if cached.get("schema_version") not in READABLE_SCHEMAS:
            raise
        print(f"卡牌目录升级失败，暂用旧缓存（部分搜索功能不可用）：{error}", file=sys.stderr)
        return _current_models(cached, snapshot) if snapshot is not None else cached


def _fetch_index(path: Path, cache_root: Path, language: str, app_version: str, snapshot: catalog.Catalog) -> dict:
    import httpx

    manifest = master.fetch_master(language, app_version, version_cache=cache_root / "app-version.txt")
    packs = {label: label + "_" + LANGUAGES[language] if label.startswith("Lang") else label
             for label in TABLES}
    missing = set(packs.values()) - manifest["packs"].keys()
    if missing:
        raise ValueError("官方主数据缺少所需表：" + ", ".join(sorted(missing)))
    with httpx.Client(http2=True, timeout=120, follow_redirects=True) as client:
        tables = {
            label: master.read_table(client, manifest["packs"][pack],
                                     SCHEMAS["Lang" if label.startswith("Lang") else label], cache_root)
            for label, pack in packs.items()
        }
    models = snapshot.models
    rows = join_cards(tables, models)
    if not any(row["name"] for row in rows):
        raise ValueError("卡牌名称表为空，未更新缓存")
    for row in rows:
        if row["name"] is None:
            row["name"] = row["card_id"]
    data = {
        "schema_version": SCHEMA_VERSION, "language": language,
        "master_version": manifest["version"], "catalog_revision": snapshot.revisionId,
        "fetched_at": datetime.now(timezone.utc).isoformat(), "cards": rows,
        "models": join_models(tables, models, rows),
    }
    write_atomic(path, json_bytes(data))
    return data


def normalize(text: str) -> str:
    return unicodedata.normalize("NFKC", text).casefold().strip()


def _matches(row: dict, text: str, keys: tuple[str, ...], *, exact: bool = False) -> bool:
    values = (normalize(row.get(key) or "") for key in keys)
    return any(text == value if exact else text in value for value in values)


def browse_rows(index: dict, character: str | None = None) -> list[dict]:
    """All cards plus no-card costume models, optionally filtered by character."""
    rows = index["cards"] + [row for row in index.get("models", []) if row["card_id"] is None]
    character = normalize(character or "")
    return [row for row in rows if _matches(row, character, CHARACTER_KEYS)] if character else rows


def search_cards(index: dict, query: str, character: str | None = None) -> list[dict]:
    query = normalize(query)
    if not query:
        raise ValueError("搜索词不能为空")
    results = [row for row in browse_rows(index, character) if _matches(row, query, QUERY_KEYS)]
    return sorted(results, key=lambda row: (
        not _matches(row, query, QUERY_KEYS, exact=True), row["card_id"] or row["resource_name"],
    ))


def main() -> None:
    use_utf8_stdio()
    parser = argparse.ArgumentParser(description="使用官方主数据按卡牌名或角色名搜索 Live2D 模型")
    parser.add_argument("query", help="卡牌名、角色名或编号，支持部分名称")
    parser.add_argument("--character", help="同名卡牌可按角色中文名或编号筛选")
    parser.add_argument("--lang", choices=LANGUAGES, default="chs", help="chs 简中（默认）/ cht 繁中")
    parser.add_argument("--refresh", action="store_true", help="从官方接口刷新主数据和资源索引")
    parser.add_argument("--app-version", default=master.APP_VERSION,
                        help="游戏客户端版本（默认 auto，过期时自动查询官方商店）")
    parser.add_argument("--cache-root", type=Path, help="查询缓存目录（默认用户缓存目录下的 master）")
    parser.add_argument("--catalog", type=Path, help="指定游戏资源索引文件")
    args = parser.parse_args()
    try:
        if not normalize(args.query):
            raise ValueError("搜索词不能为空")  # Fail before any network access.
        cache_root = args.cache_root if args.cache_root is not None else cache_dir() / "master"
        with status.scope(""):
            index = load_index(cache_root, language=args.lang, refresh=args.refresh, app_version=args.app_version,
                               catalog_path=args.catalog)
        results = search_cards(index, args.query, args.character)
    except ImportError:
        parser.exit(1, "缺少查询依赖，请按 README 的安装命令重新安装 holodori-l2d。\n")
    except Exception as error:
        parser.exit(1, f"查询失败：{error}\n")
    print(json.dumps({
        "language": index["language"], "master_version": index["master_version"],
        "catalog_revision": index["catalog_revision"], "fetched_at": index["fetched_at"],
        "total": len(results), "results": results,
    }, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
