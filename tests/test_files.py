"""Tests for the folder-walking helpers."""

import os
import sys
from pathlib import Path

import pytest

from numbered_copies.files import find_dirs, find_files, format_size_bytes

if sys.platform == "win32":
    import _winapi


@pytest.fixture
def nested_folder(tmp_path: Path) -> Path:
    """Create a real nested folder of empty files for the folder-walk tests.

    Args:
        tmp_path: Pytest's temporary folder, which becomes the root of the layout.

    Returns:
        Path: The root of the nested folder, which is `tmp_path` itself.

    Notes:
        The layout, with the depth of each folder below the root::

            tmp_path/
            ├── root_file.txt
            ├── root_script.py
            ├── root_image.jpg
            ├── folder_a/  (Depth 1)
            │   ├── a_file.txt
            │   ├── a_image.png
            │   └── folder_b/  (Depth 2)
            │       ├── b_file.txt
            │       ├── b_script.PY (Mixed case extension)
            │       └── folder_c/  (Depth 3)
            │           └── c_file.log
            └── folder_x/ (Depth 1)
                └── x_file.txt
    """
    # Root files
    (tmp_path / "root_file.txt").touch()
    (tmp_path / "root_script.py").touch()
    (tmp_path / "root_image.jpg").touch()

    # Depth 1
    folder_a = tmp_path / "folder_a"
    folder_a.mkdir()
    (folder_a / "a_file.txt").touch()
    (folder_a / "a_image.png").touch()

    folder_x = tmp_path / "folder_x"
    folder_x.mkdir()
    (folder_x / "x_file.txt").touch()

    # Depth 2
    folder_b = folder_a / "folder_b"
    folder_b.mkdir()
    (folder_b / "b_file.txt").touch()
    (folder_b / "b_script.PY").touch()

    # Depth 3
    folder_c = folder_b / "folder_c"
    folder_c.mkdir()
    (folder_c / "c_file.log").touch()

    return tmp_path


# --- Extensions, name patterns, depth, case, and return type --------------------------------


def test_find_files_depth_zero(nested_folder: Path) -> None:
    """Test finding files with depth=0 (root only)."""
    # Should find 3 files in root: .txt, .py, .jpg
    files = find_files(nested_folder, extensions=["txt", "py", "jpg"], depth=0)
    assert len(files) == 3
    assert any("root_file.txt" in f for f in files)
    assert any("root_script.py" in f for f in files)
    assert any("root_image.jpg" in f for f in files)

    # Should NOT find files in subdirectories
    assert not any("a_file.txt" in f for f in files)


def test_find_files_depth_one(nested_folder: Path) -> None:
    """Test finding files with depth=1 (root + immediate subdirs)."""
    # Root: root_file.txt
    # folder_a: a_file.txt
    # folder_x: x_file.txt
    # folder_b (depth 2): b_file.txt -> Should NOT be found
    files = find_files(nested_folder, extensions=["txt"], depth=1)

    filenames = [Path(f).name for f in files]
    assert "root_file.txt" in filenames
    assert "a_file.txt" in filenames
    assert "x_file.txt" in filenames
    assert "b_file.txt" not in filenames


def test_find_files_depth_unlimited(nested_folder: Path) -> None:
    """Test finding files with depth=None (recursive)."""
    files = find_files(nested_folder, extensions=["txt"], depth=None)
    filenames = [Path(f).name for f in files]

    assert "root_file.txt" in filenames
    assert "a_file.txt" in filenames
    assert "x_file.txt" in filenames
    assert "b_file.txt" in filenames


def test_find_files_depth_negative(nested_folder: Path) -> None:
    """Test that negative depth behaves like infinite depth."""
    # Negative depth should act as "unlimited" (or at least filter nothing out)
    files = find_files(nested_folder, extensions=["txt"], depth=-1)
    filenames = [Path(f).name for f in files]

    assert len(files) == 4  # root, a, x, b
    assert "b_file.txt" in filenames


def test_find_files_pattern_matching(nested_folder: Path) -> None:
    """Test pattern matching with depth control."""
    # Pattern *_file.txt
    # Depth 2 should catch root, a, and b.
    files = find_files(nested_folder, name_patterns="*_file.txt", depth=2)
    filenames = [Path(f).name for f in files]

    assert "root_file.txt" in filenames
    assert "a_file.txt" in filenames
    assert "b_file.txt" in filenames
    assert "c_file.log" not in filenames  # Wrong extension/pattern


