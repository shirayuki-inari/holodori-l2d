"""Download, validate and extract the Unity bundles used by exports."""

from __future__ import annotations

import hashlib
import json
import platform
import sys
import threading
import types
import warnings
from concurrent.futures import CancelledError, ThreadPoolExecutor, wait
from contextlib import contextmanager
from pathlib import Path

import httpx

from .catalog import Catalog, Entry
from .naming import validate_name
from .util import atomic_destination, filename_key, format_size, is_link, json_bytes, path_lock, status, write_atomic


_unity_lock = threading.Lock()


class BundleIntegrityError(ValueError):
    """The response does not match the asset catalog."""


def _fetch_bundles(jobs: list[tuple[Entry, Path]], *, workers: int = 8) -> dict[Path, str]:
    """Download, validate and decrypt uncached asset bundles in parallel."""
    from holodori_asset_tools import crypto

    if not jobs:
        return {}
    total = sum(entry.size for entry, _ in jobs)
    received = 0
    lock = threading.Lock()
    cancelled = threading.Event()

    def fetch(client: httpx.Client, entry: Entry, destination: Path) -> str:
        nonlocal received
        for attempt in range(3):
            if cancelled.is_set():
                raise CancelledError
            size = 0
            expected_md5 = entry.md5.lower()
            raw_md5 = hashlib.md5(usedforsecurity=False)
            decoded_md5 = hashlib.md5(usedforsecurity=False)
            decoded_sha = hashlib.sha256()
            try:
                with atomic_destination(destination) as temporary:
                    with temporary.open("wb") as output, client.stream("GET", entry.url) as response:
                        response.raise_for_status()
                        for number, chunk in enumerate(response.iter_bytes(chunk_size=64 * 1024)):
                            if cancelled.is_set():
                                raise CancelledError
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
                            decoded_sha.update(decoded)
                            output.write(decoded)
                    if entry.size > 0 and size != entry.size:
                        raise BundleIntegrityError(f"资源大小不符（应为 {entry.size}，实际 {size}）")
                    if not size:
                        raise BundleIntegrityError("资源响应为空")
                    if expected_md5 and expected_md5 not in (raw_md5.hexdigest(), decoded_md5.hexdigest()):
                        raise BundleIntegrityError("资源 MD5 校验失败")
                    if cancelled.is_set():
                        raise CancelledError
            except (httpx.TransportError, httpx.HTTPStatusError, BundleIntegrityError) as failure:
                with lock:
                    received -= size
                retryable = not isinstance(failure, httpx.HTTPStatusError) or failure.response.status_code >= 500
                if not retryable or attempt == 2:
                    raise RuntimeError(str(failure)) from failure
                cancelled.wait(0.2 * 2**attempt)
                continue
            return decoded_sha.hexdigest()
        raise AssertionError("unreachable")

    def show(done: int) -> None:
        size = format_size(received) + (f"/{format_size(total)}" if total else "")
        status.update(f"下载资源 {done}/{len(jobs)} · {size}")

    # Keep parallel downloads on independent HTTP/1.1 connections. A CDN
    # disconnect on an HTTP/2 connection can interrupt every multiplexed download.
    client = httpx.Client(http2=False, timeout=120, follow_redirects=True)
    pool = ThreadPoolExecutor(max_workers=workers)
    try:
        futures = [pool.submit(fetch, client, entry, path) for entry, path in jobs]
        pending = set(futures)
        while pending:
            _, pending = wait(pending, timeout=0.2)
            show(len(jobs) - len(pending))
    except BaseException:
        cancelled.set()
        try:
            client.close()
        except Exception:
            pass  # Preserve the original cancellation error.
        finally:
            pool.shutdown(cancel_futures=True)
        raise
    else:
        pool.shutdown()
        client.close()
    errors = [f"{entry.name}：{error}" for (entry, _), future in zip(jobs, futures, strict=True)
              if (error := future.exception()) is not None]
    if errors:
        raise RuntimeError("下载失败：" + "；".join(errors[:3]) + ("……" if len(errors) > 3 else ""))
    return {path: future.result() for (_, path), future in zip(jobs, futures, strict=True)}


@contextmanager
def unity_loading():
    """Scope UnityPy's process-wide fallback and warning filters to one load."""
    if platform.system() == "Android":
        # UnityPy imports the FMOD audio toolkit while loading its texture converter.
        # FMOD has no Android build, but these Live2D bundles contain no audio.
        sys.modules.setdefault("fmod_toolkit", types.ModuleType("fmod_toolkit"))
    with _unity_lock, warnings.catch_warnings():
        # Load UnityPy before the upstream extractor imports cricodecs. The
        # reverse order can crash UnityPyBoost while parsing a TypeTree on Linux.
        import UnityPy

        previous_version = UnityPy.config.FALLBACK_UNITY_VERSION
        try:
            yield UnityPy
        finally:
            UnityPy.config.FALLBACK_UNITY_VERSION = previous_version


