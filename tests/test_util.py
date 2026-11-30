import os
from pathlib import Path

import pytest

from holodori_l2d.util import filesystem_path, without_windows_prefix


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
