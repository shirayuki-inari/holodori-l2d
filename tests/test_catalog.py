import hashlib
import threading
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.padding import PKCS7

from holodori_l2d import catalog


@pytest.mark.parametrize("fallback", [None, 403, 200])
def test_octo_catalog_prefers_global_and_falls_back_when_needed(tmp_path, monkeypatch, fallback):
    def field(number, value):
        if isinstance(value, str):
            value = value.encode("utf-8")
        return bytes(((number << 3) | 2, len(value))) + value

    model = "live2d_mdl_04016-uniq-0079-00"
    checksum = "30" * 16
    key = "synthetic-current-key"
    bundle = field(2, model) + b"\x18\x04" + field(5, checksum) + field(7, "bundle-file")
    plain = b"\x08\x2a" + field(2, bundle) + field(4, "https://cdn.example.invalid/{o}")
    iv = bytes(range(16))
    padder = PKCS7(128).padder()
    encrypted = Cipher(algorithms.AES(hashlib.sha256(key.encode()).digest()), modes.CBC(iv)).encryptor()
    body = iv + encrypted.update(padder.update(plain) + padder.finalize()) + encrypted.finalize()
    requests = []

    def handler(request):
        requests.append(request.url.path)
        if request.url.path.endswith("/global/appver.json"):
            return httpx.Response(200, json={
                "version_name": "1.2.9", "android_octo_key": "previous" if fallback else key,
                "android_app_octo_key": "synthetic-client",
            })
        if request.url.path.endswith("/jp/appver.json"):
            return httpx.Response(200, json={
                "version_name": "1.2.101", "android_octo_key": key, "android_app_octo_key": "synthetic-client",
            })
        if request.headers["X-OCTO-KEY"] == "previous":
            return httpx.Response(fallback, content=b"invalid")
        assert request.headers["X-OCTO-KEY"] == key
        assert request.headers["X-APP-OCTO-KEY"] == "synthetic-client"
        return httpx.Response(200, content=body)

    client = httpx.Client
    monkeypatch.setattr(catalog.httpx, "Client", lambda **options: client(transport=httpx.MockTransport(handler)))
    path = tmp_path / catalog.CATALOG_FILENAME
    snapshot = catalog.load_catalog(path)
    assert snapshot.revisionId == 42 and snapshot.models == {model}
    assert snapshot.assetBundles == [
        catalog.Entry(model, "bundle-file", "https://cdn.example.invalid/bundle-file", 4, checksum),
    ]
    assert catalog.load_catalog(path, [model]) == snapshot
    assert requests[0].endswith("/global/appver.json")
    assert "/asset/" in requests[1]
    assert len(requests) == (4 if fallback else 2)


def test_slower_refresh_does_not_overwrite_newer_catalog(tmp_path, monkeypatch):
    path = tmp_path / catalog.CATALOG_FILENAME
    first_started = threading.Event()
    release_first = threading.Event()

    def fetch():
        if threading.current_thread() is threading.main_thread():
            return catalog.Catalog(122)
        first_started.set()
        assert release_first.wait(5)
        return catalog.Catalog(121)

    monkeypatch.setattr(catalog, "_fetch", fetch)
    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(catalog.load_catalog, path, refresh=True)
        try:
            assert first_started.wait(5)
            assert catalog.load_catalog(path, refresh=True).revisionId == 122
        finally:
            release_first.set()
        assert first.result().revisionId == 122
    assert catalog.Catalog.load(path).revisionId == 122
