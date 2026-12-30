import hashlib
import hmac
import sqlite3
import struct
from contextlib import nullcontext
from types import SimpleNamespace

import h2.config
import h2.connection
import h2.events
import httpx
import pytest
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.padding import PKCS7

from holodori_l2d import master
from holodori_l2d.util import filesystem_path


def varint(value):
    result = bytearray()
    while value > 127:
        result.append((value & 127) | 128)
        value >>= 7
    result.append(value)
    return bytes(result)


def string(number, value):
    value = value.encode() if isinstance(value, str) else value
    return varint((number << 3) | 2) + varint(len(value)) + value


def encrypt(data, key, iv):
    encoder = Cipher(algorithms.AES(key), modes.CBC(iv)).encryptor()
    return encoder.update(data) + encoder.finalize()


def test_master_manifest_from_encrypted_frame(monkeypatch):
    pack = (string(1, "Card") + string(2, "synthetic") + b"\x18\x80\x20"
            + string(4, "01" * 32) + string(5, "https://example.invalid/Card"))
    plain = string(1, "version-test") + string(2, pack)
    message_key = b"synthetic-message-key"
    header = struct.pack("<HBB", len(message_key) + 2, 0, len(message_key)) + message_key
    padder = PKCS7(128).padder()
    padded = padder.update(plain) + padder.finalize()
    encrypted = encrypt(padded, hashlib.md5(master.NETWORK_KEYWORD).digest(),
                        hashlib.md5(master.NETWORK_KEYWORD + message_key).digest())
    wire = header + encrypted
    frame = b"\0" + struct.pack(">I", len(wire)) + wire
    monkeypatch.setattr(master, "_master_request", lambda *args: frame)
    manifest = master.fetch_master("chs")
    assert manifest["version"] == "version-test"
    assert manifest["packs"]["Card"]["file_size"] == 4096
    assert manifest["packs"]["Card"]["crypto_key"] == "01" * 32
    with pytest.raises(ValueError, match="长度"):
        master._master_payload(frame[:-1])
    with pytest.raises(ValueError, match="压缩"):
        master._master_payload(frame[:7] + b"\x01" + frame[8:])


@pytest.mark.parametrize("payload", [b"\x80", b"\x0a\x05ab", b"\x09abc", b"\x00", b"\x0f"])
def test_rejects_invalid_protobuf(payload):
    with pytest.raises(ValueError):
        list(master.fields(payload))


@pytest.mark.parametrize("http_status,grpc_status,detail,outdated", [
    ("200", "14", "try%20later", False),
    ("200", "3", "OUTDATED_APP", True),
    ("200", "3", "INVALID_ARGUMENT", False),
    ("403", "3", "OUTDATED_APP", False),
])
def test_grpc_error_in_trailers_is_not_http_success(monkeypatch, http_status, grpc_status, detail, outdated):
    server = h2.connection.H2Connection(config=h2.config.H2Configuration(client_side=False))
    server.initiate_connection()

    class Stream:
        def get_extra_info(self, name):
            assert name == "ssl_object"
            return SimpleNamespace(selected_alpn_protocol=lambda: "h2")

        def write(self, data, timeout):
            for event in server.receive_data(data):
                if isinstance(event, h2.events.StreamEnded):
                    server.send_headers(1, [(":status", http_status), ("content-type", "application/grpc")])
                    server.send_headers(1, [("grpc-status", grpc_status), ("grpc-message", detail)], end_stream=True)

        def read(self, size, timeout):
            return server.data_to_send()

    monkeypatch.setattr(master, "_master_stream", lambda context: nullcontext(Stream()))
    with pytest.raises(master.MasterRequestError, match=f"gRPC {grpc_status}") as caught:
        master._master_request("chs", "1.2.1")
    assert caught.value.outdated is outdated
    assert ("try later" if detail == "try%20later" else detail) in str(caught.value)


