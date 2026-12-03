import json
import unicodedata
import zipfile
from pathlib import Path

import pytest

from holodori_l2d import character_pack, export, vtube
from holodori_l2d.util import without_windows_prefix


@pytest.fixture
def index():
    rows = [
        {"name": "卡牌甲", "card_id": "card-00001-5-uniq-0001-00", "character_id": "chr-00001",
         "character": "角色甲", "character_en": "Shirakami Fubuki", "model_id": "00001-uniq-0001-00", "resource_name": "live2d_mdl_00001-uniq-0001-00", "model_exists": True},
        {"name": "默认", "card_id": None, "character_id": "chr-00001",
         "character": "角色甲", "model_id": "00001-nrml-0001-00", "resource_name": "live2d_mdl_00001-nrml-0001-00", "model_exists": True},
        {"name": "卡牌乙", "card_id": "card-00002-5-uniq-0002-00", "character_id": "chr-00002",
         "character": "角色乙", "model_id": "00002-uniq-0002-00", "resource_name": "live2d_mdl_00002-uniq-0002-00", "model_exists": True},
    ]
    return {"cards": [rows[0], rows[2]], "models": rows, "master_version": "test", "catalog_revision": 99}


@pytest.fixture
def prepare(monkeypatch):
    calls = []

    def fake_prepare(asset_id, **options):
        calls.append((asset_id, options))
        folder = options["output_root"] / options["output_name"]
        folder.mkdir(parents=True, exist_ok=True)
        name = options["model_name"]
        (folder / (name + ".model3.json")).write_text(json.dumps({"FileReferences": {"Moc": name + ".moc3"}}))
        (folder / (name + ".moc3")).write_bytes(b"MOC3synthetic")
        if options["card_info"]["card_id"]:
            from PIL import Image
            Image.new("RGB", (8, 8)).save(folder / "icon.jpg")
        vtube.ensure_config(folder / (name + ".model3.json"))
        (folder / ".holodori-model.json").write_text(json.dumps(options["card_info"]))
        return {"output_dir": str(folder), "asset_id": asset_id.removeprefix("live2d_mdl_")}

    monkeypatch.setattr(export, "prepare", fake_prepare)
    monkeypatch.setattr(export, "prefetch", lambda models, **options: None)
    return calls


def test_pack_avoids_unrelated_zip_and_is_atomic(tmp_path, index, prepare, monkeypatch, capsys):
    for row in index["models"][:2]:
        row["character"] = "ぺこら"
    unrelated = tmp_path / unicodedata.normalize("NFD", "ぺこら.zip")
    unrelated.write_bytes(b"user archive")
    result = character_pack.download_character("chr-00001", index, output_root=tmp_path)
    assert unicodedata.normalize("NFC", Path(result["zip"]).name) == "ぺこら [chr-00001].zip"
    assert unrelated.read_bytes() == b"user archive"
    original = Path(result["zip"]).read_bytes()

    def fail(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(zipfile.ZipFile, "write", fail)
    assert Path(character_pack.download_character("chr-00001", index, output_root=tmp_path)["zip"]).samefile(result["zip"])
    assert "角色整包已存在，未覆盖" in capsys.readouterr().out
    with pytest.raises(OSError, match="disk full"):
        character_pack.download_character("chr-00001", index, output_root=tmp_path, force=True)
    assert Path(result["zip"]).read_bytes() == original
    assert not list(tmp_path.glob(".holodori-*.zip"))


def test_character_resolution_and_models_with_legacy_index(index):
    del index["models"]
    assert character_pack.resolve_character(index, "Ｓｈｉｒａｋａｍｉ") == "chr-00001"
    assert character_pack.resolve_character(index, "00002") == "chr-00002"
    with pytest.raises(ValueError, match="匹配到多个角色"):
        character_pack.resolve_character(index, "角色")
    with pytest.raises(ValueError, match="未找到有模型的角色"):
        character_pack.resolve_character(index, "missing")
    assert character_pack.character_models(index, "chr-00001") == index["cards"][:1]


def test_archive_collision_retry_does_not_reuse_same_name(tmp_path, index, prepare, monkeypatch):
    alias = tmp_path / "角色甲.zip"
    original = character_pack.write_zip
    attempts = []

    def write_zip(path, *args, **kwargs):
        reported = without_windows_prefix(path)
        attempts.append(reported)
        if reported == alias:
            return False
        return original(path, *args, **kwargs)

    monkeypatch.setattr(character_pack, "write_zip", write_zip)
    result = character_pack.download_character("chr-00001", index, output_root=tmp_path)
    assert attempts == [alias, Path(result["zip"])]
    assert attempts[0] != attempts[1]