def extract_bundle(source: Path, destination: Path) -> None:
    try:
        with unity_loading():
            from holodori_asset_tools.entrypoint.extract import AssetBundle

            validate_name(source.name)
            environment = AssetBundle(source, source.name).load()
            _extract_objects(environment.objects, destination.resolve() / source.name)
    except ModuleNotFoundError:
        raise
    except Exception as error:
        raise RuntimeError(f"资源包提取失败：{source.name}：{error}") from error


def _extract_objects(objects, output_dir: Path) -> None:
    # Mirror the types supported by the upstream extractor, while constructing
    # each filename locally from a validated Unity object name.
    supported = {"Sprite", "Texture2D", "TextAsset", "MonoBehaviour", "AnimationClip"}
    loaded = [(obj, obj.read()) for obj in objects if obj.type.name in supported]
    sprites = {data.m_Name for obj, data in loaded if obj.type.name == "Sprite"}
    if is_link(output_dir) or (output_dir.exists() and not output_dir.is_dir()):
        raise ValueError(f"资源包输出路径不是普通目录：{output_dir}")
    output_dir.mkdir(parents=True, exist_ok=True)
    used_names = {filename_key(path.name) for path in output_dir.iterdir()}
    for obj, data in loaded:
        kind = obj.type.name
        if kind == "Texture2D" and data.m_Name in sprites:
            continue
        name = data.m_Name or str(obj.path_id)
        validate_name(name)
        suffix = ".png" if kind in ("Sprite", "Texture2D") else ".json"
        if kind != "TextAsset" and not name.endswith(suffix):
            name += suffix
        path = output_dir / name
        key = filename_key(name)
        if key in used_names or path.exists() or is_link(path):
            raise ValueError(f"资源包内的输出文件名冲突：{name}")
        used_names.add(key)
        if kind in ("Sprite", "Texture2D"):
            data.image.save(path)
        elif kind == "TextAsset":
            script = data.m_Script
            path.write_bytes(script.encode("utf-8", "surrogateescape") if isinstance(script, str) else bytes(script))
        else:
            path.write_text(json.dumps(obj.read_typetree(), ensure_ascii=False), encoding="utf-8")


def nonempty(path: Path) -> bool:
    return path.is_file() and path.stat().st_size > 0


def _decoded_checksum(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as file:
        for chunk in iter(lambda: file.read(128 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _cache_metadata(cache_root: Path, path: Path) -> Path:
    return cache_root / "raw" / "assetbundle-checksums" / path.parent.name / path.name


def _legacy_bundle_matches(path: Path, entry: Entry) -> bool:
    size = path.stat().st_size
    if not entry.md5:
        return not entry.size or size == entry.size
    from holodori_asset_tools import crypto

    extra = entry.size - size if entry.size else 0
    if extra not in (0, len(crypto.resource.MAGIC)):
        return False
    with path.open("rb") as file:
        header = file.read(64 * 1024)
        decoded = hashlib.md5(header, usedforsecurity=False)
        # Old caches only stored decoded bytes. Reconstruct the original header
        # to also support catalogs whose MD5 measures encrypted downloads.
        kind = "resource" if extra else "bundle"
        wire = hashlib.md5(crypto.encrypt(header, entry.name, kind=kind), usedforsecurity=False)
        for chunk in iter(lambda: file.read(128 * 1024), b""):
            decoded.update(chunk)
            wire.update(chunk)
    return entry.md5.lower() in (decoded.hexdigest(), wire.hexdigest())


def _cached_bundle(cache_root: Path, path: Path, entry: Entry) -> bool:
    try:
        if not nonempty(path):
            return False
        try:
            expected = _cache_metadata(cache_root, path).read_text(encoding="ascii")
        except FileNotFoundError:
            return _legacy_bundle_matches(path, entry)
        except UnicodeError:
            return False
        return expected == _decoded_checksum(path)
    except FileNotFoundError:
        return False


def download(cache_root: Path, catalog: Catalog, names: list[str]) -> dict[str, Path]:
    """Locate or fetch bundles by catalog identity and return the paths for this revision."""
    entries = {entry.name: entry for entry in catalog.assetBundles}
    paths = {}
    bundle_root = cache_root / "raw" / "assetbundles"
    for name in dict.fromkeys(names):
        validate_name(name)
        entry = entries[name]
        # Isolate revisions so a concurrent download cannot replace the file we are using.
        # When no content hash is available, the catalog revision also identifies the file.
        identity = (entry.size, entry.md5.lower() or (catalog.revisionId, entry.objectName, entry.url))
        version = hashlib.sha256(json_bytes(identity)).hexdigest()
        paths[name] = bundle_root / version / name
    if not paths:
        return paths
    with path_lock(bundle_root / ".downloads"):
        jobs = [(entries[name], path) for name, path in paths.items() if not _cached_bundle(cache_root, path, entries[name])]
        if jobs:
            for path, checksum in _fetch_bundles(jobs).items():
                write_atomic(_cache_metadata(cache_root, path), checksum.encode("ascii"))
        missing = [name for name, path in paths.items() if not nonempty(path)]
        if missing:
            raise RuntimeError("下载后仍缺少资源：" + ", ".join(missing))
    return paths