@pytest.mark.parametrize("proxy,bypass", [("https", False), ("all", False), ("https", True)])
def test_master_proxy_connect_and_bypass(monkeypatch, proxy, bypass):
    from httpcore import HTTPConnection, MockBackend

    backend = MockBackend([b"HTTP/1.1 200 Connection Established\r\n\r\n"])
    stream = backend.connect_tcp("proxy.invalid", 8080)
    calls = []
    writes = []

    def connect(host, port, **kwargs):
        calls.append(("tcp", host, port))
        return stream

    def start_tls(context, server_hostname, timeout):
        calls.append(("tls", server_hostname))
        return stream

    monkeypatch.setattr(stream, "start_tls", start_tls)
    monkeypatch.setattr(stream, "write", lambda data, timeout: writes.append(data))
    monkeypatch.setattr(backend, "connect_tcp", connect)
    monkeypatch.setattr(master.httpcore, "SyncBackend", lambda: backend)
    monkeypatch.setattr(master.httpcore, "HTTPConnection",
                        lambda origin, **kwargs: HTTPConnection(origin, network_backend=backend, **kwargs))
    monkeypatch.setattr(master, "getproxies", lambda: {proxy: "http://user:pass@proxy.invalid:8080"})
    monkeypatch.setattr(master, "proxy_bypass", lambda host: bypass and host == f"{master.HOST}:443")
    with master._master_stream(httpx.create_ssl_context()) as tunnel:
        assert tunnel is stream
    if bypass:
        assert calls == [("tcp", master.HOST, 443), ("tls", master.HOST)]
        assert not writes
    else:
        assert calls == [("tcp", "proxy.invalid", 8080), ("tls", master.HOST)]
        request = b"".join(writes)
        assert request.startswith(f"CONNECT {master.HOST}:443 HTTP/1.1\r\n".encode())
        assert b"Proxy-Authorization: Basic dXNlcjpwYXNz" in request


@pytest.mark.parametrize("violation,match", [("protocol", "HTTP/2 协议错误"), ("size", "超过大小上限")])
def test_master_rejects_protocol_errors_and_bounds_body(monkeypatch, violation, match):
    from h2.exceptions import ProtocolError

    class Stream:
        def get_extra_info(self, name):
            return SimpleNamespace(selected_alpn_protocol=lambda: "h2")

        def write(self, data, timeout):
            pass

        def read(self, size, timeout):
            return b"response"

    def receive(self, data):
        if violation == "protocol":
            raise ProtocolError("unexpected frame")
        return [SimpleNamespace(data=b"oversized")]

    monkeypatch.setattr(master, "_master_stream", lambda context: nullcontext(Stream()))
    monkeypatch.setattr(master, "MASTER_RESPONSE_LIMIT", 2)
    monkeypatch.setattr(h2.connection.H2Connection, "receive_data", receive)
    monkeypatch.setattr(h2.events, "DataReceived", SimpleNamespace)
    with pytest.raises((RuntimeError, ValueError), match=match):
        master._master_request("chs", "1.2.1")


def test_auto_uses_known_version_without_store_requests(monkeypatch):
    calls = []
    monkeypatch.setattr(master, "_master_request", lambda *args: calls.append(args) or b"frame")
    monkeypatch.setattr(httpx, "Client", lambda **kw: pytest.fail("No store lookup needed"))
    assert master._versioned_master_request("cht", "auto") == b"frame"
    assert calls == [("cht", master.BUNDLED_APP_VERSION)]


