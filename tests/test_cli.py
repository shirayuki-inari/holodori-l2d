import builtins
import hashlib
import json
import sys
import threading
import types
import zipfile
from pathlib import Path

import pytest

from holodori_l2d import assets, catalog, cli, export
from holodori_l2d.catalog import Catalog as AssetCatalog
from holodori_l2d.catalog import Entry as AssetEntry
from holodori_l2d.naming import export_owner
from holodori_l2d.rebuild import _motion_json
from holodori_l2d.util import filesystem_path


@pytest.fixture
def asset_tools(monkeypatch):
    package = types.ModuleType("holodori_asset_tools")
    package.crypto = types.SimpleNamespace(decrypt=lambda data, name: data.upper())
    monkeypatch.setitem(sys.modules, "holodori_asset_tools", package)
    monkeypatch.setattr(export.importlib.util, "find_spec", lambda name: object())
    return package


@pytest.mark.parametrize("motion", [False, True], ids=["extract", "motion"])
def test_unitypy_loads_before_upstream_extractor(tmp_path, monkeypatch, asset_tools, motion):
    config = types.SimpleNamespace(FALLBACK_UNITY_VERSION="previous")
    monkeypatch.setitem(sys.modules, "UnityPy", types.SimpleNamespace(
        config=config, load=lambda _data: types.SimpleNamespace(objects=[]),
    ))

    class AssetBundle:
        def __init__(self, source, name):
            assert source.name == name

        def load(self):
            config.FALLBACK_UNITY_VERSION = "upstream fallback"
            return types.SimpleNamespace(objects=[types.SimpleNamespace(
                type=types.SimpleNamespace(name="TextAsset"),
                read=lambda: types.SimpleNamespace(m_Name="example.txt", m_Script="synthetic"),
            )])

    extractor = "holodori_asset_tools.entrypoint.extract"
    monkeypatch.setitem(sys.modules, extractor, types.SimpleNamespace(
        AssetBundle=AssetBundle, UNITY_VERSION="upstream fallback",
    ))
    observed = []
    original_import = builtins.__import__

    def track_import(name, *args, **kwargs):
        if name in ("UnityPy", extractor):
            observed.append(name)
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", track_import)
    source = tmp_path / "bundle"
    source.write_bytes(b"synthetic")
    if motion:
        with pytest.raises(ValueError, match="缺少 AnimationClip"):
            _motion_json(source)
    else:
        extracted = tmp_path / "extracted"
        assets.extract_bundle(source, extracted)
        assert (extracted / "bundle" / "example.txt").read_bytes() == b"synthetic"
    assert observed == ["UnityPy", extractor]
    assert config.FALLBACK_UNITY_VERSION == "previous"


def test_extract_objects_rejects_invalid_file_names(tmp_path):
    obj = types.SimpleNamespace(type=types.SimpleNamespace(name="TextAsset"),
                                read=lambda: types.SimpleNamespace(m_Name="invalid:name", m_Script="fixture"))
    with pytest.raises(ValueError, match="无效或不安全"):
        assets._extract_objects([obj], tmp_path.resolve())
    assert not list(tmp_path.iterdir())


def test_extract_objects_preserves_dotted_names_and_reports_collisions(tmp_path):
    def mono(name, payload):
        return types.SimpleNamespace(
            type=types.SimpleNamespace(name="MonoBehaviour"), path_id=1,
            read=lambda: types.SimpleNamespace(m_Name=name), read_typetree=lambda: {"value": payload},
        )

    assets._extract_objects([mono("model.v1", 1), mono("model.v2", 2), mono("other.json", 3)], tmp_path)
    assert {path.name: json.loads(path.read_text())["value"] for path in tmp_path.iterdir()} == {
        "model.v1.json": 1, "model.v2.json": 2, "other.json": 3,
    }
    with pytest.raises(ValueError, match="文件名冲突"):
        assets._extract_objects([mono("Model.v1", 4)], tmp_path)
    assert json.loads((tmp_path / "model.v1.json").read_text())["value"] == 1


