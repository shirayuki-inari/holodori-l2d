"""Shared filesystem, path and reporting helpers."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
import sys
import unicodedata
import zipfile
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

from filelock import FileLock, Timeout
from platformdirs import user_cache_path


def filename_key(name: str) -> str:
    """Compare portable names across case and Unicode normalization."""
    return unicodedata.normalize("NFC", unicodedata.normalize("NFC", name).casefold())


def is_link(path: Path) -> bool:
    """Detect symlinks and Windows junctions without following them."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    return stat.S_ISLNK(info.st_mode) or getattr(info, "st_reparse_tag", 0) == getattr(
        stat, "IO_REPARSE_TAG_MOUNT_POINT", -1
    )


def has_link(path: Path, *, root: Path | None = None) -> bool:
    """Check the path and each parent below a trusted root."""
    for part in (path, *path.parents):
        if part == root:
            break
        if is_link(part):
            return True
    return False


def _width(text: str) -> int:
    return sum(2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in text)


def _clip(text: str, columns: int) -> str:
    if columns <= 0:
        return ""
    if _width(text) <= columns:
        return text
    while text and _width(text) > columns - 1:
        text = text[:-1]
    return text + "…"


class StatusLine:
    """One terminal line rewritten in place for progress; finished lines are kept.

    When stdout is not a terminal, progress updates are dropped and only
    finished lines are printed, so logs and pipes stay clean.
    """

    def __init__(self) -> None:
        self.prefix = ""
        self._shown = 0

    @staticmethod
    def _stream():
        return sys.stdout

    def _live(self) -> bool:
        try:
            return self._stream().isatty()
        except (AttributeError, ValueError):
            return False

    def update(self, text: str) -> None:
        if not self._live():
            return
        text = _clip(" ".join((self.prefix + text).split()), shutil.get_terminal_size().columns - 1)
        width = _width(text)
        self._stream().write("\r" + text + " " * max(self._shown - width, 0))
        self._stream().flush()
        self._shown = width

    def clear(self) -> None:
        if self._shown and self._live():
            self._stream().write("\r" + " " * self._shown + "\r")
            self._stream().flush()
        self._shown = 0

    def print(self, text: str = "") -> None:
        """Replace the progress line with a permanent one."""
        self.clear()
        print(text, file=self._stream(), flush=True)

    @contextmanager
    def scope(self, prefix: str) -> Iterator[None]:
        """Show ``prefix`` before every update made inside the block."""
        old, self.prefix = self.prefix, prefix + "  "
        try:
            yield
        finally:
            self.prefix = old
            self.clear()


status = StatusLine()


def format_size(size: int) -> str:
    return f"{size / 1024 / 1024:.1f} MB"


def cache_dir(root: Path | None = None) -> Path:
    return root if root is not None else user_cache_path("holodori-l2d", appauthor=False)


def output_dir(root: Path | None = None) -> Path:
    return root or Path.cwd() / "output"


def _extended_windows_path(path: str) -> str:
    if path.startswith(("\\\\?\\", "\\\\.\\")):
        return path
    if path.startswith("\\\\"):
        return "\\\\?\\UNC\\" + path[2:]
    return "\\\\?\\" + path


def filesystem_path(path: Path) -> Path:
    """Use the Windows extended-length namespace for filesystem operations."""
    if os.name == "nt":
        # The namespace requires absolute paths and does not interpret "." or "..".
        return Path(_extended_windows_path(os.path.abspath(path)))
    return path


def without_windows_prefix(path: Path) -> Path:
    """Use the familiar drive or share name in reports."""
    if os.name == "nt":
        value = str(path)
        if value[:8].upper() == "\\\\?\\UNC\\":
            return Path("\\\\" + value[8:])
        if value.startswith("\\\\?\\") and value[5:7] == ":\\":
            return Path(value[4:])
    return path


def use_utf8_stdio() -> None:
    # PowerShell pipes expect UTF-8 even when Python inherited a legacy code page.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")