@pytest.mark.parametrize("play_result", ["current", "stale", "offline", "changed"])
def test_auto_recovers_outdated_version_from_official_stores(monkeypatch, play_result):
    monkeypatch.setattr(master, "BUNDLED_APP_VERSION", "1.2.1")
    calls, stores = [], []

    def request(language, version):
        calls.append((language, version))
        if version != "1.2.101":
            raise master.MasterRequestError("200", "3", "OUTDATED_APP")
        return b"frame"

    def store(request):
        stores.append(request.url.host)
        if request.url.host == "play.google.com":
            assert request.url.params["id"] == master.APP_BUNDLE_ID
            if play_result == "offline":
                raise httpx.ConnectError("unavailable", request=request)
            if play_result == "changed":
                return httpx.Response(200, text="new page layout")
            version = "1.2.101" if play_result == "current" else "1.2.1"
            return httpx.Response(200, text='other content [[["' + version + '"]],[[36]]]')
        assert request.url.host == "itunes.apple.com"
        assert request.url.params["id"] == "6756641249"
        return httpx.Response(200, json={"results": [
            {"bundleId": master.APP_BUNDLE_ID, "version": "1.2.101"},
        ]})

    client = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda **kw: client(transport=httpx.MockTransport(store), **kw))
    monkeypatch.setattr(master, "_master_request", request)
    assert master._versioned_master_request("chs", "auto") == b"frame"
    assert calls == [("chs", "1.2.1"), ("chs", "1.2.101")]
    assert stores == (["play.google.com"] if play_result == "current"
                      else ["play.google.com", "itunes.apple.com"])


@pytest.mark.parametrize("app_version,error", [
    ("1.2.1", master.MasterRequestError("200", "3", "OUTDATED_APP")),
    ("auto", master.MasterRequestError("200", "14", "UNAVAILABLE")),
    ("auto", master.MasterRequestError("200", "3", "INVALID_ARGUMENT")),
    ("auto", OSError("connection failed")),
])
def test_manual_versions_and_unrelated_errors_do_not_trigger_discovery(monkeypatch, app_version, error):
    calls = []

    def request(language, version):
        calls.append(version)
        raise error

    monkeypatch.setattr(master, "_master_request", request)
    monkeypatch.setattr(httpx, "Client", lambda **kw: pytest.fail("Unexpected store lookup"))
    with pytest.raises(type(error)) as caught:
        master._versioned_master_request("chs", app_version)
    assert caught.value is error
    assert calls == [app_version if app_version != "auto" else master.BUNDLED_APP_VERSION]


def test_auto_stops_after_both_stores_fail_and_explains_override(monkeypatch):
    calls = []

    def request(language, version):
        calls.append(version)
        raise master.MasterRequestError("200", "3", "OUTDATED_APP")

    def store(request):
        if request.url.host == "play.google.com":
            return httpx.Response(200, text='[[["9.8.7"]],[[36]]]')
        return httpx.Response(503)

    client = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda **kw: client(transport=httpx.MockTransport(store), **kw))
    monkeypatch.setattr(master, "_master_request", request)
    with pytest.raises(RuntimeError, match="--app-version") as caught:
        master._versioned_master_request("chs", "auto")
    assert calls == [master.BUNDLED_APP_VERSION, "9.8.7"]
    assert "Google Play" in str(caught.value) and "App Store" in str(caught.value)


@pytest.mark.parametrize("data", [
    {"results": [{"bundleId": "other.app", "version": "1.2.101"}]},
    {"results": [{"bundleId": master.APP_BUNDLE_ID, "version": "invalid"}]},
    {"results": None}, [],
])
def test_app_store_rejects_wrong_app_and_malformed_versions(data):
    with httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(200, json=data))) as client:
        with pytest.raises(ValueError):
            master._app_store_version(client)