@pytest.mark.parametrize("long_paths", [False, True], ids=["regular-paths", "long-paths"])
def test_prepare_offline_with_synthetic_assets(tmp_path, monkeypatch, asset_tools, long_paths):
    card_id, folder_name, title = "04016-5-uniq-0079-00", "中文卡牌♡（角色）", "中文卡牌♡"
    model_name = "live2d_mdl_04016-uniq-0079-00"
    expression_name = "live2d_exp_smile-01_04016_000"
    thumbnail_name = "img_card_live_thumb_04016-5-uniq-0079-00"
    selected = [model_name, expression_name, thumbnail_name]
    cache = tmp_path / "cache"
    output = tmp_path / "output"
    if long_paths:
        folder_name, title = "f" * 120, "m" * 120
        cache = cache / ("a" * 120) / ("b" * 120)
        output = output / ("r" * 110) / ("s" * 40)
    native_cache = filesystem_path(cache)
    native_cache.mkdir(parents=True)
    (native_cache / "octo_list.json").write_text(
        json.dumps({"assetBundles": [{"name": name} for name in selected]}), encoding="utf-8")

    def fake_fetch(jobs):
        assert sorted(entry.name for entry, _ in jobs) == sorted(selected)
        for _, path in jobs:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"synthetic bundle")
        return {path: hashlib.sha256(b"synthetic bundle").hexdigest() for _, path in jobs}

    def fake_extract(source, destination):
        folder = destination / source.name
        folder.mkdir(parents=True)
        if source.name == model_name:
            (folder / "model.json").write_text(
                json.dumps({"m_Name": "04016_004", "_bytes": list(b"MOC3synthetic")}), encoding="utf-8")
            (folder / "texture.png").write_bytes(b"synthetic PNG bytes")
        elif source.name == thumbnail_name:
            from PIL import Image
            Image.new("RGBA", (8, 8), (255, 0, 0, 255)).save(folder / (source.name + ".png"))
        else:
            (folder / f"{source.name}.json").write_text(json.dumps({
                "Type": "Live2D Expression", "FadeInTime": 0.2, "FadeOutTime": 0.3,
                "Parameters": [{"Id": "ParamAngleX", "Value": 0.5, "Blend": 1}],
            }), encoding="utf-8")

    monkeypatch.setattr(assets, "_fetch_bundles", fake_fetch)
    monkeypatch.setattr(assets, "extract_bundle", fake_extract)
    options = dict(output_name=folder_name, model_name=title, output_root=output, cache_root=cache)

    def fail_icon(*args, **kwargs):
        raise OSError("cannot convert icon")

    with monkeypatch.context() as patch:
        patch.setattr(export, "save_icon", fail_icon)
        with pytest.raises(OSError, match="cannot convert icon"):
            cli.prepare(card_id, **options)
        assert not list(filesystem_path(output).iterdir())

    result = cli.prepare(card_id, **options, make_zip=True)
    if long_paths:
        assert len(result["model"]) > 260
        assert len(result["zip"]) > 260
        assert not result["model"].startswith("\\\\?\\")
    out = filesystem_path(Path(result["output_dir"]))
    assert out.name == folder_name
    model = json.loads(filesystem_path(Path(result["model"])).read_text(encoding="utf-8"))
    assert model["FileReferences"]["Textures"] == [f"{title}.4096/texture.png"]
    assert (out / f"{title}.4096/texture.png").read_bytes() == b"synthetic PNG bytes"
    assert (out / model["FileReferences"]["Moc"]).read_bytes() == b"MOC3synthetic"
    assert result["expressions"] == 1 and result["motions"] == 0
    assert export_owner(out) == card_id
    customized = filesystem_path(Path(result["vtube"]))
    vtube = json.loads(customized.read_text(encoding="utf-8"))
    assert vtube["FileReferences"]["Icon"] == "icon.jpg" and (out / "icon.jpg").is_file()
    info = json.loads((out / ".holodori-model.json").read_text(encoding="utf-8"))
    assert info["asset_id"] == "04016-uniq-0079-00"
    assert info["export_id"] == card_id
    assert f"{title}.model3.json" in info["files"]
    assert f"{title}.vtube.json" not in info["files"]  # User settings are never cleaned up.
    with zipfile.ZipFile(filesystem_path(Path(result["zip"]))) as archive:
        assert f"{folder_name}/{title}.model3.json" in archive.namelist()
        assert archive.read(f"{folder_name}/{title}.4096/texture.png") == b"synthetic PNG bytes"

    customized.write_text("custom settings", encoding="utf-8")
    before = {path: path.read_bytes() for path in out.rglob("*") if path.is_file()}
    with monkeypatch.context() as patch:
        patch.setattr(export, "save_icon", fail_icon)
        with pytest.raises(OSError, match="cannot convert icon"):
            cli.prepare(card_id, **options, force=True)
    assert {path: path.read_bytes() for path in out.rglob("*") if path.is_file()} == before
    cli.prepare(card_id, **options, card_info={"card_id": "card-" + card_id}, force=True)
    assert customized.read_text(encoding="utf-8") == "custom settings"


