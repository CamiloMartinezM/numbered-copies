"""Tests for the folder-walking helpers."""

import os
import sys
from pathlib import Path
from typing import Literal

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


# --- Extensions, name patterns, depth, case, sorting, and return type -------------------------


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


def test_find_files_extensions_with_and_without_leading_dot(nested_folder: Path) -> None:
    """An extension matches the same files whether or not it is given with its dot."""
    expected = ["a_image.png", "root_image.jpg"]

    for extension in ("png", ".png"):
        files = find_files(nested_folder, extensions=[extension, ".jpg"])
        assert sorted(Path(f).name for f in files) == expected

    assert [Path(f).name for f in find_files(nested_folder, extensions=".log")] == ["c_file.log"]


def test_find_files_accepts_a_list_of_name_patterns(nested_folder: Path) -> None:
    """A file matching any pattern in the list is found."""
    files = find_files(nested_folder, name_patterns=["root_*.py", "x_*", "*.log"])

    assert sorted(Path(f).name for f in files) == ["c_file.log", "root_script.py", "x_file.txt"]


def test_find_files_extensions_and_name_patterns_must_both_match(nested_folder: Path) -> None:
    """With extensions and name patterns together, a file needs to match both."""
    by_pattern = find_files(nested_folder, name_patterns="a_*")
    by_extension = find_files(nested_folder, extensions="txt")
    both = find_files(nested_folder, extensions="txt", name_patterns="a_*")

    assert sorted(Path(f).name for f in by_pattern) == ["a_file.txt", "a_image.png"]
    assert sorted(Path(f).name for f in by_extension) == [
        "a_file.txt",
        "b_file.txt",
        "root_file.txt",
        "x_file.txt",
    ]
    assert [Path(f).name for f in both] == ["a_file.txt"]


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


def test_find_files_name_patterns_follow_case_sensitive(tmp_path: Path) -> None:
    """Name patterns ignore case by default and match case exactly under ``case_sensitive``."""
    (tmp_path / "Report_A.TXT").touch()
    (tmp_path / "report_b.txt").touch()

    insensitive = find_files(tmp_path, name_patterns="REPORT_*")
    sensitive = find_files(tmp_path, name_patterns="report_*", case_sensitive=True)
    sensitive_list = find_files(
        tmp_path, name_patterns=["REPORT_*", "Report_*"], case_sensitive=True
    )

    assert [Path(f).name for f in insensitive] == ["Report_A.TXT", "report_b.txt"]
    assert [Path(f).name for f in sensitive] == ["report_b.txt"]
    assert [Path(f).name for f in sensitive_list] == ["Report_A.TXT"]


def test_find_files_returns_sorted_paths(nested_folder: Path) -> None:
    """Paths come back sorted, although the walk reaches the root files before the subfolders."""
    files = find_files(nested_folder, extensions="txt")

    assert [Path(f).name for f in files] == [
        "a_file.txt",
        "b_file.txt",
        "x_file.txt",
        "root_file.txt",
    ]
    assert files == sorted(files)


def test_find_files_as_path(nested_folder: Path) -> None:
    """Test return type as Path objects."""
    files = find_files(nested_folder, extensions=["txt"], depth=0, as_path=True)
    assert len(files) > 0
    assert isinstance(files[0], Path)


def test_find_files_required_args(nested_folder: Path) -> None:
    """Test that at least one filter argument is required."""
    with pytest.raises(ValueError, match="At least one of"):
        find_files(nested_folder)


def test_find_files_empty_filter_lists_match_nothing(nested_folder: Path) -> None:
    """An empty list of extensions or name patterns matches no file, alone or with the other."""
    assert find_files(nested_folder, extensions=[]) == []
    assert find_files(nested_folder, name_patterns=[]) == []
    assert find_files(nested_folder, extensions=[], name_patterns="*") == []
    assert find_files(nested_folder, extensions="txt", name_patterns=[]) == []

    # A single "*" pattern is not an empty filter: it still finds every file.
    assert len(find_files(nested_folder, name_patterns="*")) == 9


# --- Resolved and unresolved paths, excluded folders, links, and unlistable folders ---------