def test_sqlcipher_pages_and_tampering():
    key, salt = bytes(range(32)), bytes(range(16))
    auth_key = hashlib.pbkdf2_hmac("sha512", key, bytes(x ^ 0x3A for x in salt), 2, 32)
    raw, expected = bytearray(), bytearray(b"SQLite format 3\0")
    for number in (1, 2):
        size = 4000 if number == 1 else 4016
        payload = bytes([number]) * size
        if number == 1:
            payload = b"\x10\x00\x01\x01\x50" + payload[5:]
        iv = bytes([number]) * 16
        ciphertext = encrypt(payload, key, iv)
        signature = hmac.new(auth_key, ciphertext + iv + struct.pack("<I", number), "sha512").digest()
        raw.extend((salt if number == 1 else b"") + ciphertext + iv + signature)
        expected.extend(payload + b"\0" * 80)
    assert master.decrypt_pack(bytes(raw), key.hex()) == bytes(expected)
    for offset in (0, 200, 4035, 4300):
        damaged = bytearray(raw)
        damaged[offset] ^= 1
        with pytest.raises(ValueError, match="校验失败"):
            master.decrypt_pack(bytes(damaged), key.hex())
    with pytest.raises(ValueError, match="页大小"):
        master.decrypt_pack(bytes(raw[:-1]), key.hex())


def test_reads_protobuf_rows_from_sqlite_and_checks_ids(tmp_path, monkeypatch):
    path = tmp_path / "fixture.db"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE Lang(id TEXT PRIMARY KEY, data BLOB)")
        db.execute("INSERT INTO Lang VALUES (?,?)", ("name-1", string(1, "name-1") + string(1000, "测试卡牌")))
    blob = path.read_bytes()
    monkeypatch.setattr(master, "decrypt_pack", lambda data, key: blob)
    pack = {"type": "LangCard_Chs", "file_name": "test", "file_size": 4,
            "crypto_key": "00" * 32, "download_url": "https://example.invalid/pack"}
    downloads = []

    def response(request):
        downloads.append(request)
        return httpx.Response(200, content=b"pack")

    transport = httpx.MockTransport(response)
    cache = filesystem_path(tmp_path / ("a" * 120) / ("b" * 120))
    with httpx.Client(transport=transport) as client:
        rows = master.read_table(client, pack, {1: "id", 1000: "text"}, cache)
        assert rows == [{"id": "name-1", "text": "测试卡牌"}]
        assert master.read_table(client, pack, {1: "id", 1000: "text"}, cache) == rows
        assert len(downloads) == 1
        with sqlite3.connect(path) as db:
            db.execute("UPDATE Lang SET id='wrong-id'")
        blob = path.read_bytes()
        with pytest.raises(ValueError, match="ID 不符"):
            master.read_table(client, pack, {1: "id", 1000: "text"}, cache)
        assert len(downloads) == 2


def test_pack_download_stops_at_declared_size(tmp_path):
    class LargeResponse(httpx.SyncByteStream):
        def __iter__(self):
            yield b"123"
            yield b"45"
            pytest.fail("The third chunk should never be read")

    pack = {"type": "Card", "file_name": "test", "file_size": 4,
            "crypto_key": "00" * 32, "download_url": "https://example.invalid/pack"}
    transport = httpx.MockTransport(lambda request: httpx.Response(200, stream=LargeResponse()))
    with httpx.Client(transport=transport) as client, pytest.raises(ValueError, match="超过预期长度"):
        master.read_table(client, pack, {1: "id"}, tmp_path)
    assert not list(tmp_path.rglob("*.pack"))


def test_auto_reuses_last_working_store_version(tmp_path, monkeypatch):
    calls = []

    def request(language, version):
        calls.append(version)
        if version == master.BUNDLED_APP_VERSION:
            raise master.MasterRequestError("200", "3", "OUTDATED_APP")
        return b"frame"

    monkeypatch.setattr(master, "_master_request", request)
    monkeypatch.setattr(master, "_google_play_version", lambda client: "9.8.7")
    cache = tmp_path / "app-version.txt"
    assert master._versioned_master_request("chs", "auto", version_cache=cache) == b"frame"
    assert cache.read_text(encoding="utf-8").strip() == "9.8.7"
    monkeypatch.setattr(master, "_google_play_version", lambda client: pytest.fail("Unexpected store lookup"))
    assert master._versioned_master_request("chs", "auto", version_cache=cache) == b"frame"
    assert calls == [master.BUNDLED_APP_VERSION, "9.8.7", "9.8.7"]
