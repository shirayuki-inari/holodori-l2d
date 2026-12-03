"""Load the Octo asset catalog shared by search and downloads."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable, Iterator
from dataclasses import asdict, dataclass, field
from pathlib import Path

import httpx

from . import master
from .util import cache_dir, filesystem_path, json_bytes, path_lock, status, write_atomic


CATALOG_FILENAME = "octo_list.json"
APPVER_URL = "https://raw.githubusercontent.com/HolodoriDB/holodori-app-protos/refs/heads/main/{region}/appver.json"


@dataclass
class Entry:
    name: str
    objectName: str = ""
    url: str = ""
    size: int = 0
    md5: str = ""


@dataclass
class Catalog:
    revisionId: int = 0
    assetBundles: list[Entry] = field(default_factory=list)

    @property
    def names(self) -> set[str]:
        return {entry.name for entry in self.assetBundles}

    @property
    def models(self) -> set[str]:
        return {entry.name for entry in self.assetBundles if entry.name.startswith("live2d_mdl_")}

    @classmethod
    def load(cls, path: Path) -> Catalog:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or not isinstance(data.get("assetBundles"), list):
            raise ValueError(f"资源索引格式无效：{path}")
        revision = data.get("revisionId", 0)
        if type(revision) is not int or revision < 0:
            raise ValueError(f"资源索引版本无效：{path}")
        entries = []
        for item in data["assetBundles"]:
            if not isinstance(item, dict):
                raise ValueError(f"资源索引条目无效：{path}")
            texts = [item.get(key, "") for key in ("name", "objectName", "url", "md5")]
            size = item.get("size", 0)
            if not all(isinstance(value, str) for value in texts) or type(size) is not int or size < 0:
                raise ValueError(f"资源索引条目无效：{path}")
            name, object_name, url, md5 = texts
            if name:
                entries.append(Entry(name, object_name, url, size, md5))
        return cls(revision, entries)


def cache_paths(root: Path | None, override: Path | None = None) -> tuple[Path, Path]:
    root = filesystem_path(cache_dir(root)).resolve()
    return root, filesystem_path(override or root / CATALOG_FILENAME).resolve()


def read_cached(path: Path) -> Catalog | None:
    try:
        return Catalog.load(path)
    except (OSError, ValueError):
        return None


def _octo_keys(client: httpx.Client) -> Iterator[tuple[str, str]]:
    seen = set()
    for region in ("global", "jp"):
        try:
            response = client.get(APPVER_URL.format(region=region), timeout=30)
            response.raise_for_status()
            data = response.json()
        except (httpx.HTTPError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        version = data.get("version_name")
        if not isinstance(version, str) or not re.fullmatch(r"[0-9]+(?:\.[0-9]+)*", version):
            continue
        api_key = data.get("android_octo_key")
        client_key = data.get("android_app_octo_key")
        if not any(isinstance(key, str) and key for key in (api_key, client_key)):
            continue
        keys = (api_key if isinstance(api_key, str) and api_key else master.OCTO_KEY,
                client_key if isinstance(client_key, str) and client_key else master.OCTO_CLIENT_KEY)
        if keys not in seen:
            seen.add(keys)
            yield keys
    default = master.OCTO_KEY, master.OCTO_CLIENT_KEY
    if default not in seen:
        yield default


def _decode(body: bytes, api_key: str) -> Catalog:
    if len(body) < 32:
        raise ValueError("Octo 索引响应过短")
    plain = master._cbc(body[16:], hashlib.sha256(api_key.encode()).digest(), body[:16], padded=True)
    revision = 0
    url_format = ""
    entries = []
    for number, wire, value in master.fields(plain):
        if number == 1 and wire == 0:
            revision = value
        elif number == 4 and wire == 2:
            url_format = value.decode("utf-8")
        elif number == 2 and wire == 2:
            entry = Entry("")
            for key, entry_wire, item in master.fields(value):
                if key == 2 and entry_wire == 2:
                    entry.name = item.decode("utf-8")
                elif key == 3 and entry_wire == 0:
                    entry.size = item
                elif key == 5 and entry_wire == 2:
                    entry.md5 = item.decode("utf-8")
                elif key == 7 and entry_wire == 2:
                    entry.objectName = item.decode("utf-8")
            if entry.name and entry.objectName:
                entries.append(entry)
    catalog = Catalog(revision, entries)
    if not revision or "{o}" not in url_format or not catalog.models:
        raise ValueError("Octo 索引缺少版本、资源 URL 或 Live2D 模型")
    for entry in entries:
        entry.url = url_format.replace("{o}", entry.objectName)
        try:
            url = httpx.URL(entry.url)
        except httpx.InvalidURL:
            raise ValueError("Octo 索引包含无效的资源 URL") from None
        if url.scheme != "https" or not url.host or url.userinfo:
            raise ValueError("Octo 索引的资源 URL 必须使用 HTTPS")
    return catalog


def _fetch() -> Catalog:
    failure: Exception | None = None
    with httpx.Client(http2=True, timeout=120, follow_redirects=True) as client:
        for api_key, client_key in _octo_keys(client):
            response = client.get(f"https://{master.HOST}/asset/v2/pub/a/5/v/200001/list/0",
                                  headers={"X-OCTO-KEY": api_key, "X-APP-OCTO-KEY": client_key})
            try:
                response.raise_for_status()
                return _decode(response.content, api_key)
            except httpx.HTTPStatusError as error:
                if response.status_code not in {401, 403}:
                    raise
                failure = error
            except ValueError as error:
                failure = error
    raise RuntimeError("无法使用候选密钥读取国际服 Octo 资源索引") from failure


def load_catalog(path: Path, wanted: Iterable[str] = (), *, refreshable: bool = True,
                 min_revision: int = 0, refresh: bool = False) -> Catalog:
    if not refreshable:
        return Catalog.load(path)
    cached = read_cached(path)
    if (cached is not None and not refresh and cached.revisionId >= min_revision
            and set(wanted) <= cached.names):
        return cached

    status.update("更新游戏资源索引……")
    updated = _fetch()
    with path_lock(path):
        current = read_cached(path)
        if current is not None and updated.revisionId < current.revisionId:
            updated = current
        if updated.revisionId < min_revision:
            raise RuntimeError(f"资源索引版本 {updated.revisionId} 低于卡牌目录版本 {min_revision}")
        if updated is not current:
            write_atomic(path, json_bytes(asdict(updated)))
        return updated
