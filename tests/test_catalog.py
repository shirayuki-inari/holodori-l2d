import hashlib

import httpx
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.padding import PKCS7

from holodori_l2d import catalog


def test_octo_catalog_uses_current_config_and_preserves_download_metadata(tmp_path, monkeypatch):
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
            return httpx.Response(200, json={"version_name": "1.2.9", "android_octo_key": "older"})
        if request.url.path.endswith("/jp/appver.json"):
            return httpx.Response(200, json={
                "version_name": "1.2.101", "android_octo_key": key, "android_app_octo_key": "synthetic-client",
            })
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
    assert len(requests) == 3