def test_remove_stale_only_deletes_previously_generated_files(tmp_path):
    folder = tmp_path / "model"
    (folder / "motions").mkdir(parents=True)
    (folder / "motions" / "old.motion3.json").write_text("{}")
    (folder / "model.moc3").write_bytes(b"MOC3")
    (folder / "user-notes.txt").write_text("keep")
    (folder / "model.vtube.json").write_text("{}")
    (folder / "icon.jpg").write_bytes(b"previous icon")
    (tmp_path / "outside.txt").write_text("keep")
    (folder / ".holodori-model.json").write_text(json.dumps({"files": [
        "model.moc3", "motions/old.motion3.json", "../outside.txt"]}))
    staged = tmp_path / "temp" / "model"
    staged.mkdir(parents=True)
    model = staged / "model.model3.json"
    model.write_text("{}", encoding="utf-8")
    (staged / "model.moc3").write_bytes(b"MOC3")
    record = folder / ".holodori-model.json"
    data = json.loads(record.read_text(encoding="utf-8"))
    record.write_text(json.dumps({**data, "export_id": "card-x",
                                  "files": [*data["files"], 7, "\0invalid", "model.vtube.json", "icon.jpg"]}), encoding="utf-8")
    _, removed = export.publish_export(staged, folder, [model.name, "model.moc3"], model,
                                       {"export_id": "card-x", "files": [model.name, "model.moc3"]},
                                       force=False)
    assert removed == ["motions/old.motion3.json"]
    assert not (folder / "motions").exists()  # Emptied generated folders are removed too.
    assert (folder / "model.moc3").exists() and (folder / "user-notes.txt").exists()
    assert (folder / "model.vtube.json").exists() and (tmp_path / "outside.txt").exists()
    assert (folder / "icon.jpg").read_bytes() == b"previous icon"
    # Exports from older versions carry no file list, so nothing is removed.
    record.write_text(json.dumps({"card_id": "card-x"}), encoding="utf-8")
    assert export._stale_files(folder, []) == []
    record.write_text(json.dumps({"files": "model.moc3"}), encoding="utf-8")
    assert export._stale_files(folder, []) == []


def test_fetch_bundles_retries_transient_responses_and_checks_integrity(tmp_path, monkeypatch, asset_tools):
    import httpx

    data = b"data"
    responses = {
        "transient": [(503, b""), (200, data)],
        "short": [(200, b"cut"), (200, data)],
        "changed": [(200, b"junk"), (200, data)],
        "decrypted": [(200, data)],
        "bad": [(200, b"junk")] * 3,
        "absent": [(404, b"")],
    }

    def handler(request):
        code, content = responses[request.url.path.lstrip("/")].pop(0)
        return httpx.Response(code, content=content)

    real_client = httpx.Client
    monkeypatch.setattr(assets.httpx, "Client", lambda **kw: real_client(transport=httpx.MockTransport(handler)))
    jobs = {}
    for name in responses:
        expected = data.upper() if name == "decrypted" else data
        md5 = hashlib.md5(expected, usedforsecurity=False).hexdigest()
        jobs[name] = (AssetEntry(name, url=f"https://cdn.test/{name}", size=len(data), md5=md5), tmp_path / name)

    assets._fetch_bundles([jobs[name] for name in ("transient", "short", "changed", "decrypted")], workers=2)
    for name in ("transient", "short", "changed", "decrypted"):
        assert not responses[name]
        assert (tmp_path / name).read_bytes() == b"DATA"

    for name, reason in (("bad", "MD5"), ("absent", "404")):
        with pytest.raises(RuntimeError, match=reason):
            assets._fetch_bundles([jobs[name]])
        assert not responses[name]
        assert not (tmp_path / name).exists()


