"""Download, validate and extract the Unity bundles used by exports."""

from __future__ import annotations

import hashlib
import platform
import sys
import threading
import time
import types
import warnings
from concurrent.futures import ThreadPoolExecutor, wait
from contextlib import contextmanager
from pathlib import Path

import httpx

from .catalog import Catalog, Entry
from .naming import validate_name
from .util import atomic_destination, format_size, json_bytes, status


_unity_lock = threading.Lock()


class BundleIntegrityError(ValueError):
    """The response does not match the asset catalog."""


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

    # Keep parallel downloads on independent HTTP/1.1 connections. A CDN
    # disconnect on an HTTP/2 connection can interrupt every multiplexed download.
    with httpx.Client(http2=False, timeout=120, follow_redirects=True) as client:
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

            AssetBundle(source, source.name).extract(destination)
    except ModuleNotFoundError:
        raise
    except Exception as error:
        raise RuntimeError(f"资源包提取失败：{source.name}：{error}") from error


def nonempty(path: Path) -> bool:
    return path.is_file() and path.stat().st_size > 0


def download(cache_root: Path, catalog: Catalog, names: list[str]) -> dict[str, Path]:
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
        if not nonempty(path):
            jobs.append((entry, path))
    if jobs:
        _fetch_bundles(jobs)
    missing = [name for name, path in paths.items() if not nonempty(path)]
    if missing:
        raise RuntimeError("下载后仍缺少资源：" + ", ".join(missing))
    return paths