def test_find_files_unresolved_paths_keep_walked_prefix(nested_folder: Path) -> None:
    """With ``resolve=False`` the returned paths start with the folder exactly as given."""
    walked = nested_folder / "folder_a" / ".." / "folder_x"

    files = find_files(walked, name_patterns="*", resolve=False, as_path=True)

    assert files == [walked / "x_file.txt"]


def test_find_files_resolved_paths_are_absolute_without_dot_dot(nested_folder: Path) -> None:
    """With ``resolve=True``, the default, a folder given through ``..`` yields clean paths."""
    walked = nested_folder / "folder_a" / ".." / "folder_x"

    files = find_files(walked, name_patterns="*", resolve=True, as_path=True)
    by_default = find_files(walked, name_patterns="*")

    assert files == [nested_folder.resolve() / "folder_x" / "x_file.txt"]
    assert files[0].is_absolute()
    assert by_default == [str(files[0])]


def test_find_files_resolve_reports_linked_files_at_their_real_location(
    nested_folder: Path,
) -> None:
    """With ``resolve=True`` a file reached through a link is reported where it really is."""
    _make_dir_link(nested_folder / "link_to_x", nested_folder / "folder_x")

    files = find_files(nested_folder, name_patterns="x_file.txt", as_path=True)

    assert nested_folder.resolve() / "folder_x" / "x_file.txt" in files
    assert not any("link_to_x" in f.parts for f in files)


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


def test_find_files_exclude_dirs_follow_case_sensitive(nested_folder: Path) -> None:
    """Excluded folder names ignore case by default and match it exactly if ``case_sensitive``."""
    (nested_folder / "Mixed").mkdir()
    (nested_folder / "Mixed" / "m_file.txt").touch()

    insensitive = find_files(nested_folder, name_patterns="m_*", exclude_dirs=["MIXED"])
    sensitive_miss = find_files(
        nested_folder, name_patterns="m_*", exclude_dirs=["mixed"], case_sensitive=True
    )
    sensitive_hit = find_files(
        nested_folder, name_patterns="m_*", exclude_dirs=["Mixed"], case_sensitive=True
    )

    assert insensitive == []
    assert [Path(f).name for f in sensitive_miss] == ["m_file.txt"]
    assert sensitive_hit == []


def test_find_files_does_not_follow_dir_links_when_disabled(nested_folder: Path) -> None:
    """With ``followlinks=False`` neither symlinks nor Windows junctions are walked into."""
    _make_dir_link(nested_folder / "link_to_x", nested_folder / "folder_x")

    followed = find_files(nested_folder, name_patterns="x_file.txt", resolve=False)
    not_followed = find_files(
        nested_folder, name_patterns="x_file.txt", followlinks=False, resolve=False
    )

    assert len(followed) == 2
    assert not_followed == [str(nested_folder / "folder_x" / "x_file.txt")]


def test_onerror_receives_unlistable_dir(tmp_path: Path) -> None:
    """A folder that cannot be listed is reported through `onerror` instead of vanishing."""
    errors: list[OSError] = []

    files = find_files(tmp_path / "missing", name_patterns="*", onerror=errors.append)

    assert files == []
    assert len(errors) == 1
    assert isinstance(errors[0], FileNotFoundError)


def test_find_files_skips_unlistable_dir_silently_by_default(tmp_path: Path) -> None:
    """Without an `onerror` callback an unlistable folder is skipped and nothing is raised."""
    assert find_files(tmp_path / "missing", name_patterns="*") == []


# --- find_dirs: name patterns, depth, case, links, resolved paths, and errors ---------------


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


def test_find_dirs_name_patterns_single_and_list(nested_folder: Path) -> None:
    """A single pattern or a list of patterns selects the folders whose names match."""
    root = nested_folder

    single = find_dirs(root, name_patterns="folder_[ab]", resolve=False)
    several = find_dirs(root, name_patterns=["folder_x", "folder_c"], resolve=False)

    assert single == [root / "folder_a", root / "folder_a" / "folder_b"]
    assert several == [root / "folder_a" / "folder_b" / "folder_c", root / "folder_x"]