def test_cdn_disconnect_retries_only_interrupted_download(tmp_path, monkeypatch, asset_tools):
    import httpx

    chunk = b"A" * (64 * 1024)
    payload = chunk + b"DONE"
    requests = []

    class InterruptedStream(httpx.SyncByteStream):
        def __iter__(self):
            yield chunk
            raise httpx.RemoteProtocolError("Server disconnected")

    def handler(request):
        name = request.url.path.lstrip("/")
        requests.append(name)
        if name == "interrupted" and requests.count(name) == 1:
            return httpx.Response(200, stream=InterruptedStream())
        return httpx.Response(200, content=payload)

    real_client = httpx.Client

    def client(**options):
        assert options["http2"] is False
        return real_client(**options, transport=httpx.MockTransport(handler))

    monkeypatch.setattr(assets.httpx, "Client", client)
    names = ("interrupted", "other")
    jobs = [(AssetEntry(name, url=f"https://cdn.test/{name}", size=len(payload)), tmp_path / name)
            for name in names]
    assets._fetch_bundles(jobs, workers=2)
    assert sorted(requests) == ["interrupted", "interrupted", "other"]
    assert {file.name: file.read_bytes() for file in tmp_path.iterdir()} == dict.fromkeys(names, payload)


def test_cancelled_download_does_not_publish_partial_bundle(tmp_path, monkeypatch, asset_tools):
    import httpx

    receiving = threading.Event()
    release = threading.Event()
    chunk = b"A" * (64 * 1024)

    class BlockedStream(httpx.SyncByteStream):
        def __iter__(self):
            yield chunk
            receiving.set()
            assert release.wait(5)
            yield b"END"

    class Client(httpx.Client):
        def close(self):
            closed.append(True)
            release.set()
            super().close()
            raise RuntimeError("proxy closed the connection")

    closed = []
    def interrupt(*_args, **_kwargs):
        assert receiving.wait(5)
        raise KeyboardInterrupt

    transport = httpx.MockTransport(lambda _request: httpx.Response(200, stream=BlockedStream()))
    monkeypatch.setattr(assets.httpx, "Client", lambda **options: Client(transport=transport, **options))
    monkeypatch.setattr(assets, "wait", interrupt)
    entry = AssetEntry("bundle", url="https://cdn.test/bundle", size=len(chunk) + 3)
    with pytest.raises(KeyboardInterrupt):
        assets._fetch_bundles([(entry, tmp_path / "bundle")])
    assert not list(tmp_path.iterdir())
    assert closed == [True]


def test_large_bundle_streams_to_cache_and_does_not_retry_disk_errors(tmp_path, monkeypatch, asset_tools):
    import httpx

    payload = b"encrypted" + b"x" * (256 * 1024)
    expected = b"ENCRYPTED" + payload[len(b"encrypted"):]
    digest = hashlib.md5(expected, usedforsecurity=False).hexdigest()
    entry = AssetEntry("bundle", url="https://cdn.test/bundle", size=len(payload), md5=digest)
    downloads = []
    decoded_chunk_sizes = []

    def handler(request):
        downloads.append(request)
        return httpx.Response(200, content=payload)

    def decrypt(data, name):
        decoded_chunk_sizes.append(len(data))
        return b"ENCRYPTED" + data[len(b"encrypted"):]

    real_client = httpx.Client
    monkeypatch.setattr(assets.httpx, "Client", lambda **kw: real_client(transport=httpx.MockTransport(handler)))
    monkeypatch.setattr(asset_tools.crypto, "decrypt", decrypt)
    bundle = tmp_path / "bundle"
    assets._fetch_bundles([(entry, bundle)])
    assert bundle.read_bytes() == expected
    assert decoded_chunk_sizes == [64 * 1024]

    def fail_replace(source, target):
        raise OSError("disk write failed")

    monkeypatch.setattr(Path, "replace", fail_replace)
    with pytest.raises(RuntimeError, match="disk write failed"):
        assets._fetch_bundles([(entry, bundle)])
    assert len(downloads) == 2
    assert bundle.read_bytes() == expected
    assert list(tmp_path.iterdir()) == [bundle]