def json_bytes(value: object) -> bytes:
    return (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def _temporary(directory: Path, mode: int) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    while True:
        path = directory / f".holodori-{uuid4().hex}"
        try:
            descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
        except FileExistsError:
            continue
        os.close(descriptor)
        return path


@contextmanager
def atomic_destination(path: Path, *, mode: int = 0o600) -> Iterator[Path]:
    """Publish a temporary file after the caller finishes writing and validating it."""
    temporary = _temporary(path.parent, mode)
    try:
        yield temporary
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def write_atomic(path: Path, data: bytes | bytearray, *, mode: int = 0o600) -> None:
    with atomic_destination(path, mode=mode) as temporary:
        temporary.write_bytes(data)


def write_checked(path: Path, data: bytes | bytearray, *, force: bool) -> Path:
    """Write ``data`` unless a different file already exists and ``force`` is off."""
    if path.exists():
        if path.read_bytes() == data:
            return path
        if not force:
            raise ValueError(f"输出文件已存在且内容不同（可使用 --force）：{path}")
    write_atomic(path, data, mode=0o666)
    return path


@contextmanager
def path_lock(path: Path, *, timeout: float = -1) -> Iterator[None]:
    """Serialize publishers across processes; the OS releases the lock on exit."""
    path = filesystem_path(path)
    directory = path.parent.resolve() / ".holodori-locks"
    if is_link(directory) or (directory.exists() and not directory.is_dir()):
        raise ValueError(f"写入锁目录不是普通目录：{directory}")
    directory.mkdir(parents=True, exist_ok=True)
    key = hashlib.sha256(filename_key(path.name).encode("utf-8")).hexdigest()
    lock_path = directory / key
    if is_link(lock_path):
        raise ValueError(f"写入锁路径不是普通文件：{lock_path}")
    lock = FileLock(str(lock_path), timeout=timeout)
    try:
        lock.acquire()
    except Timeout as error:
        raise ValueError(f"另一个进程正在写入，请稍后重试：{path}") from error
    try:
        yield
    finally:
        lock.release()


def write_zip(destination: Path, folders: Iterable[Path], extra: dict[str, bytes] | None = None,
              *, force: bool) -> bool:
    """Archive regular files inside each folder and return whether a ZIP was written."""
    target = filesystem_path(destination)
    with path_lock(target):
        if is_link(target) or (target.exists() and not target.is_file()):
            raise ValueError(f"ZIP 输出路径不是普通文件：{destination}")
        if target.exists() and not force:
            return False
        with atomic_destination(target, mode=0o666) as temporary, zipfile.ZipFile(temporary, "w", zipfile.ZIP_DEFLATED) as archive:
            for name, data in (extra or {}).items():
                archive.writestr(name, data)
            for source in map(filesystem_path, folders):
                folder = source.resolve()
                if is_link(source) or not source.is_dir():
                    raise ValueError(f"ZIP 来源不是普通目录：{source}")
                for path in sorted(folder.rglob("*")):
                    if path.is_file() and not has_link(path, root=folder):
                        archive.write(path, f"{folder.name}/{path.relative_to(folder).as_posix()}")
    return True


def summarize(results: list[dict]) -> dict:
    failed = sum(item["status"] == "error" for item in results)
    return {"total": len(results), "succeeded": len(results) - failed, "failed": failed, "results": results}


def display_path(path: str | Path) -> str:
    """Show paths under the working directory relative to it, others in full."""
    path = without_windows_prefix(Path(path))
    try:
        return str(path.relative_to(Path.cwd()))
    except ValueError:
        return str(path)


def report_item(label: str, item: dict) -> None:
    """Print one finished download as a single line."""
    if item["status"] == "ok":
        result = item.get("result") or {}
        notes = "；".join(result.get("notes", []))
        where = display_path(result["output_dir"]) if "output_dir" in result else ""
        status.print(f"{label}  已保存 {where}" + (f"（{notes}）" if notes else ""))
    else:
        status.print(f"{label}  失败：{item['error']}")


def report_summary(summary: dict) -> None:
    if summary["total"] > 1:
        status.print(f"完成：成功 {summary['succeeded']}，失败 {summary['failed']}。")
