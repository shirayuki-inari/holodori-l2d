import json
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from holodori_l2d import catalog, search, util


@pytest.fixture
def tables():
    return {
        "Card": [
            {"id": "card-a", "character_id": "chr-00001", "name_lang_id": "name-a",
             "asset_id": "00001-5-uniq-0001-00", "reward_costume_id": "costume-a"},
            {"id": "card-b", "character_id": "chr-00002", "name_lang_id": "name-b",
             "asset_id": "00002-3-nrml-0002-00"},
            {"id": "card-c", "character_id": "chr-00001", "name_lang_id": "name-c",
             "asset_id": "00001-5-uniq-0003-00", "reward_costume_id": "costume-missing"},
            {"id": "card-d", "character_id": "chr-00001", "name_lang_id": "name-d",
             "asset_id": "00001-3-nrml-0099-00"},
        ],
        "Costume": [{"id": "costume-a", "asset_id": "00001-uniq-0123-00"}],
        "Character": [{"id": "chr-00001", "name_lang_id": "chr-name-a", "name_eng": "Alpha Idol"},
                      {"id": "chr-00002", "name_lang_id": "chr-name-b"}],
        "LangCard": [{"id": "name-a", "text": "共享的卡名"}, {"id": "name-b", "text": "共享的卡名"},
                     {"id": "name-c", "text": "特別なＣａｒｄ"}, {"id": "name-d", "text": "候选卡牌"}],
        "LangCharacter": [{"id": "chr-name-a", "text": "角色甲"}, {"id": "chr-name-b", "text": "角色乙"}],
        "LangCostume": [],
    }


def test_mapping_uses_costume_and_preserves_missing_models(tables):
    tables["Costume"].extend([{"id": "pending"}, {"id": "empty", "asset_id": ""}])
    resources = {"live2d_mdl_00001-uniq-0123-00", "live2d_mdl_00002-nrml-0002-00", "live2d_mdl_00001-nrml-0124-00"}
    rows = search.join_cards(tables, resources)
    assert rows[0]["model_id"] == "00001-uniq-0123-00"  # Actual relation beats card filename.
    assert rows[0]["mapping_source"] == "reward_costume"
    assert rows[0]["model_exists"] is True
    assert rows[1]["model_id"] == "00002-nrml-0002-00"
    assert rows[1]["mapping_source"] == "card_asset_convention"
    assert rows[1]["model_exists"] is True
    assert rows[2]["model_id"] is None  # A broken explicit reference is not guessed away.
    assert rows[2]["model_exists"] is False
    assert rows[3]["model_id"] == "00001-nrml-0099-00"
    assert rows[3]["model_exists"] is False
    assert {row["resource_name"] for row in search.join_models(tables, resources, rows)} == resources


def test_search_keeps_duplicates_filters_and_normalizes(tables):
    index = {"cards": search.join_cards(tables, set())}
    assert len(search.search_cards(index, "共享")) == 2
    assert search.search_cards(index, "共享", "00002")[0]["card_id"] == "card-b"
    assert search.search_cards(index, "共享", "角色甲")[0]["card_id"] == "card-a"
    assert search.search_cards(index, "card")[0]["card_id"] == "card-c"
    assert [r["card_id"] for r in search.search_cards(index, "角色甲")] == ["card-a", "card-c", "card-d"]
    assert len(search.search_cards(index, "角色")) == 4
    assert search.search_cards(index, "００００２")[0]["card_id"] == "card-b"
    assert search.search_cards(index, "角色甲", "00002") == []
    # Matching both the card name and the character must not duplicate a result.
    index["cards"][0]["name"] = "角色甲的卡牌"
    assert len(search.search_cards(index, "角色甲")) == 3
    assert search.search_cards(index, "不存在") == []
    with pytest.raises(ValueError, match="不能为空"):
        search.search_cards(index, "  ")


def test_refresh_replaces_invalid_cache_and_keeps_cards_missing_translation(tmp_path, monkeypatch, tables):
    path = tmp_path / "cards-chs.json"
    path.write_text("[]", encoding="utf-8")
    tables["LangCard"].pop()
    packs = {name: name.removesuffix("_Chs") for name in (
        "Card", "Costume", "Character", "LangCard_Chs", "LangCharacter_Chs", "LangCostume_Chs",
    )}
    monkeypatch.setattr(search.master, "fetch_master",
                        lambda *args, **kwargs: {"version": "test", "packs": packs})
    monkeypatch.setattr(search.master, "read_table", lambda client, table, *args: tables[table])
    (tmp_path / catalog.CATALOG_FILENAME).write_text(json.dumps({
        "revisionId": 4, "assetBundles": [{"name": "live2d_mdl_00001-nrml-0099-00"}],
    }), encoding="utf-8")

    index = search.load_index(tmp_path)
    assert index["catalog_revision"] == 4
    assert index["cards"][-1]["name"] == "card-d"
    assert index["models"][-1]["card_id"] == "card-d"
    assert search.load_index(tmp_path) == index