def test_newer_catalog_invalidates_same_named_bundle(tmp_path, monkeypatch):
    from dataclasses import asdict

    filename = tmp_path / "octo_list.json"
    initial = AssetCatalog(4, [AssetEntry("model", md5="old")])
    filename.write_text(json.dumps(asdict(initial)), encoding="utf-8")
    updated = AssetCatalog(5, [AssetEntry("model", md5="new")])
    refreshes = []
    downloads = []
    monkeypatch.setattr(catalog, "_fetch", lambda: refreshes.append(5) or updated)

    def fetch(jobs):
        for entry, path in jobs:
            downloads.append(entry.md5)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(entry.md5, encoding="utf-8")
        return {path: hashlib.sha256(entry.md5.encode()).hexdigest() for entry, path in jobs}

    monkeypatch.setattr(assets, "_fetch_bundles", fetch)
    old = catalog.load_catalog(filename, ["model"], refreshable=True, min_revision=4)
    old_path = assets.download(tmp_path, old, ["model"])["model"]
    assert catalog.load_catalog(filename, ["model"], refreshable=False, min_revision=5) == initial
    new = catalog.load_catalog(filename, ["model"], refreshable=True, min_revision=5)
    new_path = assets.download(tmp_path, new, ["model"])["model"]
    assert assets.download(tmp_path, new, ["model"])["model"] == new_path
    assert AssetCatalog.load(filename) == updated
    assert refreshes == [5] and downloads == ["old", "new"]
    assert old_path.read_text(encoding="utf-8") == "old"
    assert new_path.read_text(encoding="utf-8") == "new"


def test_corrupt_download_is_replaced_on_cache_hit(tmp_path, monkeypatch):
    snapshot = AssetCatalog(1, [AssetEntry("bundle", size=4)])
    calls = []

    def fetch(jobs):
        for _, path in jobs:
            calls.append(path)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"test")
        return {path: hashlib.sha256(b"test").hexdigest() for _, path in jobs}

    monkeypatch.setattr(assets, "_fetch_bundles", fetch)
    path = assets.download(tmp_path, snapshot, ["bundle"])["bundle"]
    path.write_bytes(b"oops")
    assets.download(tmp_path, snapshot, ["bundle"])
    assert calls == [path, path]
    assert path.read_bytes() == b"test"


def test_model_only_alias_preserves_card_ownership(tmp_path):
    destination = tmp_path.resolve() / "export"
    asset_id = "04016-uniq-0079-00"
    card_id = "card-04016-5-uniq-0079-00"

    def publish(owner):
        staged = tmp_path.resolve() / "stage"
        staged.mkdir(exist_ok=True)
        model = staged / "model.model3.json"
        model.write_text("{}", encoding="utf-8")
        export.publish_export(staged, destination, [model.name], model,
                              {"export_id": owner, "asset_id": asset_id, "files": [model.name]}, force=False)

    publish(card_id)
    publish(f"live2d_mdl_{asset_id}")
    assert export_owner(destination) == card_id
    with pytest.raises(ValueError, match="属于其他导出"):
        export.check_destination(destination, "card-04016-4-uniq-0079-00", asset_id=asset_id, force=False)


def test_direct_card_uses_cached_reward_model_without_optional_thumbnail(tmp_path, monkeypatch, asset_tools):
    model_id = "04016-uniq-0080-00"
    bundle = f"live2d_mdl_{model_id}"
    card_id = "04016-5-uniq-0079-00"
    cache = tmp_path / "cache"
    master = cache / "master"
    master.mkdir(parents=True)
    (master / "cards-cht.json").write_text(json.dumps({
        "language": "cht", "schema_version": 3, "catalog_revision": 1, "master_version": "fixture",
        "fetched_at": "today",
        "cards": [{"card_id": "card-" + card_id, "name": "Card", "character_id": "chr-04016",
                   "resource_name": bundle, "model_exists": True}],
    }), encoding="utf-8")
    (cache / "octo_list.json").write_text(json.dumps({
        "revisionId": 1, "assetBundles": [{"name": bundle}],
    }), encoding="utf-8")
    monkeypatch.setattr(catalog, "_fetch", lambda: pytest.fail("Expected cached catalog"))
    selected = []

    def download(_root, _catalog, names):
        selected.extend(names)
        raise RuntimeError("stop after checking selected bundles")

    monkeypatch.setattr(assets, "download", download)
    with pytest.raises(RuntimeError, match="stop after checking"):
        export.prepare(card_id, cache_root=cache, output_root=tmp_path / "output")
    assert selected == [bundle]