@pytest.mark.parametrize(
    ("depth", "expected"),
    [
        (0, []),
        (1, ["folder_a", "folder_x"]),
        (2, ["folder_a", "folder_a/folder_b", "folder_x"]),
        (-1, ["folder_a", "folder_a/folder_b", "folder_a/folder_b/folder_c", "folder_x"]),
        (None, ["folder_a", "folder_a/folder_b", "folder_a/folder_b/folder_c", "folder_x"]),
    ],
)
def test_find_dirs_depth_limit(
    nested_folder: Path, depth: int | None, expected: list[str]
) -> None:
    """Only folders up to `depth` levels below the root are listed; -1 and None mean no limit."""
    dirs = find_dirs(nested_folder, depth=depth, resolve=False)

    assert dirs == [nested_folder / name for name in expected]


def test_find_dirs_case_sensitivity(nested_folder: Path) -> None:
    """Folder name patterns ignore case by default and match it exactly with ``case_sensitive``."""
    reports = nested_folder / "Reports"
    reports.mkdir()

    insensitive = find_dirs(nested_folder, name_patterns="REPORTS", resolve=False)
    lowered = find_dirs(nested_folder, name_patterns="reports", resolve=False)
    sensitive_miss = find_dirs(
        nested_folder, name_patterns="reports", case_sensitive=True, resolve=False
    )
    sensitive_hit = find_dirs(
        nested_folder, name_patterns="Reports", case_sensitive=True, resolve=False
    )

    assert insensitive == [reports]
    assert lowered == [reports]
    assert sensitive_miss == []
    assert sensitive_hit == [reports]


def test_find_dirs_follows_dir_links_by_default_and_not_when_disabled(nested_folder: Path) -> None:
    """Linked folders are listed and walked into by default; with ``followlinks=False`` neither."""
    root = nested_folder
    _make_dir_link(root / "link_to_a", root / "folder_a")

    followed = find_dirs(root, name_patterns="*", resolve=False)
    not_followed = find_dirs(root, name_patterns="*", followlinks=False, resolve=False)

    assert root / "link_to_a" in followed
    assert root / "link_to_a" / "folder_b" in followed
    assert root / "link_to_a" / "folder_b" / "folder_c" in followed
    assert not_followed == sorted(
        [
            root / "folder_a",
            root / "folder_a" / "folder_b",
            root / "folder_a" / "folder_b" / "folder_c",
            root / "folder_x",
        ]
    )


def test_find_dirs_resolved_paths_are_absolute_without_dot_dot(nested_folder: Path) -> None:
    """With ``resolve=True``, the default, a folder given through ``..`` yields clean paths."""
    walked = nested_folder / "folder_x" / ".." / "folder_a"

    dirs = find_dirs(walked, resolve=True)
    by_default = find_dirs(walked)

    resolved_root = nested_folder.resolve()
    assert dirs == [
        resolved_root / "folder_a" / "folder_b",
        resolved_root / "folder_a" / "folder_b" / "folder_c",
    ]
    assert all(d.is_absolute() for d in dirs)
    assert by_default == dirs


def test_find_dirs_resolve_reports_linked_dirs_at_their_real_location(
    nested_folder: Path,
) -> None:
    """With ``resolve=True`` a linked folder is reported where it really is."""
    _make_dir_link(nested_folder / "link_to_a", nested_folder / "folder_a")

    dirs = find_dirs(nested_folder)

    assert nested_folder.resolve() / "folder_a" in dirs
    assert not any("link_to_a" in d.parts for d in dirs)


def test_find_dirs_onerror_receives_unlistable_dir(tmp_path: Path) -> None:
    """`find_dirs` reports a folder that cannot be listed through `onerror`."""
    errors: list[OSError] = []

    dirs = find_dirs(tmp_path / "missing", onerror=errors.append)

    assert dirs == []
    assert len(errors) == 1
    assert isinstance(errors[0], FileNotFoundError)


# --- Sizes: units, styles, zero, negative sizes, and unit boundaries ------------------------


def test_format_size_bytes_auto() -> None:
    """Sizes are shown in the largest binary unit with two decimals."""
    assert format_size_bytes(0) == "0B"
    assert format_size_bytes(512) == "512.0 B"
    assert format_size_bytes(49427) == "48.27 KB"
    assert format_size_bytes(5 * 1024**2) == "5.0 MB"


