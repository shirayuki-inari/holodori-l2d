import os
import subprocess
import sys
import zipfile
from io import StringIO
from pathlib import Path

import pytest

from holodori_l2d import util
from holodori_l2d.publication import publish_files
from holodori_l2d.util import filesystem_path, path_lock, without_windows_prefix, write_zip


@pytest.mark.skipif(os.name != "nt", reason="Windows path namespaces")
@pytest.mark.parametrize("original, extended", [
    (r"C:\folder\model", r"\\?\C:\folder\model"),
    (r"\\server\share\folder", r"\\?\UNC\server\share\folder"),
])
def test_windows_filesystem_path_round_trip(original, extended):
    original = Path(original)
    extended = Path(extended)
    assert filesystem_path(original) == extended
    assert filesystem_path(extended) == extended
    assert without_windows_prefix(extended) == original


def test_zip_skips_external_file_links_and_preserves_existing_archive(tmp_path):
    folder = tmp_path / "model"
    folder.mkdir()
    (folder / "model.moc3").write_bytes(b"model")
    outside = tmp_path / "outside.txt"
    outside.write_text("local data", encoding="utf-8")
    try:
        (folder / "external.txt").symlink_to(outside)
    except OSError:
        pytest.skip("file symlinks are unavailable")

    archive = tmp_path / "out.zip"
    assert write_zip(archive, [folder], force=False)
    with zipfile.ZipFile(archive) as output:
        assert output.namelist() == ["model/model.moc3"]
    original = archive.read_bytes()
    (folder / "model.moc3").write_bytes(b"changed")
    assert not write_zip(archive, [folder], force=False)
    assert archive.read_bytes() == original
    occupied = tmp_path / "directory.zip"
    occupied.mkdir()
    with pytest.raises(ValueError, match="不是普通文件"):
        write_zip(occupied, [folder], force=False)


def test_output_lock_releases_when_process_exits_without_cleanup(tmp_path):
    output = tmp_path / "output"
    script = (
        "import os, sys; from pathlib import Path; from holodori_l2d.util import path_lock; "
        "lock = path_lock(Path(sys.argv[1]), timeout=0); lock.__enter__(); os._exit(0)"
    )
    subprocess.run([sys.executable, "-c", script, str(output)], check=True, timeout=10)
    with path_lock(output, timeout=0):
        assert not output.exists()


def test_publish_accepts_case_insensitive_paths(tmp_path):
    destination = tmp_path / "model"
    (destination / "Expressions").mkdir(parents=True)
    original = destination / "Expressions" / "Smile.json"
    original.write_text("old")
    name = "expressions/smile.json"
    if not (destination / name).is_file():
        pytest.skip("case-insensitive filesystem required")
    staged = tmp_path / "staged"
    (staged / name).parent.mkdir(parents=True)
    (staged / name).write_text("new")
    publish_files(staged, destination, [name], force=True)
    assert original.read_text() == "new"


def test_publish_rejects_symlinked_output_subdirectory(tmp_path):
    destination = tmp_path / "model"
    destination.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    try:
        (destination / "expressions").symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("directory symlinks are unavailable")
    staged = tmp_path / "staged"
    (staged / "expressions").mkdir(parents=True)
    (staged / "expressions" / "smile.json").write_text("new")
    with pytest.raises(ValueError, match="不是普通文件"):
        publish_files(staged, destination, ["expressions/smile.json"], force=True)
    assert not list(outside.iterdir())


@pytest.mark.skipif(os.name == "nt", reason="POSIX file modes and umask")
def test_exported_files_and_archives_respect_umask(tmp_path):
    folder = tmp_path / "model"
    model = folder / "model.moc3"
    archive = tmp_path / "out.zip"
    cache = tmp_path / "cache.json"
    previous = os.umask(0o027)
    try:
        util.write_checked(model, b"model", force=False)
        util.write_zip(archive, [folder], force=False)
        util.write_atomic(cache, b"{}")
    finally:
        os.umask(previous)
    assert model.stat().st_mode & 0o777 == 0o640
    assert archive.stat().st_mode & 0o777 == 0o640
    assert cache.stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize("columns", [1, 20])
def test_status_line_does_not_wrap_multiline_text(monkeypatch, columns):
    terminal = StringIO()
    monkeypatch.setattr(terminal, "isatty", lambda: True)
    monkeypatch.setattr(util.StatusLine, "_stream", staticmethod(lambda: terminal))
    monkeypatch.setattr(util.shutil, "get_terminal_size", lambda: os.terminal_size((columns, 10)))
    status = util.StatusLine()
    with status.scope("first\nsecond"):
        status.update("third\rfourth")
    assert "\n" not in terminal.getvalue()
    if columns == 1:
        assert terminal.getvalue() == "\r"
    else:
        assert "first second third…" in terminal.getvalue()