def test_batch_json_excludes_progress_and_keeps_batch_zip_name(tmp_path, monkeypatch, capsys):
    batch = tmp_path / "batch.txt"
    batch.write_text("04016-uniq-0079-00 model\n", encoding="utf-8")
    folder = tmp_path / "model"
    folder.mkdir()
    (folder / "model.moc3").write_bytes(b"model")
    monkeypatch.setattr(cli, "prepare", lambda *_args, **_kwargs: {"output_dir": str(folder)})
    monkeypatch.setattr(sys, "argv", ["holodori-l2d", "--batch", str(batch), "-o", str(tmp_path), "--json", "--zip"])
    cli.main()
    output = capsys.readouterr()
    result = json.loads(output.out)
    assert result["succeeded"] == 1 and Path(result["zip"]).name == "batch.zip"
    assert "已保存" in output.err


def test_batch_prefetches_only_valid_unique_rows_and_uses_cached_card_model(tmp_path, monkeypatch, asset_tools):
    batch = tmp_path / "batch.txt"
    batch.write_text("04016-5-uniq-0079-00 First\ninvalid bad\n"
                     "04016-uniq-0079-00 first\n04017-uniq-0080-00 second\n", encoding="utf-8")
    reward = "live2d_mdl_04016-uniq-0001-00"
    model = "live2d_mdl_04017-uniq-0080-00"
    exact = "img_card_live_thumb_04016-5-uniq-0079-00"
    inferred = "img_card_live_thumb_04017-3-uniq-0080-00"
    selected = []
    calls = []

    monkeypatch.setattr(export.search, "cached_card", lambda *args: {"resource_name": reward})
    monkeypatch.setattr(catalog, "load_catalog",
                        lambda *args, **kwargs: AssetCatalog(2, list(map(AssetEntry, (reward, model, exact, inferred)))))
    monkeypatch.setattr(assets, "download", lambda _root, _catalog, names: selected.extend(names))

    def prepare(asset_id, **kwargs):
        assert selected == [reward, exact, model, inferred]
        calls.append(asset_id)
        return {}

    monkeypatch.setattr(cli, "prepare", prepare)
    summary = cli.prepare_batch(batch, cache_root=tmp_path)
    assert calls == ["04016-5-uniq-0079-00", "04017-uniq-0080-00"]
    assert [item["status"] for item in summary["results"]] == ["ok", "error", "error", "ok"]
    with pytest.raises(ValueError, match="无效或不安全"):
        cli.prepare_batch(tmp_path / "CON.txt", make_zip=True, cache_root=tmp_path)


@pytest.mark.parametrize("args,option", [
    (["--json"], "--json"),
    (["--batch", "batch.txt", "--character", "00001"], "--character"),
    (["04016-uniq-0079-00", "--app-version", "auto"], "--app-version"),
])
def test_cli_rejects_flags_outside_their_mode(monkeypatch, capsys, args, option):
    monkeypatch.setattr(sys, "argv", ["holodori-l2d", *args])
    with pytest.raises(SystemExit) as error:
        cli.main()
    assert error.value.code == 2
    assert option in capsys.readouterr().err


