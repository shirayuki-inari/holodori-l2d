import os
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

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