def test_search_and_download_use_shared_user_cache(tmp_path, monkeypatch, capsys):
    user_cache = tmp_path / "user-cache"

    def user_cache_path(name, *, appauthor):
        assert name == "holodori-l2d" and appauthor is False
        return user_cache

    def store_index(directory, version):
        directory.mkdir(parents=True)
        index = {
            "language": "chs", "schema_version": search.SCHEMA_VERSION,
            "master_version": version, "catalog_revision": 42, "fetched_at": "today", "cards": [],
        }
        (directory / "cards-chs.json").write_text(json.dumps(index), encoding="utf-8")

    monkeypatch.setattr(util, "user_cache_path", user_cache_path)
    monkeypatch.setattr(search, "_fetch_index", lambda *args: pytest.fail("Expected an offline cache hit"))
    monkeypatch.setattr(search.sys, "argv", ["holodori-l2d-search", "synthetic"])
    store_index(user_cache / "master", "shared")
    for name in ("first", "second"):
        workspace = tmp_path / name
        workspace.mkdir()
        monkeypatch.chdir(workspace)
        cache_root, catalog_file = catalog.cache_paths(None)
        assert util.without_windows_prefix(cache_root) == user_cache.resolve()
        assert catalog_file == cache_root / "octo_list.json"
        search.main()
        assert json.loads(capsys.readouterr().out)["master_version"] == "shared"

    legacy = workspace / "input" / ".holodori_assets"
    store_index(legacy / "master", "legacy")
    assert util.cache_dir(legacy) == legacy
    search.sys.argv.extend(["--cache-root", str(legacy / "master")])
    search.main()
    assert json.loads(capsys.readouterr().out)["master_version"] == "legacy"


def test_current_catalog_updates_cached_card_availability_offline(tmp_path, monkeypatch, tables):
    card_model = "live2d_mdl_00001-uniq-0123-00"
    new_costume = "live2d_mdl_00001-nrml-0333-00"
    rows = search.join_cards(tables, {card_model})
    master_root = tmp_path / "master"
    master_root.mkdir()
    path = master_root / "cards-chs.json"
    cached = {"schema_version": search.SCHEMA_VERSION, "language": "chs", "catalog_revision": 3,
              "master_version": "fixture", "fetched_at": "today", "cards": rows, "models": [rows[0]]}
    path.write_text(json.dumps(cached), encoding="utf-8")
    filename = tmp_path / catalog.CATALOG_FILENAME
    filename.write_text(json.dumps({
        "revisionId": 4, "assetBundles": [{"name": new_costume}],
    }), encoding="utf-8")
    monkeypatch.setattr(catalog, "_fetch", lambda: pytest.fail("Expected a shared catalog cache hit"))
    monkeypatch.setattr(search, "_fetch_index", lambda *args: pytest.fail("Expected cached master data"))

    index = search.load_index(master_root)
    assert index["catalog_revision"] == 4
    assert not index["cards"][0]["model_exists"]
    assert [row["resource_name"] for row in index["models"]] == [new_costume]
    assert index["models"][0]["character"] == rows[0]["character"]

    custom = tmp_path / "custom.json"
    custom.write_text(json.dumps({"revisionId": 3, "assetBundles": [{"name": card_model}]}), encoding="utf-8")
    assert search.load_index(master_root, catalog_path=custom)["cards"][0]["model_exists"]
    assert json.loads(path.read_text(encoding="utf-8")) == cached


def test_override_refresh_does_not_replace_default_card_index(tmp_path, monkeypatch):
    default = tmp_path / "cards-chs.json"
    original = {"schema_version": 3, "language": "chs", "catalog_revision": 120,
                "master_version": "fixture", "fetched_at": "today", "cards": []}
    default.write_text(json.dumps(original), encoding="utf-8")
    override = tmp_path / "custom.json"
    override.write_text(json.dumps({"revisionId": 1, "assetBundles": []}), encoding="utf-8")

    def refresh(path, _cache_root, _language, _app_version, snapshot):
        data = {**original, "catalog_revision": snapshot.revisionId}
        util.write_atomic(path, util.json_bytes(data))
        return data

    monkeypatch.setattr(search, "_fetch_index", refresh)
    assert search.load_index(tmp_path, catalog_path=override, refresh=True)["catalog_revision"] == 1
    (tmp_path / catalog.CATALOG_FILENAME).mkdir()  # An unreadable implicit catalog still permits offline search.
    assert search.load_index(tmp_path)["catalog_revision"] == 120
    assert json.loads(default.read_text(encoding="utf-8")) == original


def test_delayed_refresh_keeps_index_with_newer_catalog_revision(tmp_path, monkeypatch):
    started, release = threading.Event(), threading.Event()

    def load_catalog(*args, **kwargs):
        if threading.current_thread() is threading.main_thread():
            return catalog.Catalog(2)
        started.set()
        assert release.wait(5)
        return catalog.Catalog(1)

    def fetch_index(path, _root, language, _version, snapshot):
        data = {"schema_version": 3, "language": language, "catalog_revision": snapshot.revisionId,
                "master_version": "fixture", "fetched_at": "today", "cards": [], "models": []}
        util.write_atomic(path, util.json_bytes(data))
        return data

    monkeypatch.setattr(catalog, "load_catalog", load_catalog)
    monkeypatch.setattr(search, "_fetch_index", fetch_index)
    with ThreadPoolExecutor(max_workers=1) as pool:
        delayed = pool.submit(search.load_index, tmp_path, refresh=True)
        try:
            assert started.wait(5)
            newer = search.load_index(tmp_path, refresh=True)
        finally:
            release.set()
        assert delayed.result() == newer
    assert newer["catalog_revision"] == 2
    assert json.loads((tmp_path / "cards-chs.json").read_text(encoding="utf-8")) == newer