def test_find_files_case_sensitivity(nested_folder: Path) -> None:
    """Test case sensitivity."""
    # b_script.PY exists at depth 2

    # Case insensitive (default)
    files_insensitive = find_files(
        nested_folder, extensions=["py"], depth=None, case_sensitive=False
    )
    filenames_insensitive = [Path(f).name for f in files_insensitive]
    assert "root_script.py" in filenames_insensitive
    assert "b_script.PY" in filenames_insensitive

    # Case sensitive
    files_sensitive = find_files(nested_folder, extensions=["py"], depth=None, case_sensitive=True)
    filenames_sensitive = [Path(f).name for f in files_sensitive]
    assert "root_script.py" in filenames_sensitive
    assert "b_script.PY" not in filenames_sensitive


def test_find_files_as_path(nested_folder: Path) -> None:
    """Test return type as Path objects."""
    files = find_files(nested_folder, extensions=["txt"], depth=0, as_path=True)
    assert len(files) > 0
    assert isinstance(files[0], Path)


def test_find_files_required_args(nested_folder: Path) -> None:
    """Test that at least one filter argument is required."""
    with pytest.raises(ValueError, match="At least one of"):
        find_files(nested_folder)


# --- Unresolved paths, excluded folders, links, and unlistable folders ----------------------


def test_find_files_unresolved_paths_keep_walked_prefix(nested_folder: Path) -> None:
    """With ``resolve=False`` the returned paths start with the folder exactly as given."""
    walked = nested_folder / "folder_a" / ".." / "folder_x"

    files = find_files(walked, name_patterns="*", resolve=False, as_path=True)

    assert files == [walked / "x_file.txt"]


def test_find_files_exclude_dirs_prunes_subtree(nested_folder: Path) -> None:
    """An excluded folder name hides that folder and everything below it."""
    files = find_files(nested_folder, extensions="txt", exclude_dirs=["folder_b"])
    filenames = sorted(Path(f).name for f in files)

    assert filenames == ["a_file.txt", "root_file.txt", "x_file.txt"]


def test_find_files_exclude_dirs_accepts_glob_patterns(nested_folder: Path) -> None:
    """Excluded folder names are glob patterns, matched case-insensitively by default."""
    files = find_files(nested_folder, name_patterns="*", exclude_dirs=["FOLDER_*"])
    filenames = sorted(Path(f).name for f in files)

    assert filenames == ["root_file.txt", "root_image.jpg", "root_script.py"]


def test_find_files_does_not_follow_dir_links_when_disabled(nested_folder: Path) -> None:
    """With ``followlinks=False`` neither symlinks nor Windows junctions are walked into."""
    _make_dir_link(nested_folder / "link_to_x", nested_folder / "folder_x")

    followed = find_files(nested_folder, name_patterns="x_file.txt", resolve=False)
    not_followed = find_files(
        nested_folder, name_patterns="x_file.txt", followlinks=False, resolve=False
    )

    assert len(followed) == 2
    assert not_followed == [str(nested_folder / "folder_x" / "x_file.txt")]


def test_find_dirs_lists_nested_dirs_and_respects_exclude(nested_folder: Path) -> None:
    """`find_dirs` lists every folder below the root, minus excluded subtrees."""
    dirs = find_dirs(nested_folder, resolve=False)
    without_b = find_dirs(nested_folder, resolve=False, exclude_dirs=["folder_b"])

    root = nested_folder
    assert dirs == sorted(
        [
            root / "folder_a",
            root / "folder_a" / "folder_b",
            root / "folder_a" / "folder_b" / "folder_c",
            root / "folder_x",
        ]
    )
    assert without_b == [root / "folder_a", root / "folder_x"]


def test_onerror_receives_unlistable_dir(tmp_path: Path) -> None:
    """A folder that cannot be listed is reported through `onerror` instead of vanishing."""
    errors: list[OSError] = []

    files = find_files(tmp_path / "missing", name_patterns="*", onerror=errors.append)

    assert files == []
    assert len(errors) == 1
    assert isinstance(errors[0], FileNotFoundError)


def test_format_size_bytes_auto() -> None:
    """Sizes are shown in the largest binary unit with two decimals."""
    assert format_size_bytes(0) == "0B"
    assert format_size_bytes(512) == "512.0 B"
    assert format_size_bytes(49427) == "48.27 KB"
    assert format_size_bytes(5 * 1024**2) == "5.0 MB"


def _make_dir_link(link: Path, target: Path) -> str:
    """Create a directory link at `link` pointing to `target`, or skip the test.

    On Windows this is a junction, which `os.walk` walks into even with
    ``followlinks=False``; elsewhere it is a symlink.

    Args:
        link: Path of the link to create.
        target: Existing directory the link points to.

    Returns:
        str: The kind of link created, ``"junction"`` or ``"symlink"``.
    """
    if sys.platform == "win32":
        _winapi.CreateJunction(str(target), str(link))
        return "junction"
    try:
        os.symlink(target, link, target_is_directory=True)
    except OSError as error:  # pragma: no cover - depends on platform privileges
        pytest.skip(f"cannot create a directory symlink here: {error}")
    return "symlink"