def test_scripted_interrupt_returns_130(tmp_path, monkeypatch, capsys):
    def interrupt(*_args, **_kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(cli, "prepare", interrupt)
    monkeypatch.setattr(sys, "argv", ["holodori-l2d", "04016-uniq-0079-00", "--json", "-o", str(tmp_path)])
    with pytest.raises(SystemExit) as error:
        cli.main()
    output = capsys.readouterr()
    assert error.value.code == 130
    assert output.out == "" and "已取消" in output.err


def test_prepare_rejects_directory_owned_by_another_export(tmp_path, monkeypatch):
    monkeypatch.setattr(export.importlib.util, "find_spec", lambda name: object())
    destination = tmp_path / "shared"
    destination.mkdir()
    record = destination / ".holodori-model.json"
    original = json.dumps({"card_id": "card-04016-5-uniq-0079-00", "files": ["model.moc3"]})
    record.write_text(original, encoding="utf-8")
    (destination / "model.moc3").write_bytes(b"original")

    def unexpected_catalog(*args, **kwargs):
        pytest.fail("An ownership conflict must be reported before looking up assets")

    monkeypatch.setattr(catalog, "load_catalog", unexpected_catalog)
    with pytest.raises(ValueError, match="输出目录属于其他导出"):
        cli.prepare("00009-nrml-0009-00", output_name="shared", output_root=tmp_path)

    assert record.read_text(encoding="utf-8") == original
    assert (destination / "model.moc3").read_bytes() == b"original"


def test_publication_rolls_back_when_replacing_files_fails(tmp_path, monkeypatch):
    destination = tmp_path / "export"
    destination.mkdir()
    record = destination / ".holodori-model.json"
    previous = '{"export_id": "owner", "files": ["old.png"]}'
    record.write_text(previous, encoding="utf-8")
    (destination / "old.png").write_bytes(b"stale")
    (destination / "model.moc3").write_bytes(b"original")
    staged = tmp_path / "stage" / "model"
    staged.mkdir(parents=True)
    model = staged / "model.model3.json"
    model.write_text("{}", encoding="utf-8")
    (staged / "model.moc3").write_bytes(b"new")

    replace = Path.replace

    def fail_record(source, target):
        if source == staged / record.name:
            raise OSError("cannot publish record")
        return replace(source, target)

    monkeypatch.setattr(Path, "replace", fail_record)
    files = ["model.moc3", model.name]
    with pytest.raises(OSError, match="cannot publish record"):
        export.publish_export(staged, destination, files, model, {"export_id": "owner", "files": files},
                              force=True)
    assert record.read_text(encoding="utf-8") == previous
    assert (destination / "old.png").read_bytes() == b"stale"
    assert (destination / "model.moc3").read_bytes() == b"original"
    assert sorted(path.name for path in destination.iterdir()) == [record.name, "model.moc3", "old.png"]


def test_cli_rejects_invalid_motion_level_before_dispatch(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", [
        "holodori-l2d", "--batch", "missing.txt", "--experimental-motions", "--motion-level", ".*",
    ])
    with pytest.raises(SystemExit) as error:
        cli.main()
    assert error.value.code == 2
    assert "--motion-level 应为 lv05" in capsys.readouterr().err


def test_force_takes_ownership_without_using_foreign_cleanup_record(tmp_path):
    destination = tmp_path / "export"
    destination.mkdir()
    (destination / ".holodori-model.json").write_text(
        '{"export_id": "previous", "files": ["foreign.moc3"]}', encoding="utf-8")
    (destination / "foreign.moc3").write_bytes(b"preserve")
    staged = tmp_path / "stage" / "model"
    staged.mkdir(parents=True)
    model = staged / "model.model3.json"
    model.write_text("{}", encoding="utf-8")
    files = [model.name]

    _, removed = export.publish_export(staged, destination, files, model, {"export_id": "next", "files": files},
                                       force=True)
    assert removed == []
    assert (destination / "foreign.moc3").read_bytes() == b"preserve"
    assert export_owner(destination) == "next"


def test_failed_rollback_keeps_backup_and_restores_other_files(tmp_path, monkeypatch):
    destination = tmp_path.resolve() / "out"
    destination.mkdir()
    for name in ("first.moc3", "second.moc3"):
        (destination / name).write_bytes(b"original")
    staged = tmp_path.resolve() / "stage"
    staged.mkdir()
    files = ["first.moc3", "second.moc3"]
    for name in files:
        (staged / name).write_bytes(b"new")
    model = staged / "model.model3.json"
    model.write_text("{}", encoding="utf-8")
    files.append(model.name)
    real_replace = Path.replace

    def replace(path, target):
        if path == staged / ".holodori-model.json":
            raise OSError("record write failed")
        if path.parent.name.startswith(".holodori-backup-") and path.name == "second.moc3":
            raise PermissionError("restore blocked")
        return real_replace(path, target)

    monkeypatch.setattr(Path, "replace", replace)
    with pytest.raises(RuntimeError, match="备份保留在"):
        export.publish_export(staged, destination, files, model, {"export_id": "test", "files": files}, force=True)
    assert (destination / "first.moc3").read_bytes() == b"original"
    assert (destination / "second.moc3").read_bytes() == b"new"
    backups, = tmp_path.glob(".holodori-backup-*")
    assert (backups / "second.moc3").read_bytes() == b"original"