@pytest.mark.parametrize(
    ("size_bytes", "expected"),
    [
        (1024**5, "1024.0 TB"),
        (5 * 1024**5, "5120.0 TB"),
        (1024**6, "1048576.0 TB"),
    ],
)
def test_format_size_bytes_auto_stops_at_terabytes(size_bytes: int, expected: str) -> None:
    """Sizes of 1 PiB and more stay in TB instead of running out of units."""
    assert format_size_bytes(size_bytes) == expected


@pytest.mark.parametrize(
    ("size_bytes", "expected"),
    [
        (1024, "1.0 KB"),
        (1024**2, "1.0 MB"),
        (1024**3, "1.0 GB"),
        (1024**4, "1.0 TB"),
        (1023, "1023.0 B"),
    ],
)
def test_format_size_bytes_auto_exact_unit_boundary_picks_the_higher_unit(
    size_bytes: int, expected: str
) -> None:
    """A size of exactly 1024 of a unit is shown in the next unit up; one byte less is not."""
    assert format_size_bytes(size_bytes) == expected


@pytest.mark.parametrize(
    ("size_bytes", "expected"),
    [
        (1024**2 - 1, "1.0 MB"),
        (1024**3 - 1, "1.0 GB"),
        (1024**4 - 1, "1.0 TB"),
        (1024**2 - 1024, "1023.0 KB"),
    ],
)
def test_format_size_bytes_auto_moves_up_when_rounding_reaches_1024(
    size_bytes: int, expected: str
) -> None:
    """A size that rounds to 1024 of a unit is shown in the next unit up."""
    assert format_size_bytes(size_bytes) == expected


@pytest.mark.parametrize(
    ("size_bytes", "expected"),
    [
        (0, "0.0000 MB (0.0000 GB)"),
        (5 * 1024**2, "5.0000 MB (0.0049 GB)"),
        (3 * 1024**3, "3,072.0000 MB (3.0000 GB)"),
    ],
)
def test_format_size_bytes_detailed(size_bytes: int, expected: str) -> None:
    """The detailed style always shows MB and GB with four decimals and thousands separators."""
    assert format_size_bytes(size_bytes, style="detailed") == expected


@pytest.mark.parametrize(
    ("size_bytes", "expected"),
    [
        (0, "0 bytes (0.0000 GiB)"),
        (123456, "123456 bytes (0.0001 GiB)"),
        (3 * 1024**3, "3221225472 bytes (3.0000 GiB)"),
    ],
)
def test_format_size_bytes_bytes_and_gib(size_bytes: int, expected: str) -> None:
    """The bytes-and-GiB style shows the exact byte count and the GiB with four decimals."""
    assert format_size_bytes(size_bytes, style="bytes_and_gib") == expected


@pytest.mark.parametrize(
    ("style", "expected"),
    [
        ("auto", "0B"),
        ("detailed", "0.0000 MB (0.0000 GB)"),
        ("bytes_and_gib", "0 bytes (0.0000 GiB)"),
    ],
)
def test_format_size_bytes_clamps_negative_sizes_to_zero(
    style: Literal["auto", "detailed", "bytes_and_gib"], expected: str
) -> None:
    """A negative size is shown as zero in every style."""
    assert format_size_bytes(-1, style=style) == expected
    assert format_size_bytes(-(3 * 1024**3), style=style) == expected


def _make_dir_link(link: Path, target: Path) -> None:
    """Create a directory link at `link` pointing to `target`, or skip the test.

    On Windows this is a junction, which `os.walk` walks into even with
    ``followlinks=False``; elsewhere it is a symlink.

    Args:
        link: Path of the link to create.
        target: Existing directory the link points to.
    """
    if sys.platform == "win32":
        _winapi.CreateJunction(str(target), str(link))
        return
    try:
        os.symlink(target, link, target_is_directory=True)
    except OSError as error:  # pragma: no cover - depends on platform privileges
        pytest.skip(f"cannot create a directory symlink here: {error}")
