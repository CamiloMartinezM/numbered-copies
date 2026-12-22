"""Tests for the command line, run through the real cyclopts app."""

import hashlib
import io
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
from collections.abc import Iterator, Sequence
from itertools import pairwise
from pathlib import Path
from typing import Any
from unittest.mock import Mock, sentinel

import pytest
from cyclopts import CycloptsError
from PIL import Image
from rich.console import Console, ConsoleDimensions
from rich.prompt import Confirm

from numbered_copies import cleanup, cli, copies, fileops, rules
from numbered_copies.cli import app
from numbered_copies.compare import compare_folders
from numbered_copies.copies import ScanResult, scan_folder
from numbered_copies.rules import check_folder, fingerprint, format_time
from scripts import make_demo as demo
from tests.helpers import (
    T0,
    before_first_call,
    capitalized_root_and_backup,
    deny_path,
    make_dangling_link,
    make_folder_link,
    make_hard_link,
)
from tests.helpers import run_cli as _run
from tests.helpers import text_ladder as _ladder

# Local time to the minute; the seconds are exact in every time zone (offsets are whole minutes).
MINUTE_STAMP = r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}"

# Root ignores file permissions, so a test that needs a file nobody can read cannot fail for it.
posix_permissions = pytest.mark.skipif(
    sys.platform == "win32" or os.geteuid() == 0,
    reason="needs POSIX file permissions, which Windows and root do not have",
)


@pytest.fixture
def root(tmp_path: Path) -> Path:
    """A scanned folder kept apart from backup and report files."""
    folder = tmp_path / "synced"
    folder.mkdir()
    return folder


@pytest.fixture
def read_only_file(tmp_path: Path) -> Iterator[Path]:
    """An existing file that cannot be written, as a read-only report would be.

    Args:
        tmp_path: Pytest's temporary folder.

    Yields:
        Path: The file.
    """
    path = tmp_path / "read-only.txt"
    path.touch()
    path.chmod(stat.S_IREAD)
    try:
        if os.access(path, os.W_OK):
            pytest.skip("this account writes to read-only files (root)")
        yield path
    finally:
        path.chmod(stat.S_IREAD | stat.S_IWRITE)


@pytest.fixture
def wide_console(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make the console so wide that no printed line or table cell wraps.

    Args:
        monkeypatch: Pytest's monkeypatch fixture.
    """
    monkeypatch.setattr(Console, "size", property(lambda _self: ConsoleDimensions(400, 25)))


def test_scan_lists_groups_without_reading_content(
    root: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """`scan` reports groups from metadata alone and never opens a file."""
    _ladder(root, "a.md", ["a", "ab"])

    def refuse_open(*args: object, **kwargs: object) -> None:
        """Fail the test if anything opens a file.

        Args:
            *args: Ignored.
            **kwargs: Ignored.

        Raises:
            AssertionError: Always.
        """
        raise AssertionError("scan opened a file")

    monkeypatch.setattr(Path, "open", refuse_open)
    monkeypatch.setattr(fileops, "open_regular_file", refuse_open)

    assert _run("scan", root) == 0
    assert "a.md" in capsys.readouterr().out


@pytest.mark.parametrize("command", ["scan", "check", "clean"])
@pytest.mark.parametrize("folder", ["link", "link/notes", "link/../notes"])
def test_linked_source_is_refused_before_scanning(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    wide_console: None,
    command: str,
    folder: str,
) -> None:
    """Reject a junction or symlink before a parent step can select a different tree."""
    work, archive = tmp_path / "work", tmp_path / "archive"
    project = archive / "project"
    files = _ladder(work / "notes", "local.md", ["local\n", "local\nedit\n"])
    files += _ladder(archive / "notes", "remote.md", ["remote\n", "remote\nedit\n"])
    files += _ladder(project / "notes", "nested.md", ["nested\n", "nested\nedit\n"])
    make_folder_link(work / "link", project)
    before = {path: path.read_bytes() for path in files}
    monkeypatch.chdir(work)
    scan = Mock(wraps=scan_folder)
    monkeypatch.setattr(cli, "scan_folder", scan)
    questions = _record_confirmations(monkeypatch, answer=True)
    backup = tmp_path / "backup"
    options = ["--apply", "--backup-dir", str(backup)] if command == "clean" else []

    with pytest.raises(SystemExit) as stopped:
        app([command, folder, *options], result_action="sys_exit")

    assert stopped.value.code == 2
    assert "without links" in capsys.readouterr().err
    scan.assert_not_called()
    assert not questions
    assert not backup.exists()
    assert {path: path.read_bytes() for path in files} == before


@pytest.mark.parametrize("command", ["clean", "compare"])
@pytest.mark.parametrize(
    "destination", ["link", "link/new", "link/../backup", "missing/../link/../backup"]
)
def test_linked_backup_is_refused_before_reading_notes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command: str, destination: str
) -> None:
    """Neither an empty linked backup nor a link hidden by .. can redirect recovery files."""
    work, archive = tmp_path / "work", tmp_path / "archive"
    project = archive / "project"
    project.mkdir(parents=True)
    vault, mirror = work / "vault", work / "mirror"
    files = _ladder(vault, "note.md", ["old\n"])
    files += _ladder(mirror, "note.md", ["old\n", "old\nnew\n"])
    make_folder_link(work / "link", project)
    before = {path: path.read_bytes() for path in files}
    questions = _record_confirmations(monkeypatch, answer=True)
    args: tuple[str | Path, ...]
    if command == "clean":
        args = ("clean", mirror)
        read = Mock(wraps=scan_folder)
        monkeypatch.setattr(cli, "scan_folder", read)
    else:
        args = ("compare", vault, mirror, "--restore", "note.md")
        read = Mock(wraps=compare_folders)
        monkeypatch.setattr(cli, "compare_folders", read)

    assert _run(*args, "--apply", "--backup-dir", work / destination) == 2

    read.assert_not_called()
    assert not questions
    assert not list(project.iterdir())
    assert not (work / "missing").exists()
    assert not (work / "backup").exists()
    assert not (archive / "backup").exists()
    assert {path: path.read_bytes() for path in files} == before


def test_relative_folders_with_ordinary_parent_traversal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ordinary parent steps still work for scans and new nested backup folders."""
    (tmp_path / "work").mkdir()
    plain, copy = _ladder(tmp_path / "notes", "a.md", ["old\n", "old\nnew\n"])
    _ladder(tmp_path / "vault", "a.md", ["old\n"])
    monkeypatch.chdir(tmp_path)
    source = Path("work/../notes")
    backups = Path("work/../new")

    assert _run("scan", source) == 0
    assert _run("check", source) == 0
    restore = ("compare", "vault", source, "--restore", "a.md")
    assert _run(*restore, "--apply", "--yes", "--backup-dir", backups / "restore") == 0
    assert _run("clean", source, "--apply", "--yes", "--backup-dir", backups / "cleanup") == 0

    assert plain.read_bytes() == b"old\nnew\n"
    assert not copy.exists()
    assert (tmp_path / "vault/a.md").read_bytes() == b"old\nnew\n"
    assert (tmp_path / "new/restore/files/a.md").read_bytes() == b"old\n"
    assert (tmp_path / "new/cleanup/files/a.md").read_bytes() == b"old\n"


def test_nested_group_summary_counts_the_shared_path_once(
    root: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str], wide_console: None
) -> None:
    """The middle file counts once in the totals and appears in both flagged groups."""
    _ladder(root, "a.md", ["a", "ab"])
    (root / "a (1) (1).md").write_bytes(b"abc")
    summary = "3 files scanned, 2 groups, 3 files in groups (6.0 B)"
    assert _run("scan", root) == 0
    assert summary in capsys.readouterr().out

    report = tmp_path / "report.json"
    assert _run("check", root, "--json", report) == 2
    output = capsys.readouterr().out
    assert summary in output
    assert output.count("9: nested copies") == 2
    groups = json.loads(report.read_bytes())["groups"]
    assert {g["group"]: [(c["name"], c["size"]) for c in g["copies"]] for g in groups} == {
        "a.md": [("a.md", 1), ("a (1).md", 2)],
        "a (1).md": [("a (1).md", 2), ("a (1) (1).md", 3)],
    }

    assert _run("clean", root) == 2
    assert summary in capsys.readouterr().out


def test_scan_counts_disjoint_groups_with_the_same_names_in_different_folders(
    root: Path, capsys: pytest.CaptureFixture[str], wide_console: None
) -> None:
    """Identical file names in separate folders contribute independently."""
    _ladder(root, "a.md", ["a", "ab"])
    _ladder(root / "sub", "a.md", ["abc", "abcd"])

    assert _run("scan", root) == 0
    assert "4 files scanned, 2 groups, 4 files in groups (10.0 B)" in capsys.readouterr().out


def test_scan_counts_both_hard_links_sharing_a_copy_number(
    root: Path, capsys: pytest.CaptureFixture[str], wide_console: None
) -> None:
    """Two names count separately even when their casefolded names and file identity match."""
    _, copy = _ladder(root, "ss.md", ["a", "ab"])
    alias = root / "ß (1).md"
    if alias.exists():
        pytest.skip("this volume treats the two spellings as one name")
    alias.hardlink_to(copy)

    assert _run("scan", root) == 0
    assert "3 files in groups (5.0 B)" in capsys.readouterr().out


def test_hard_links_count_by_path_but_only_independent_files_move(
    root: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str], wide_console: None
) -> None:
    """Identical bytes and times qualify both groups for review and only one for cleanup."""
    (plain,) = _ladder(root, "a.md", ["same"])
    kept = root / "a (1).md"
    make_hard_link(kept, plain)
    independent, copy = _ladder(root, "b.md", ["same", "same"])
    _set_mtime(copy, T0)
    backup = tmp_path / "backup"

    for command in ("scan", "check", "clean"):
        assert _run(command, root) == 0
        assert "4 files in groups (16.0 B)" in capsys.readouterr().out
    assert _run("clean", root, "--apply", "--yes", "--backup-dir", backup) == 1
    assert "hard link" in capsys.readouterr().out
    assert kept.samefile(plain)
    assert plain.read_bytes() == b"same"
    assert not (backup / "originals/a.md").exists()
    assert not copy.exists()
    original = backup / "originals/b.md"
    assert original.read_bytes() == b"same"
    original.write_bytes(b"late edit")
    assert independent.read_bytes() == (backup / "files/b.md").read_bytes() == b"same"


@pytest.mark.parametrize(
    ("plain_name", "copy_name"), [("README", "README (1)"), (".env", ".env (1)")]
)
def test_check_and_clean_files_without_extensions(
    root: Path, tmp_path: Path, plain_name: str, copy_name: str
) -> None:
    """A copy number follows the entire name of an extensionless file or dotfile."""
    _ladder(root, plain_name, ["a\n", "a\nb\n"])
    assert {path.name for path in root.iterdir()} == {plain_name, copy_name}

    report = tmp_path / "report.json"
    assert _run("check", root, "--json", report) == 0
    (group,) = json.loads(report.read_bytes())["groups"]
    assert group["group"] == plain_name
    assert [copy["name"] for copy in group["copies"]] == [plain_name, copy_name]

    backup = tmp_path / "backup"
    assert _run("clean", root, "--apply", "--yes", "--backup-dir", backup) == 0
    assert (root / plain_name).read_bytes() == b"a\nb\n"
    assert not (root / copy_name).exists()
    assert (backup / "files" / plain_name).read_bytes() == b"a\n"


def test_scan_and_check_show_every_file_sharing_a_copy_number(
    root: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str], wide_console: None
) -> None:
    """Both spellings of copy 1 have metadata, but only one has checked contents."""
    names = ["x.tar.gz", "x (1).tar.gz", "x.tar (1).gz"]
    for index, name in enumerate(names):
        path = root / name
        path.write_bytes(b"x" * (index + 1))
        _set_mtime(path, T0 + index * 10**9)
    report = tmp_path / "report.json"
    assert _run("scan", root) == 0
    scan_output = capsys.readouterr().out
    assert _run("check", root, "--json", report) == 2
    for output in (scan_output, capsys.readouterr().out):
        assert "3 files in groups (6.0 B)" in output
        assert all(name in output for name in names)
        assert output.count("shared number") == 2

    (group,) = json.loads(report.read_bytes())["groups"]
    assert group["verdict"] == "red"
    assert any(r["rule"] == 9 and r["status"] == "red" for r in group["results"])
    copies = group["copies"]
    assert [c["name"] for c in copies] == names
    assert [c.get("collision", False) for c in copies] == [False, True, True]
    for copy in copies:
        info = (root / copy["name"]).stat()
        assert copy["size"] == info.st_size
        assert copy["mtime_ns"] == info.st_mtime_ns
    assert copies[1]["sha256"]
    assert copies[2]["sha256"] is None
    assert copies[2]["characters"] is None
    assert copies[2]["kind"] is None

    (root / names[2]).unlink()
    assert _run("check", root, "--json", report) == 1
    assert len(json.loads(report.read_bytes())["groups"][0]["copies"]) == 2


def test_scan_shows_the_full_time_of_each_copy(
    root: Path, capsys: pytest.CaptureFixture[str], wide_console: None
) -> None:
    """`scan` shows seconds: the times of `_ladder` end in :20 and :30 in every time zone."""
    _ladder(root, "a.md", ["a", "ab"])

    assert _run("scan", root) == 0

    out = capsys.readouterr().out
    assert re.search(rf"plain 1 B, {MINUTE_STAMP}:20 ", out)
    assert re.search(rf"\(1\) 2 B, {MINUTE_STAMP}:30 ", out)


def test_check_group_tables_show_the_full_time_of_each_copy(
    root: Path, capsys: pytest.CaptureFixture[str], wide_console: None
) -> None:
    """The warned group table of `check` shows seconds too."""
    _ladder(root, "w.md", ["a\nb\n", "a\nc\nd\n"])

    assert _run("check", root) == 1

    out = capsys.readouterr().out
    assert re.search(rf"plain 4 B, {MINUTE_STAMP}:20, ", out)
    assert re.search(rf"\(1\) 6 B, {MINUTE_STAMP}:30, ", out)


@pytest.mark.parametrize("difference_ns", [500_000_000, 100])
def test_check_explains_rule6_when_displayed_times_match(
    root: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    wide_console: None,
    difference_ns: int,
) -> None:
    """Rule 6 shows the exact difference even when both copy rows show the same second."""
    plain, kept = _ladder(root, "a.md", ["a", "a"])
    kept_ns = T0 + 250_000_000
    plain_ns = kept_ns + difference_ns
    _set_mtime(plain, plain_ns)
    _set_mtime(kept, kept_ns)
    report = tmp_path / "report.json"

    assert _run("check", root, "--json", report) == 2

    out = capsys.readouterr().out
    detail = f"plain is newer than (1) by {difference_ns:,} ns"
    assert f"6: {detail}" in out
    assert out.count(f"1 B, {format_time(kept_ns)},") == 2
    (group,) = json.loads(report.read_bytes())["groups"]
    assert group["verdict"] == "red"
    assert [copy["mtime_ns"] for copy in group["copies"]] == [plain_ns, kept_ns]
    assert {"rule": 6, "status": "red", "detail": detail} in group["results"]


def test_scan_shows_a_time_before_1970_with_its_utc_marker(
    root: Path, capsys: pytest.CaptureFixture[str], wide_console: None
) -> None:
    """A time before 1970 is shown in full, with its UTC marker."""
    before = _ladder(root, "old.md", ["a", "ab"])[0]
    _set_mtime(before, -10 * 86_400 * 10**9)

    assert _run("scan", root) == 0

    assert f"plain 1 B, {format_time(before.stat().st_mtime_ns)} " in capsys.readouterr().out


def test_scan_shows_an_unrepresentable_time_as_its_whole_fallback(
    root: Path, capsys: pytest.CaptureFixture[str], wide_console: None
) -> None:
    """A time past the year 9999 is shown as its whole ``... ns since 1970`` text."""
    beyond = _ladder(root, "far.md", ["a", "ab"])[1]
    _set_mtime(beyond, 3 * 10**20)

    assert _run("scan", root) == 0

    assert f"(1) 2 B, {3 * 10**20} ns since 1970" in capsys.readouterr().out


def test_scan_newest_column_lists_every_copy_with_the_newest_time(
    root: Path, capsys: pytest.CaptureFixture[str], wide_console: None
) -> None:
    """A tie for the newest time shows every tied copy, in ascending order."""
    newest = T0 + 100 * 10**9
    tied = _ladder(root, "tied.md", ["a", "b", "c"])
    _set_mtime(tied[1], newest)
    _set_mtime(tied[2], newest)
    with_plain = _ladder(root, "with_plain.md", ["a", "b", "c"])
    _set_mtime(with_plain[0], newest)
    _set_mtime(with_plain[2], newest)
    _ladder(root, "single.md", ["a", "b", "c"])

    assert _run("scan", root) == 0

    labels = _table_column(capsys.readouterr().out, 2)
    assert labels["single.md"] == "(2)"
    assert labels["tied.md"] == "(1), (2)"
    assert labels["with_plain.md"] == "plain, (2)"


@pytest.mark.parametrize(("command", "code"), [("scan", 0), ("check", 1)])
def test_numbered_folders_are_named(
    command: str,
    code: int,
    root: Path,
    capsys: pytest.CaptureFixture[str],
    wide_console: None,
) -> None:
    """`scan` and `check` list numbered folders, relative to the scanned folder; `scan` exits 0."""
    _ladder(root, "a.md", ["a\n", "a\nb\n"])
    (root / "Projects (1)").mkdir()
    (root / "sub" / "Notes (2)").mkdir(parents=True)

    assert _run(command, root) == code

    lines = _section(capsys.readouterr().out, "Numbered folders (2)")
    assert lines == ["Projects (1)", "sub/Notes (2)"]


@pytest.mark.parametrize("command", ["scan", "check"])
def test_unlistable_folders_are_named_and_make_scan_exit_1(
    command: str,
    root: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    wide_console: None,
) -> None:
    """A folder that cannot be listed is named; `scan` exits 1 and `check` keeps its yellow 1."""
    _ladder(root, "a.md", ["a\n", "a\nb\n"])
    _ladder(root / "locked", "b.md", ["a\n", "a\nb\n"])
    _make_unlistable(monkeypatch, root / "locked")

    assert _run(command, root) == 1

    out = capsys.readouterr().out
    assert _section(out, "Folders that could not be listed (1)") == ["locked"]
    if command == "check":
        assert "incomplete scan" in _verdict(out)
        assert "clean acts on" not in _verdict(out)


@pytest.mark.parametrize("command", ["scan", "check"])
def test_folders_that_are_fine_print_no_folder_sections(
    command: str, root: Path, capsys: pytest.CaptureFixture[str], wide_console: None
) -> None:
    """Without numbered or unlistable folders, neither section is printed and the code is 0."""
    _ladder(root, "a.md", ["a\n", "a\nb\n"])

    assert _run(command, root) == 0

    out = capsys.readouterr().out
    assert "Numbered folders" not in out
    assert "could not be listed" not in out


def test_a_long_list_of_numbered_folders_ends_with_a_count(
    root: Path, capsys: pytest.CaptureFixture[str], wide_console: None
) -> None:
    """Only the first folders are listed; the line after them says how many more there are."""
    for number in range(1, 26):
        (root / f"Dir ({number})").mkdir()

    assert _run("scan", root) == 0

    lines = _section(capsys.readouterr().out, "Numbered folders (25)")
    assert len(lines) == 21
    assert lines[0] == "Dir (1)"
    assert lines[-1] == "... and 5 more"


@pytest.mark.parametrize("command", ["check", "clean"])
def test_numbered_fifo_fails_rule_9_without_waiting_for_a_writer(
    root: Path, tmp_path: Path, command: str
) -> None:
    """Bound each CLI run so a blocking open cannot hang the test suite."""
    if sys.platform == "win32":
        pytest.skip("requires a POSIX FIFO")
    _, middle, kept = _ladder(root, "a.md", ["a\n", "b\n", "a\nb\n"])
    middle.unlink()
    os.mkfifo(middle)
    report = tmp_path / "report.json"
    options = ["--json", str(report)] if command == "check" else []

    result = subprocess.run(
        [sys.executable, "-m", "numbered_copies", command, str(root), *options],
        capture_output=True,
        check=False,
        env=os.environ | {"COLUMNS": "200", "TTY_COMPATIBLE": "0"},
        timeout=10,
    )

    assert result.returncode == 2, result.stderr
    assert b"9: could not read (1)" in result.stdout
    if command == "check":
        (group,) = json.loads(report.read_bytes())["groups"]
        assert group["acceptance"] is None
        assert group["copies"][1]["sha256"] is None
        assert group["copies"][1]["error"]
    else:
        assert b"fails rule 9" in result.stdout
    assert middle.is_fifo()
    assert kept.read_bytes() == b"a\nb\n"


def test_check_exit_codes_green_yellow_red(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """`check` exits 0, 1, or 2 for a green, yellow, or red folder."""
    _ladder(tmp_path / "green", "a.md", ["a\n", "a\nb\n"])
    _ladder(tmp_path / "yellow", "a.md", ["a\nb\n", "a\nc\nd\n"])
    _ladder(tmp_path / "red", "a.md", ["longer text", "short"])

    codes = [_run("check", tmp_path / name) for name in ("green", "yellow", "red")]

    assert codes == [0, 1, 2]
    out = capsys.readouterr().out
    assert "GREEN" in out
    assert "YELLOW" in out
    assert "RED" in out


@pytest.mark.parametrize("limit", [2, 100])
def test_differing_binary_or_oversized_copies_wait_for_review(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, limit: int
) -> None:
    """Same size and a newer time cannot clear differing bytes without a text comparison."""
    monkeypatch.setattr(copies, "TEXT_SIZE_LIMIT", limit)
    plain, kept = _ladder(root, "a.bin", ["old\0", "new\0"])
    backup = tmp_path / "backup"
    assert _run("check", root) == 1
    assert _run("clean", root, "--apply", "--yes", "--backup-dir", backup) == 0
    assert plain.read_bytes() == b"old\0"
    assert kept.exists()
    assert not backup.exists()


@pytest.mark.parametrize(
    ("old", "new"), [("longer\nnote", "note"), ("old", "new"), ("old\0", "new\0")]
)
def test_trust_from_accepts_only_with_an_auditable_match(
    root: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    wide_console: None,
    old: str,
    new: str,
) -> None:
    """Check, dry run and apply agree on which independent file backs the kept copy."""
    trusted = tmp_path / "trusted"
    plain, kept = _ladder(root / "sub", "a.md", [old, new])
    (source,) = _ladder(trusted / "sub", "a.md", [new])
    evidence = {
        "method": "trust-from",
        "path": str(source),
        "sha256": hashlib.sha256(new.encode()).hexdigest(),
    }
    report = tmp_path / "report.json"
    backup = tmp_path / "backup"
    args = (root, "--trust-from", trusted)
    assert _run("check", *args, "--json", report) == 1
    (group,) = json.loads(report.read_bytes())["groups"]
    assert group["accepted"] is True
    assert group["acceptance"] == evidence
    assert group["verdict"] == "yellow"
    assert "SHA-256" in capsys.readouterr().out
    assert _run("clean", *args) == 0
    out = capsys.readouterr().out
    assert "SHA-256" in out
    assert str(source) in out
    assert "For 1 group," in out
    assert kept.exists()
    assert _run("clean", *args, "--apply", "--yes", "--backup-dir", backup) == 0
    (plan,) = json.loads((backup / "manifest.json").read_bytes())["plan"]
    assert plan["acceptance"] == evidence
    assert (backup / "originals/sub/a.md").read_bytes() == old.encode()
    assert not kept.exists()
    assert plain.read_bytes() == source.read_bytes() == new.encode()


def test_manual_review_takes_precedence_over_trust_only_while_current(
    root: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str], wide_console: None
) -> None:
    """A stale entry still warns when independent evidence qualifies the changed group."""
    trusted = tmp_path / "trusted"
    _ladder(root, "a.md", ["longer", "new"])
    _ladder(root, "b.md", ["longer", "old"])
    _ladder(trusted, "a.md", ["new"])
    (source,) = _ladder(trusted, "b.md", ["new"])
    review = tmp_path / "review.txt"
    report = tmp_path / "report.json"
    backup = tmp_path / "backup"
    assert _run("check", root, "--write-flagged", review) == 2
    _uncomment_all(review)
    plain, kept = _ladder(root, "b.md", ["longer", "new"])
    args = (root, "--accept", review, "--trust-from", trusted)
    warning = "1 group(s) changed since the review. Ignoring their --accept entries: b.md"
    capsys.readouterr()

    assert _run("check", *args, "--json", report) == 1
    assert warning in capsys.readouterr().out
    manual, automatic = json.loads(report.read_bytes())["groups"]
    assert manual["accepted"] is True
    assert manual["acceptance"] == {"method": "accept"}
    assert automatic["acceptance"] == {
        "method": "trust-from",
        "path": str(source),
        "sha256": hashlib.sha256(b"new").hexdigest(),
    }
    assert _run("clean", *args, "--apply", "--yes", "--backup-dir", backup) == 0
    assert warning in capsys.readouterr().out
    plan = json.loads((backup / "manifest.json").read_bytes())["plan"]
    assert [g["acceptance"] for g in plan] == [manual["acceptance"], automatic["acceptance"]]
    assert plain.read_bytes() == b"new"
    assert not kept.exists()


@pytest.mark.parametrize(
    "problem",
    [
        "older",
        "wrong bytes",
        "missing",
        "wrong spelling",
        "unreadable",
        "hard link",
        "linked folder",
        "directory",
        pytest.param(
            "symlink", marks=pytest.mark.skipif(sys.platform == "win32", reason="POSIX symlink")
        ),
        pytest.param(
            "fifo", marks=pytest.mark.skipif(sys.platform == "win32", reason="POSIX FIFO")
        ),
    ],
)
def test_uncertain_evidence_cannot_back_a_shorter_revision(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, problem: str
) -> None:
    """Only independent regular files at the relative plain path can authorize cleanup."""
    trusted = tmp_path / "trusted"
    plain, kept = _ladder(root / "sub", "a.md", ["longer", "new"])
    (source,) = _ladder(trusted / "sub", "a.md", ["new"])
    if problem == "older":
        source.write_bytes(plain.read_bytes())
    elif problem == "wrong bytes":
        source.write_bytes(b"bad")
    elif problem == "missing":
        source.rename(trusted / "a.md")
    elif problem == "wrong spelling":
        source.unlink()
        (source.parent / "A.md").write_bytes(b"new")
    elif problem == "unreadable":
        deny_path(monkeypatch, "lstat", source)
    elif problem == "hard link":
        source.unlink()
        source.hardlink_to(kept)
    elif problem == "linked folder":
        target = source.parent.rename(tmp_path / "other")
        make_folder_link(source.parent, target)
    elif problem == "directory":
        source.unlink()
        source.mkdir()
    elif problem == "symlink":
        target = source.rename(tmp_path / "other.md")
        source.symlink_to(target)
    elif problem == "fifo" and sys.platform != "win32":
        source.unlink()
        os.mkfifo(source)

    backup = tmp_path / "backup"
    assert (
        _run("clean", root, "--trust-from", trusted, "--apply", "--yes", "--backup-dir", backup)
        == 2
    )
    assert plain.read_bytes() == b"longer"
    assert kept.exists()
    assert not backup.exists()


@pytest.mark.parametrize(
    "problem", ["gap", "tie", "identical tie", "older", "empty", "nested", "separator"]
)
def test_trust_cannot_waive_the_other_guards(root: Path, tmp_path: Path, problem: str) -> None:
    """A matching hash cannot settle unsafe ladders, times, paths or rule 9 failures."""
    trusted = tmp_path / "trusted"
    name = "a\u2028b.md" if problem == "separator" else "a.md"
    plain, kept = _ladder(root, name, ["longer", "" if problem == "empty" else "new"])
    _ladder(trusted, name, [kept.read_text(encoding="utf-8")])
    if problem == "gap":
        kept.rename(root / "a (2).md")
    elif problem == "tie":
        _set_mtime(plain, kept.stat().st_mtime_ns)
    elif problem == "identical tie":
        other = root / "a (2).md"
        other.write_bytes(kept.read_bytes())
        _set_mtime(other, kept.stat().st_mtime_ns)
    elif problem == "older":
        _set_mtime(kept, T0 - 10**9)
    elif problem == "nested":
        (root / "a (1) (1).md").write_bytes(b"new")
    report = tmp_path / "report.json"
    assert _run("check", root, "--trust-from", trusted, "--json", report) == 2
    assert not any(g["accepted"] for g in json.loads(report.read_bytes())["groups"])


def test_trust_does_not_cover_numbered_folders_or_incomplete_scans(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An accepted edit still needs folder consent and a complete scan."""
    trusted = tmp_path / "trusted"
    plain, kept = _ladder(root / "sub (1)", "a.md", ["longer", "new"])
    _ladder(trusted / "sub (1)", "a.md", ["new"])
    backup = tmp_path / "backup"
    args = ("clean", root, "--trust-from", trusted, "--apply", "--yes", "--backup-dir", backup)
    assert _run(*args) == 0
    assert kept.exists()
    assert not backup.exists()
    (root / "hidden").mkdir()
    with monkeypatch.context() as patch:
        _make_unlistable(patch, root / "hidden")
        assert _run(*args, "--include-warned", "--skip-flagged") == 2
        assert not backup.exists()
    assert _run(*args, "--include-warned") == 0
    assert plain.read_bytes() == b"new"
    assert not kept.exists()


@pytest.mark.parametrize("change", ["bytes", "alias", "nested", "numbered link"])
def test_trust_rechecked_after_backup_before_any_move(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    """Losing evidence or eligibility during backup skips the entire group."""
    trusted = tmp_path / "trusted"
    plain, kept = _ladder(root, "a.md", ["longer", "new"])
    (source,) = _ladder(trusted, "a.md", ["new"])
    backup = tmp_path / "backup"

    def invalidate() -> None:
        """Invalidate the decision after both snapshots have been verified."""
        assert (backup / "files/a.md").exists()
        if change == "alias":
            source.unlink()
            source.hardlink_to(kept)
        elif change == "nested":
            (root / "a (1) (1).md").write_bytes(b"new")
        elif change == "numbered link":
            make_folder_link(root / "a (2).md", trusted)
        else:
            source.write_bytes(b"bad")
            _set_mtime(source, T0)

    # A new copy name can be taken even after the ordinary check for extra files.
    hook = "trusted_match" if change == "numbered link" else "_append_journal"
    before_first_call(monkeypatch, cleanup, hook, invalidate)
    assert (
        _run("clean", root, "--trust-from", trusted, "--apply", "--yes", "--backup-dir", backup)
        == 1
    )
    assert plain.read_bytes() == b"longer"
    assert kept.read_bytes() == b"new"
    (outcome,) = json.loads((backup / "manifest.json").read_bytes())["groups"]
    assert outcome["status"] == "skipped"
    assert [a["action"] for a in outcome["actions"]] == ["backup", "backup"]


def test_trust_requires_disjoint_unlinked_roots(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Check and clean refuse overlap and linked ancestors before scanning."""
    trusted = tmp_path / "trusted"
    _ladder(root, "a.md", ["a", "a\nb"])
    (root / "inner").mkdir()
    (trusted / "sub").mkdir(parents=True)
    make_folder_link(tmp_path / "alias", trusted)
    scan = Mock(wraps=scan_folder)
    monkeypatch.setattr(cli, "scan_folder", scan)
    for path in (root, root.parent, root / "inner", tmp_path / "alias/sub", tmp_path / "missing"):
        assert _run("check", root, "--trust-from", path) == 2
        assert _run("clean", root, "--trust-from", path) == 2
    scan.assert_not_called()


@pytest.mark.parametrize("command", ["check", "clean"])
def test_missing_trusted_root_after_preflight(
    root: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    command: str,
) -> None:
    """Losing the trusted tree during an empty scan is a trust error for both commands."""
    trusted = tmp_path / "trusted"
    trusted.mkdir()
    before_first_call(monkeypatch, cli, "scan_folder", trusted.rmdir)

    assert _run(command, root, "--trust-from", trusted) == 2
    out = capsys.readouterr().out
    assert "Cannot use --trust-from" in out
    assert "--accept" not in out


def test_trusted_tree_is_off_limits_for_outputs_and_backups(root: Path, tmp_path: Path) -> None:
    """Even a clear group cannot cause writes through a trusted folder or file alias."""
    _ladder(root, "a.md", ["a\n", "a\nb\n"])
    trusted = tmp_path / "trusted"
    trusted.mkdir()
    alias = tmp_path / "alias"
    make_folder_link(alias, trusted)
    empty = trusted / "empty"
    empty.touch()
    report = tmp_path / "report.json"
    report.hardlink_to(empty)
    args = (root, "--trust-from", trusted)
    assert _run("check", *args, "--json", report) == 2
    assert empty.read_bytes() == b""
    for folder in (trusted, alias):
        assert _run("check", *args, "--json", folder / "out.json") == 2
        assert _run("check", *args, "--write-flagged", folder / "flags") == 2
        assert _run("clean", *args, "--apply", "--yes", "--backup-dir", folder / "bk") == 2
    assert list(trusted.iterdir()) == [empty]


def test_check_json_report_fields(root: Path, tmp_path: Path) -> None:
    """`--json` writes every rule, group, copy, and hash."""
    _ladder(root / "sub", "a.md", ["a\n", "a\nb\n"])
    report_path = tmp_path / "report.json"

    _run("check", root, "--json", report_path)

    report = json.loads(report_path.read_text(encoding="utf-8"))
    assert report["verdict"] == "green"
    assert [r["rule"] for r in report["rules"]] == list(range(1, 11))
    (group,) = report["groups"]
    assert group["group"] == "sub/a.md"
    assert group["kept"] == 1
    assert [c["number"] for c in group["copies"]] == [0, 1]
    assert all(len(c["sha256"]) == 64 for c in group["copies"])
    assert {r["rule"] for r in group["results"]} == set(range(2, 10))


def test_check_json_preserves_a_lone_surrogate_and_readable_unicode(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A scanned name can mix readable Unicode and an escaped filesystem byte."""
    lone = root / "café-\udcff (1).md"
    scan = ScanResult(root, 1, [], [], [], [lone])
    monkeypatch.setattr(cli, "scan_folder", Mock(return_value=scan))
    monkeypatch.setattr(cli, "_console", Console(file=io.StringIO()))
    path = tmp_path / "report.json"

    assert _run("check", root, "--json", path) == 0

    text = path.read_text(encoding="utf-8")
    assert "café" in text
    assert json.loads(text)["lone_files"] == [str(lone)]


def test_check_writes_json_before_refusing_an_unencodable_review(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A path escaped in JSON must not be written as a different path in the review."""
    folder = root / "café-\udcff"
    try:
        folder.mkdir()
    except OSError as error:
        pytest.skip(f"this file system cannot store the test name: {error}")
    console = io.StringIO()
    monkeypatch.setattr(cli, "_console", Console(file=console, width=400))
    report, review = tmp_path / "report.json", tmp_path / "review.txt"

    assert _run("check", folder, "--write-flagged", review, "--json", report) == 2

    assert json.loads(report.read_bytes())["folder"] == str(folder)
    assert not review.exists()
    output = console.getvalue()
    assert output.index("Report written to") < output.index("Cannot write --write-flagged:")


@pytest.mark.skipif(os.name != "posix", reason="POSIX byte names")
def test_check_json_round_trips_non_utf8_filenames(root: Path, tmp_path: Path) -> None:
    """The lone path, relative group path and copy names recover their original bytes."""
    lone = b"lone-\xff (1).md"
    try:
        (root / os.fsdecode(lone)).touch()
    except OSError as error:
        pytest.skip(f"this file system cannot store the test name: {error}")
    if lone not in os.listdir(os.fsencode(root)):
        pytest.skip("this volume translates the test name")
    _ladder(root / "sub", os.fsdecode(b"note-\xff.md"), ["a\n", "a\nb\n"])
    path = tmp_path / "report.json"

    assert _run("check", root, "--json", path) == 0

    report = json.loads(path.read_text(encoding="utf-8"))
    (lone_path,) = report["lone_files"]
    assert os.fsencode(lone_path) == os.path.join(os.fsencode(root), lone)
    (group,) = report["groups"]
    assert os.fsencode(group["group"]) == b"sub/note-\xff.md"
    names = [os.fsencode(c["name"]) for c in group["copies"]]
    assert names == [b"note-\xff.md", b"note-\xff (1).md"]


@pytest.mark.parametrize("option", ["--json", "--write-flagged"])
@pytest.mark.parametrize("problem", ["missing parent folder", "existing folder"])
def test_check_rejects_an_unusable_output_path_before_scanning(
    option: str,
    problem: str,
    root: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    wide_console: None,
) -> None:
    """A path that cannot be written ends `check` with exit 2 and a message, before any scan."""
    _ladder(root, "a.md", ["a\n", "a\nb\n"])
    if problem == "missing parent folder":
        path = tmp_path / "missing-folder" / "report.txt"
    else:
        path = tmp_path / "reports"
        path.mkdir()

    def refuse_scan(*args: object, **kwargs: object) -> None:
        """Fail the test if the check starts scanning.

        Args:
            *args: Ignored.
            **kwargs: Ignored.

        Raises:
            AssertionError: Always.
        """
        raise AssertionError("the check scanned the folder")

    monkeypatch.setattr(cli, "scan_folder", refuse_scan)

    assert _run("check", root, option, path) == 2

    out = capsys.readouterr().out
    assert option in out
    assert str(path) in out
    assert "Verdict" not in out


def test_check_names_every_unusable_output_path(
    root: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str], wide_console: None
) -> None:
    """With both output paths unusable, `check` names both options."""
    _ladder(root, "a.md", ["a\n", "a\nb\n"])
    missing = tmp_path / "missing-folder" / "report.json"

    code = _run("check", root, "--json", missing, "--write-flagged", tmp_path)

    assert code == 2
    out = capsys.readouterr().out
    assert f"--json: {missing} " in out
    assert f"--write-flagged: {tmp_path} " in out


@pytest.mark.parametrize("older_format", [False, True])
def test_check_refreshes_empty_files_and_its_own_reports(
    root: Path, tmp_path: Path, *, older_format: bool
) -> None:
    """Refresh both reports when a flagged group appears between checks.

    Args:
        root: Scanned folder.
        tmp_path: Parent of the initially empty JSON and flagged reports.
        older_format: Simulate an early JSON report by changing the version,
            rule title and explanation and removing fields added later.
    """
    report = tmp_path / "report.json"
    flagged = tmp_path / "flagged.txt"
    report.touch()
    flagged.touch()
    if older_format:
        _ladder(root, "old.md", ["a\n", "a\nb\n"])
    arguments = ("check", root, "--json", report, "--write-flagged", flagged)
    assert _run(*arguments) == 0
    first = json.loads(report.read_bytes())
    assert first["verdict"] == "green"
    assert "a.md" not in flagged.read_text(encoding="utf-8")

    if older_format:
        first["tool"] = "numbered-copies 0.0.9"
        del first["lone_files"]
        first["rules"][0]["title"] = "Earlier title"
        first["folder_results"][0]["detail"] = "Earlier explanation"
        (group,) = first["groups"]
        del group["acceptance"]
        for copy in group["copies"]:
            del copy["kind"], copy["changed_during_check"]
        report.write_text(json.dumps(first), encoding="utf-8")

    _ladder(root, "a.md", ["longer text", "short"])
    assert _run(*arguments) == 2
    assert json.loads(report.read_bytes())["verdict"] == "red"
    assert "a.md" in flagged.read_text(encoding="utf-8")


def test_check_refreshes_report_after_an_unreadable_copy(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed stat and read leave null metadata in a reusable report."""
    _, copy = _ladder(root, "a.md", ["a\n", "a\nb\n"])
    report = tmp_path / "report.json"
    with monkeypatch.context() as denied:
        deny_path(denied, "lstat", copy)
        assert _run("check", root, "--json", report) == 2
    unreadable = json.loads(report.read_bytes())["groups"][0]["copies"][1]
    assert unreadable["error"]
    assert unreadable["size"] is unreadable["mtime_ns"] is unreadable["sha256"] is None

    assert _run("check", root, "--json", report) == 0
    assert json.loads(report.read_bytes())["groups"][0]["copies"][1]["sha256"]


@pytest.mark.parametrize(
    "original",
    [
        b'{"tool":"numbered-copies-helper","preferences":{"backups":true}}',
        b'{"tool":"numbered-copies 0.1.0","preferences":{"backups":true}}',
        b"""{
            "tool": "numbered-copies 0.1.0", "preferences": {"backups": true},
            "folder": "notes", "checked_at": "2026-01-01T10:00:00+00:00",
            "files_scanned": 2, "verdict": "green",
            "rules": [{"rule": null, "title": null, "counts": null}],
            "folder_results": [], "numbered_dirs": [], "unreadable_dirs": [],
            "groups": ["notes"]
        }""",
    ],
)
def test_check_preserves_json_preferences_before_scanning(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, original: bytes
) -> None:
    """Even an exact tool marker does not make a configuration file a report."""
    path = tmp_path / "settings.json"
    flagged = tmp_path / "flagged.txt"
    path.write_bytes(original)
    scan = Mock(wraps=scan_folder)
    monkeypatch.setattr(cli, "scan_folder", scan)

    assert _run("check", root, "--json", path, "--write-flagged", flagged) == 2
    assert path.read_bytes() == original
    assert not flagged.exists()
    scan.assert_not_called()


@pytest.mark.parametrize(
    ("record", "field", "value"),
    [
        ("report", "tool", "numbered-copies-helper 0.1.0"),
        ("report", "tool", "numbered-copies"),
        ("report", "tool", "numbered-copies 0.1.0 extra"),
        ("report", "files_scanned", True),
        ("report", "rules", []),
        ("report", "rules", [{}]),
        ("rule", "rule", None),
        ("rule", "rule", True),
        ("rule", "title", None),
        ("rule", "counts", None),
        ("rule", "counts", {"green": 1, "red": False}),
        ("rule", "counts", {"green": -1}),
        ("rule", "counts", {"unknown": 1}),
        ("report", "folder_results", ["result"]),
        ("report", "folder_results", []),
        ("folder result", "rule", "10"),
        ("folder result", "status", []),
        ("folder result", "detail", None),
        ("report", "numbered_dirs", ["folder", None]),
        ("report", "unreadable_dirs", [False]),
        ("report", "lone_files", [{}]),
        ("report", "groups", {}),
        ("report", "groups", ["notes"]),
        ("group", "group", None),
        ("group", "verdict", "na"),
        ("group", "accepted", 1),
        ("group", "acceptance", "accept"),
        ("group", "acceptance", {"method": "trust-from", "path": 1, "sha256": "abc"}),
        ("group", "kept", True),
        ("group", "kept", None),
        ("group", "kept", sentinel.missing),
        ("group", "copies", []),
        ("group", "copies", ["copy"]),
        ("copy", "number", False),
        ("copy", "name", None),
        ("copy", "size", "1"),
        ("copy", "mtime_ns", True),
        ("copy", "sha256", []),
        ("copy", "kind", 1),
        ("copy", "characters", False),
        ("copy", "error", 0),
        ("copy", "error", sentinel.missing),
        ("copy", "changed_during_check", 1),
        ("copy", "collision", "yes"),
        ("copy", "target", None),
        ("group", "results", ["result"]),
        ("group", "results", []),
        ("group result", "rule", False),
        ("group result", "status", "unknown"),
        ("group result", "detail", {}),
    ],
)
def test_check_refuses_json_with_invalid_report_fields(
    root: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    record: str,
    field: str,
    value: object,
) -> None:
    """Refuse a malformed report before scanning or writing either output.

    Args:
        root: Folder with two groups used to generate a valid report.
        tmp_path: Parent of the JSON file to preserve and the proposed flagged report.
        monkeypatch: Record any attempt to scan again after altering the report.
        record: The report itself or the last entry in the selected list of records.
        field: Key to change in that record.
        value: Invalid replacement, or `sentinel.missing` to remove the key.
    """
    for name in ("a.md", "b.md"):
        _ladder(root, name, ["a\n", "a\nb\n"])
    path = tmp_path / "report.json"
    flagged = tmp_path / "flagged.txt"
    assert _run("check", root, "--json", path) == 0
    report = json.loads(path.read_bytes())
    group = report["groups"][-1]
    records = {
        "report": report,
        "rule": report["rules"][-1],
        "folder result": report["folder_results"][-1],
        "group": group,
        "copy": group["copies"][-1],
        "group result": group["results"][-1],
    }
    if value is sentinel.missing:
        del records[record][field]
    else:
        records[record][field] = value
    original = json.dumps(report).encode()
    path.write_bytes(original)
    scan = Mock(wraps=scan_folder)
    monkeypatch.setattr(cli, "scan_folder", scan)

    assert _run("check", root, "--json", path, "--write-flagged", flagged) == 2
    assert path.read_bytes() == original
    assert not flagged.exists()
    scan.assert_not_called()


@pytest.mark.parametrize("option", ["--json", "--write-flagged"])
@pytest.mark.parametrize("kind", ["note", "hard link", "wrong kind", "binary", "invalid marker"])
def test_check_refuses_an_unrelated_file_before_scanning(
    root: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    wide_console: None,
    option: str,
    kind: str,
) -> None:
    """Neither output may overwrite user data, even through another name."""
    note, _copy = _ladder(root, "note.md", ["my work", "more work"])
    path = tmp_path / "destination"
    if kind == "note":
        path = note
    elif kind == "hard link":
        path.hardlink_to(note)
    elif kind == "wrong kind":
        _run("check", root, "--json" if option == "--write-flagged" else "--write-flagged", path)
    elif kind == "binary":
        path.write_bytes(b"\xff\x01")
    else:
        path.write_bytes(b'{"tool": 123}')
    original = path.read_bytes()
    capsys.readouterr()
    monkeypatch.setattr(
        cli, "scan_folder", lambda *_args, **_kwargs: pytest.fail("unexpected scan")
    )

    assert _run("check", root, option, path) == 2

    output = capsys.readouterr().out
    assert option in output
    assert str(path) in output
    assert path.read_bytes() == original
    assert note.read_bytes() == b"my work"


def test_check_cannot_overwrite_a_cleanup_manifest(root: Path, tmp_path: Path) -> None:
    """The cleanup manifest has the same tool marker as a report and must survive."""
    _ladder(root, "a.md", ["a\n", "a\nb\n"])
    backup = tmp_path / "backup"
    assert _run("clean", root, "--apply", "--yes", "--backup-dir", backup) == 0
    manifest = backup / "manifest.json"
    original = manifest.read_bytes()

    assert _run("check", root, "--json", manifest) == 2

    assert manifest.read_bytes() == original


def test_a_reviewed_flagged_file_protects_both_outputs(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An uncommented acceptance prevents either report from being written."""
    _ladder(root, "note.md", ["longer", "x"])
    flagged = tmp_path / "review.txt"
    report = tmp_path / "report.json"
    _run("check", root, "--write-flagged", flagged)
    _uncomment_all(flagged)
    reviewed = flagged.read_bytes()
    monkeypatch.setattr(
        cli, "scan_folder", lambda *_args, **_kwargs: pytest.fail("unexpected scan")
    )
    assert _run("check", root, "--json", report, "--write-flagged", flagged) == 2
    assert not report.exists()
    assert flagged.read_bytes() == reviewed


@pytest.mark.parametrize(
    ("first", "second"),
    [("--json", "--write-flagged"), ("--accept", "--json"), ("--accept", "--write-flagged")],
)
@pytest.mark.parametrize("alias", ["same", "resolved", "hard link"])
def test_check_refuses_shared_input_and_output_paths(
    root: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    first: str,
    second: str,
    alias: str,
) -> None:
    """A path may be used for only one of the three options."""
    path = tmp_path / "report"
    if first == "--accept" or alias == "hard link":
        path.touch()
    other = path
    if alias == "hard link":
        other = tmp_path / "also"
        other.hardlink_to(path)
    elif alias == "resolved":
        other = root / ".." / path.name

    assert _run("check", root, first, path, second, other) == 2

    output = "".join(capsys.readouterr().out.split())
    assert first in output
    assert second in output
    assert "Verdict" not in output
    assert not path.exists() or path.read_bytes() == b""


@pytest.mark.skipif(os.name != "nt", reason="Windows ignores trailing dots and spaces")
@pytest.mark.parametrize(
    ("alias_name", "verbatim"),
    [
        ("report.", False),
        ("report ", False),
        ("report. . ", False),
        ("REPORT", False),
        ("report.", True),
        ("report ", True),
    ],
)
@pytest.mark.parametrize(
    ("first", "second"), [("--json", "--write-flagged"), ("--write-flagged", "--json")]
)
def test_check_refuses_new_windows_report_aliases_before_scanning(
    root: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    wide_console: None,
    first: str,
    second: str,
    alias_name: str,
    *,
    verbatim: bool,
) -> None:
    """Reject two names for one missing file before scanning or writing either report.

    Args:
        root: Folder to scan.
        tmp_path: Parent of both report paths.
        monkeypatch: Tracks whether the scan starts.
        capsys: Captures the refusal.
        wide_console: Keeps the diagnostic on one line.
        first: Report option that receives the plain filename.
        second: Report option that receives its ordinary Windows alias.
        alias_name: Spelling that differs by case, trailing dots or spaces.
        verbatim: Whether the first path uses the verbatim Windows prefix.
    """
    if alias_name == "REPORT" and not root.with_name(root.name.upper()).is_dir():
        pytest.skip("this folder is case-sensitive")
    path = tmp_path / "report"
    if verbatim:
        path = Path("\\\\?\\" + str(path.resolve()))
    alias = tmp_path / alias_name
    scan = Mock(wraps=scan_folder)
    monkeypatch.setattr(cli, "scan_folder", scan)

    assert _run("check", root, first, path, second, alias) == 2

    scan.assert_not_called()
    assert list(tmp_path.iterdir()) == [root]
    output = capsys.readouterr().out
    assert "Cannot use --write-flagged:" in output
    assert "names the same file as --json" in output


@pytest.mark.skipif(os.name != "nt", reason="Windows filename comparison")
@pytest.mark.parametrize(
    ("json_name", "flagged_name"), [("K", "\N{KELVIN SIGN}."), ("\N{KELVIN SIGN}.", "K")]
)
def test_check_allows_distinct_windows_report_names(
    root: Path, tmp_path: Path, json_name: str, flagged_name: str
) -> None:
    """Create and refresh distinct reports whose names Python lowercases to the same letter.

    Args:
        root: Folder to scan.
        tmp_path: Parent for the independent filesystem control and both reports.
        json_name: K or the Kelvin sign followed by a dot.
        flagged_name: The other spelling, used for the flagged report.
    """
    control = tmp_path / "control"
    control.mkdir()
    (control / json_name).touch(exist_ok=False)
    (control / flagged_name).touch(exist_ok=False)
    assert {path.name for path in control.iterdir()} == {"K", "\N{KELVIN SIGN}"}

    report, flagged = tmp_path / json_name, tmp_path / flagged_name
    args = ("check", root, "--json", report, "--write-flagged", flagged)
    assert _run(*args) == 0
    for missing in (None, report, flagged):
        if missing is not None:
            missing.unlink()
        assert _run(*args) == 0
        assert json.loads(report.read_bytes())["verdict"] == "green"
        assert flagged.read_text(encoding="utf-8").startswith(rules.FLAGGED_HEADER)


@pytest.mark.parametrize("suffix", [".", " "])
def test_check_allows_new_reports_in_different_folders(
    root: Path, tmp_path: Path, suffix: str
) -> None:
    """A trailing dot or space is harmless when the reports have different parents."""
    report = tmp_path / "report"
    flagged = tmp_path / "reviews" / f"report{suffix}"
    flagged.parent.mkdir()

    assert _run("check", root, "--json", report, "--write-flagged", flagged) == 0
    assert report.is_file()
    assert flagged.is_file()


@pytest.mark.parametrize("suffix", [".", " "])
def test_check_preserves_literal_report_suffixes(root: Path, tmp_path: Path, suffix: str) -> None:
    """POSIX and verbatim Windows paths can name distinct files with trailing dots or spaces."""
    if os.name == "nt":
        tmp_path = Path("\\\\?\\" + str(tmp_path.resolve()))
    with tempfile.TemporaryDirectory(dir=tmp_path) as folder:
        report = Path(folder) / "report"
        flagged = Path(folder) / f"report{suffix}"
        assert _run("check", root, "--json", report, "--write-flagged", flagged) == 0
        assert json.loads(report.read_bytes())["verdict"] == "green"
        assert flagged.read_text(encoding="utf-8").startswith(rules.FLAGGED_HEADER)


@pytest.mark.parametrize("existing", [False, True])
@pytest.mark.parametrize("option", ["--json", "--write-flagged"])
def test_a_note_written_during_the_scan_survives(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, option: str, *, existing: bool
) -> None:
    """A destination that arrives or changes during a scan must stay intact."""
    destination = tmp_path / "out"
    if existing:
        destination.touch()
    before_first_call(
        monkeypatch, cli, "scan_folder", lambda: destination.write_bytes(b"incoming")
    )
    assert _run("check", root, option, destination) == 2
    assert destination.read_bytes() == b"incoming"


@pytest.mark.parametrize(
    ("command", "option"),
    [
        ("clean", "--accept"),
        ("check", "--accept"),
        ("check", "--json"),
        ("check", "--write-flagged"),
    ],
)
@pytest.mark.parametrize(
    "where", ["path", "parent", pytest.param("permissions", marks=posix_permissions)]
)
def test_inaccessible_report_or_accept_path_refuses_before_scanning(
    root: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    command: str,
    option: str,
    where: str,
) -> None:
    """Inaccessible paths produce an option, filename and reason on every Python version.

    Args:
        root: Source which must not be scanned.
        tmp_path: Parent of the inaccessible file.
        monkeypatch: Injects a stat error and fails on a scan.
        capsys: Captures the diagnostic.
        command: Command using the input or output.
        option: Option whose path cannot be inspected.
        where: Fail a file or parent stat, or use real restrictive permissions.
    """
    folder = tmp_path / "private"
    folder.mkdir()
    path = folder / "testfile"
    path.touch()
    monkeypatch.setattr(
        cli, "scan_folder", lambda *_args, **_kwargs: pytest.fail("unexpected scan")
    )
    if where == "permissions":
        folder.chmod(0)
    else:
        deny_path(monkeypatch, "stat", path if where == "path" else folder)
    try:
        assert _run(command, root, option, path) == 2
    finally:
        if where == "permissions":
            folder.chmod(0o700)

    output = "".join(capsys.readouterr().out.split())
    assert option in output
    assert path.name in output
    assert "Permissiondenied" in output
    assert path.read_bytes() == b""


@pytest.mark.parametrize(
    ("failing", "other"), [("--json", "--write-flagged"), ("--write-flagged", "--json")]
)
def test_check_names_a_report_it_cannot_write_and_exits_2(
    root: Path,
    tmp_path: Path,
    read_only_file: Path,
    capsys: pytest.CaptureFixture[str],
    wide_console: None,
    failing: str,
    other: str,
) -> None:
    """A report that cannot be written ends `check` with exit 2 and a message, not a traceback.

    A successful JSON report survives a later failure. If JSON fails first, no flagged
    report may be written.
    """
    _ladder(root, "a.md", ["a\n", "a\nb\n"])
    written = tmp_path / "other-report.txt"

    code = _run("check", root, failing, read_only_file, other, written)

    out = capsys.readouterr().out
    assert code == 2
    assert f"{failing}: {read_only_file}: " in out
    assert "Permission denied" in out
    assert read_only_file.read_bytes() == b""
    if failing == "--json":
        assert not written.exists()
    else:
        assert json.loads(written.read_bytes())["verdict"] == "green"
    assert "Verdict" in out  # the check itself ran and was shown


@pytest.mark.parametrize("command", ["check", "clean"])
def test_an_accept_file_that_cannot_be_opened_exits_2(
    root: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    command: str,
) -> None:
    """An accept file that exists but cannot be read is reported like a malformed one."""
    _ladder(root, "a.md", ["a\n", "a\nb\n"])
    accept = tmp_path / "accept.txt"
    accept.write_text("# nothing accepted\n", encoding="utf-8")
    real_read_bytes = Path.read_bytes

    def read_bytes(self: Path, *args: Any, **kwargs: Any) -> bytes:
        """Fail to open the accept file, as a permission or sharing problem would.

        Args:
            self: The path being read.
            *args: Passed on to `Path.read_bytes`.
            **kwargs: Passed on to `Path.read_bytes`.

        Returns:
            bytes: What `Path.read_bytes` returns for any other file.

        Raises:
            PermissionError: For the accept file.
        """
        if self == accept:
            raise PermissionError(13, "Permission denied", str(accept))
        return real_read_bytes(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_bytes", read_bytes)

    code = _run(command, root, "--accept", accept)

    out = "".join(capsys.readouterr().out.split())
    assert code == 2
    assert "Cannotusetheacceptfile:" in out
    assert "Permissiondenied" in out
    assert "accept.txt" in out
    assert "Verdict" not in out


@posix_permissions
def test_check_exits_2_for_an_accept_file_nobody_can_read(
    root: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The same, with a real file whose permissions forbid reading it."""
    _ladder(root, "a.md", ["a\n", "a\nb\n"])
    accept = tmp_path / "accept.txt"
    accept.write_text("# nothing accepted\n", encoding="utf-8")
    accept.chmod(0)
    try:
        code = _run("check", root, "--accept", accept)
    finally:
        accept.chmod(stat.S_IRUSR | stat.S_IWUSR)

    out = "".join(capsys.readouterr().out.split())
    assert code == 2
    assert "Cannotusetheacceptfile:" in out
    assert "accept.txt" in out


def test_check_json_report_names_the_kind_of_each_copy(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`--json` keeps each kind and counts decoded characters, including zero for empty."""
    monkeypatch.setattr(copies, "TEXT_SIZE_LIMIT", 10)
    _ladder(root, "a.md", ["\ufeffhé\r\n", "", "x" * 30])
    (root / "a (3).md").write_bytes(b"\xff\xfe binary")
    report_path = tmp_path / "report.json"

    _run("check", root, "--json", report_path)

    (group,) = json.loads(report_path.read_text(encoding="utf-8"))["groups"]
    assert [c["kind"] for c in group["copies"]] == ["text", "empty", "too large", "binary"]
    assert [c["characters"] for c in group["copies"]] == [4, 0, None, None]


def test_scan_and_check_list_lone_numbered_files_after_the_summary(
    root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Both commands print the section after the summary, and the exit codes do not change."""
    _ladder(root, "a.md", ["a\n", "a\nb\n"])
    (root / "sub").mkdir()
    (root / "sub" / "notes (1).md").write_text("x", encoding="utf-8")
    (root / "Holiday (2001).md").write_text("x", encoding="utf-8")

    scan_code = _run("scan", root)
    scan_out = capsys.readouterr().out
    check_code = _run("check", root)
    check_out = capsys.readouterr().out

    assert (scan_code, check_code) == (0, 0)
    assert "Lone numbered files (1)" in scan_out
    assert "sub/notes (1).md" in scan_out
    assert "Holiday" not in scan_out
    assert scan_out.index("files scanned") < scan_out.index("Lone numbered files")
    assert scan_out.index("Lone numbered files") < scan_out.index("Copies (size, modified)")
    assert "Lone numbered files (1)" in check_out
    assert "sub/notes (1).md" in check_out
    assert check_out.index("files scanned") < check_out.index("Lone numbered files")
    assert check_out.index("Lone numbered files") < check_out.index("Rules")


def test_scan_and_check_print_no_lone_section_without_lone_files(
    root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A folder without lone numbered files gets no heading for them."""
    _ladder(root, "a.md", ["a\n", "a\nb\n"])

    _run("scan", root)
    _run("check", root)

    assert "Lone numbered files" not in capsys.readouterr().out


def test_check_json_lists_lone_files_with_the_paths_of_the_other_path_lists(
    root: Path, tmp_path: Path
) -> None:
    """`lone_files` holds paths as walked, like `numbered_dirs`, and is empty without any."""
    (root / "sub").mkdir()
    (root / "sub" / "notes (1).md").write_text("x", encoding="utf-8")
    (root / "Projects (1)").mkdir()
    with_lone = tmp_path / "with.json"
    without_lone = tmp_path / "without.json"
    other = tmp_path / "other"
    _ladder(other, "a.md", ["a\n", "a\nb\n"])

    _run("check", root, "--json", with_lone)
    _run("check", other, "--json", without_lone)

    report = json.loads(with_lone.read_text(encoding="utf-8"))
    assert report["lone_files"] == [str(root / "sub" / "notes (1).md")]
    assert report["numbered_dirs"] == [str(root / "Projects (1)")]
    assert json.loads(without_lone.read_text(encoding="utf-8"))["lone_files"] == []


def test_clean_leaves_lone_numbered_files_alone(root: Path, tmp_path: Path) -> None:
    """`clean --apply` cleans groups and never renames or moves a lone numbered file."""
    _ladder(root, "a.md", ["a\n", "a\nb\n"])
    lone = root / "notes (1).md"
    lone.write_text("x", encoding="utf-8")

    code = _run("clean", root, "--apply", "--yes", "--backup-dir", tmp_path / "bk")

    assert code == 0
    assert sorted(p.name for p in root.iterdir()) == ["a.md", "notes (1).md"]
    assert lone.read_text(encoding="utf-8") == "x"


def test_check_write_flagged_then_clean_accept(root: Path, tmp_path: Path) -> None:
    """Flagged groups written by `check` are accepted by `clean` once uncommented."""
    _ladder(root, "a.md", ["longer text", "short"])
    flagged = tmp_path / "flagged.txt"

    assert _run("check", root, "--write-flagged", flagged) == 2
    bk = tmp_path / "bk"
    unedited = _run("clean", root, "--accept", flagged, "--apply", "--yes", "--backup-dir", bk)
    _uncomment_all(flagged)
    code = _run("clean", root, "--accept", flagged, "--apply", "--yes", "--backup-dir", bk)

    assert unedited == 2
    assert code == 0
    assert sorted(p.name for p in root.iterdir()) == ["a.md"]
    assert (root / "a.md").read_text(encoding="utf-8") == "short"


def test_keep_all_without_plain_previews_and_records_each_rename(
    root: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str], wide_console: None
) -> None:
    """Two distinct notes get separate names, verified snapshots and a recoverable plan."""
    folder = root / "notes"
    folder.mkdir()
    files = {" draft (1).md": b"first", " draft (3).md": b"another"}
    for name, data in files.items():
        (folder / name).write_bytes(data)
    review, backup = tmp_path / "review", tmp_path / "backup"
    assert _run("check", root, "--write-flagged", review) == 2
    header = review.read_text(encoding="utf-8").split("\n\n", 1)[0]
    assert "keep-all" in header
    args = ("clean", root, "--accept", review)
    assert _run(*args) == 2
    _keep_all(review)
    reviewed = review.read_bytes()
    assert _run("check", root, "--write-flagged", review) == 2
    assert review.read_bytes() == reviewed

    capsys.readouterr()
    assert _run(*args) == 0
    preview = capsys.readouterr().out
    assert "keep-all" in preview
    targets = [" draft - 1.md", " draft - 3.md"]
    for source, target in zip(files, targets, strict=True):
        assert source in preview
        assert target in preview
        assert (folder / source).read_bytes() == files[source]
    assert _run(*args, "--apply", "--yes", "--backup-dir", backup) == 0
    manifest = json.loads((backup / "manifest.json").read_bytes())
    (plan,) = manifest["plan"]
    assert plan["acceptance"] == {"method": "keep-all"}
    assert plan["move"] == []
    pairs = [
        (str(folder / source), str(folder / target))
        for source, target in zip(files, targets, strict=True)
    ]
    assert [(r["from"], r["to"]) for r in plan["rename"]] == pairs
    journal = [json.loads(row) for row in (backup / "journal.jsonl").read_bytes().splitlines()]
    assert [r["action"] for r in journal] == ["backup", "backup", "rename", "rename"]
    assert [(r["from"], r["to"]) for r in journal[2:]] == pairs
    for source, target in zip(files, targets, strict=True):
        assert (backup / "files/notes" / source).read_bytes() == files[source]
        assert (folder / target).read_bytes() == files[source]
    assert sorted(p.name for p in folder.iterdir()) == targets
    assert _run("check", root) == 0
    assert not scan_folder(root).groups


def test_keep_all_with_plain_and_other_decisions(root: Path, tmp_path: Path) -> None:
    """A trusted match cannot displace keep-all or ordinary manual review."""
    review, trusted, backup = tmp_path / "review", tmp_path / "trusted", tmp_path / "bk"
    for name in ("all.md", "manual.md", "automatic.md"):
        _ladder(root, name, ["longer", "new"])
        _ladder(trusted, name, ["new"])
    plain = root / "all.md"
    before = plain.stat()
    assert _run("check", root, "--write-flagged", review) == 2
    _keep_all(review, "all.md")
    text = review.read_text(encoding="utf-8")
    review.write_text(re.sub(r"(?m)^# (?=[0-9a-f]{16}  manual\.md$)", "", text), encoding="utf-8")
    report = tmp_path / "report.json"
    args = (root, "--accept", review, "--trust-from", trusted)
    assert _run("check", *args, "--json", report) == 1
    groups = json.loads(report.read_bytes())["groups"]
    assert [g["acceptance"]["method"] for g in groups] == ["keep-all", "trust-from", "accept"]
    assert groups[0]["kept"] is None
    assert [c["target"] for c in groups[0]["copies"]] == ["all.md", "all - 1.md"]
    assert _run("check", root, "--json", report) == 2
    assert all(g["acceptance"] is None for g in json.loads(report.read_bytes())["groups"])
    assert _run("clean", *args, "--apply", "--yes", "--backup-dir", backup) == 0
    assert os.path.samestat(before, plain.stat())
    assert plain.read_bytes() == b"longer"
    assert (root / "all - 1.md").read_bytes() == b"new"
    assert (backup / "files/all.md").read_bytes() == b"longer"
    assert not (backup / "originals/all.md").exists()
    for name in ("manual.md", "automatic.md"):
        assert (root / name).read_bytes() == b"new"
        assert (backup / "originals" / name).read_bytes() == b"longer"


def test_keep_all_still_applies_when_only_times_change(
    root: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A newly clear verdict cannot override a matching decision."""
    plain, copy = _ladder(root, "a.md", ["a\n", "a\nb\n"])
    _set_mtime(copy, T0 - 10**9)
    review, backup = tmp_path / "review", tmp_path / "bk"
    assert _run("check", root, "--write-flagged", review) == 2
    _keep_all(review)
    _set_mtime(copy, T0 + 10**9)
    capsys.readouterr()
    assert _run("check", root, "--accept", review) == 0
    output = capsys.readouterr().out
    assert "keep-all" in output
    assert "keep (max)" not in output
    assert _run("clean", root, "--accept", review, "--apply", "--yes", "--backup-dir", backup) == 0
    assert plain.read_bytes() == b"a\n"
    assert (root / "a - 1.md").read_bytes() == b"a\nb\n"


def test_keep_all_in_numbered_folder_needs_consent_and_complete_scan(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Keep the original suffixes and spelling, with folder safeguards intact."""
    folder = root / "docs (1)"
    folder.mkdir()
    (folder / ".env (3)").mkdir()
    for name in (".env (2)", ".env (4)", "x (1).tar.gz", "X.TAR (2).GZ"):
        (folder / name).write_bytes(name.encode())
    review, backup = tmp_path / "review", tmp_path / "bk"
    assert _run("check", root, "--write-flagged", review) == 2
    _keep_all(review)
    args = ("clean", root, "--accept", review, "--apply", "--yes", "--backup-dir", backup)
    assert _run(*args) == 0
    assert not backup.exists()
    (root / "locked").mkdir()
    with monkeypatch.context() as patch:
        _make_unlistable(patch, root / "locked")
        assert _run(*args, "--include-warned", "--skip-flagged") == 2
    assert not backup.exists()
    assert _run(*args, "--include-warned") == 0
    assert {p.name for p in folder.iterdir()} == {
        ".env - 2",
        ".env - 4",
        ".env (3)",
        "x - 1.tar.gz",
        "X - 2.TAR.GZ",
    }


@pytest.mark.parametrize(
    "problem", ["duplicate", "conflict", "missing", "now clear", "trusted", "rule 9", "separator"]
)
def test_bad_keep_all_refuses_whole_selection(
    root: Path,
    tmp_path: Path,
    problem: str,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refuse a bad `keep-all` decision before trusted matching in both `check` and `clean`.

    Even with flagged groups skipped and warned groups included, all numbered
    copies must stay in place and no backup folder may be created.

    Args:
        root: Folder with a potential trusted match, a clear group and the reviewed group.
        tmp_path: Parent of the review file, trusted tree and proposed backup.
        problem: Duplicate or conflicting decisions, a missing group, a rule 9
            failure or a line separator in the name. The `now clear` and `trusted`
            cases change the reviewed bytes to clear the group or match a trusted file.
        capsys: Capture the `keep-all` diagnostic.
        monkeypatch: Record any attempt to match a group against the trusted tree.
    """
    review, trusted, backup = tmp_path / "review", tmp_path / "trusted", tmp_path / "bk"
    # Even an earlier group with qualifying evidence must wait for all keep-all decisions.
    _ladder(root, "a.md", ["longer", "new"])
    _ladder(trusted, "a.md", ["new"])
    _ladder(root, "clear.md", ["a\n", "a\nb\n"])
    match = Mock(wraps=rules.trusted_match)
    monkeypatch.setattr(rules, "trusted_match", match)
    name = "b\u2028x.md" if problem == "separator" else "b.md"
    plain, copy = _ladder(root, name, ["longer\n", "" if problem == "rule 9" else "new"])
    _ladder(trusted, name, ["edit"])
    group = check_folder(scan_folder(root)).groups[1]
    entry = f"{fingerprint(group.contents)}  {name}\n"
    text = f"keep-all {entry}"
    if problem == "duplicate":
        text += text
    elif problem == "conflict":
        text += entry
    elif problem == "missing":
        text += "keep-all 0123456789abcdef  absent.md\n"
    elif problem == "now clear":
        copy.write_bytes(plain.read_bytes() + b"more\n")
    elif problem == "trusted":
        copy.write_bytes(b"edit")
    review.write_bytes(text.encode())
    args = (root, "--accept", review, "--trust-from", trusted)
    assert _run("check", *args) == 2
    assert (
        _run(
            "clean",
            *args,
            "--skip-flagged",
            "--include-warned",
            "--apply",
            "--yes",
            "--backup-dir",
            backup,
        )
        == 2
    )
    assert "keep-all" in capsys.readouterr().out
    match.assert_not_called()
    assert not backup.exists()
    assert (root / "a (1).md").exists()
    assert (root / "clear (1).md").exists()
    assert copy.exists()


@pytest.mark.parametrize(
    "occupant", ["alias", "case", "directory", "link", "numbered link", "lone", "group"]
)
def test_keep_all_refuses_taken_names_before_cleanup(
    root: Path, tmp_path: Path, occupant: str
) -> None:
    """A conflicting destination blocks even earlier groups and ordinary planned renames."""
    review, backup = tmp_path / "review", tmp_path / "bk"
    _ladder(root, "a.md", ["a\n", "a\nb\n"])
    plain, copy = _ladder(root, "b.md", ["longer", "x"])
    target = root / "b - 1.md"
    if occupant == "alias":
        target.hardlink_to(copy)
    elif occupant == "case":
        (root / "B - 1.MD").write_bytes(b"taken")
    elif occupant == "directory":
        target.mkdir()
    elif occupant == "link":
        make_dangling_link(target, tmp_path)
    elif occupant == "numbered link":
        outside = tmp_path / "outside"
        outside.mkdir()
        make_folder_link(root / "b (2).md", outside)
    elif occupant == "lone":
        (root / "B - 1 (2001).md").write_bytes(b"another")
    else:
        (root / "b - 1 (3) (1).md").write_bytes(b"one")
        (root / "b - 1 (3) (2).md").write_bytes(b"two")
    assert _run("check", root, "--write-flagged", review) == 2
    _keep_all(review, "b.md")
    _uncomment_all(review)
    args = ("clean", root, "--accept", review, "--skip-flagged", "--include-warned")
    assert _run(*args) == 2
    assert _run(*args, "--apply", "--yes", "--backup-dir", backup) == 2
    assert not backup.exists()
    assert plain.exists()
    assert copy.exists()
    assert (root / "a (1).md").exists()


@pytest.mark.parametrize("arrival", ["new copy", "new target", "edit"])
def test_keep_all_rechecks_after_snapshots(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, arrival: str
) -> None:
    """A competing file or late edit during the backup prevents even the first rename."""
    review, backup = tmp_path / "review", tmp_path / "bk"
    plain, first, last = _ladder(root, "x.md", ["longer", "one", "two"])
    assert _run("check", root, "--write-flagged", review) == 2
    _keep_all(review)
    late = {"new copy": "x (3).md", "new target": "X - 2 (1).md", "edit": plain.name}[arrival]
    before_first_call(
        monkeypatch, cleanup, "_append_journal", lambda: (root / late).write_bytes(b"edit")
    )
    assert _run("clean", root, "--accept", review, "--apply", "--yes", "--backup-dir", backup) == 1
    assert (backup / "files/x.md").read_bytes() == b"longer"
    assert (root / late).read_bytes() == b"edit"
    assert first.exists()
    assert last.exists()


@pytest.mark.parametrize(
    "event", ["arrival", "edit", "extra", "interrupt", "journal", "journal and manifest"]
)
def test_partial_keep_all_stops_with_recovery_paths(
    root: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    event: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A partial rename is never reported as skipped, even without any moves to originals/."""
    review, backup = tmp_path / "review", tmp_path / "bk"
    _ladder(root, "x.md", ["longer", "one", "two"])
    _ladder(root, "z.md", ["a\n", "a\nb\n"])
    assert _run("check", root, "--write-flagged", review) == 2
    _keep_all(review)
    rename = cleanup.rename_without_replacing

    def rename_then_change(source: Path, target: Path) -> None:
        """Race a real rename or interrupt the run before recording it.

        Args:
            source: Numbered file.
            target: Its new name.

        Raises:
            KeyboardInterrupt: When simulating Ctrl+C before the journal entry.
            FileExistsError: When a competing file wins the destination.
        """
        if event == "arrival" and source.name == "x (2).md":
            target.write_bytes(b"another")
        rename(source, target)
        if event == "interrupt":
            raise KeyboardInterrupt
        if event in {"journal", "journal and manifest"}:
            (tmp_path / "linked").hardlink_to(backup / "journal.jsonl")
        if event == "journal and manifest":
            (backup / "manifest.json.tmp").mkdir()
        if source.name == "x (2).md":
            if event == "edit":
                (root / "x - 1.md").write_bytes(b"late")
            elif event == "extra":
                (root / "x - 2 (1).md").write_bytes(b"late")

    monkeypatch.setattr(cleanup, "rename_without_replacing", rename_then_change)
    code = _run("clean", root, "--accept", review, "--apply", "--yes", "--backup-dir", backup)
    assert code == (130 if event == "interrupt" else 3)
    output = " ".join(capsys.readouterr().out.split())
    assert "manifest.json" in output
    assert (root / "z (1).md").exists()
    assert (backup / "files/x (1).md").read_bytes() == b"one"
    assert (backup / "files/x (2).md").read_bytes() == b"two"
    manifest = json.loads((backup / "manifest.json").read_bytes())
    assert Path(manifest["plan"][0]["rename"][0]["to"]).exists()
    if event == "journal and manifest":
        assert manifest["groups"] == []
        assert "stopped" in output
        assert "earlier snapshot" in output
        assert "journal.jsonl may be missing" in output
    else:
        assert manifest["groups"][0]["status"] == "stopped"
    if event == "arrival":
        assert (root / "x - 2.md").read_bytes() == b"another"
        assert (root / "x (2).md").read_bytes() == b"two"
    if event == "journal":
        assert manifest["groups"][0]["actions"][-1]["action"] == "rename"
    if event in {"journal", "journal and manifest"}:
        assert (root / "x (2).md").read_bytes() == b"two"
        rows = (tmp_path / "linked").read_bytes().splitlines()
        assert [json.loads(row)["action"] for row in rows] == ["backup"] * 3


def test_accept_file_round_trip_for_names_with_a_leading_space(
    root: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A path that starts with a space is written and read back as it is, so it is accepted."""
    _ladder(root, " lead.md", ["longer text", "short"])
    flagged = tmp_path / "flagged.txt"
    _run("check", root, "--write-flagged", flagged)
    _uncomment_all(flagged)
    capsys.readouterr()

    code = _run("check", root, "--accept", flagged)

    assert code == 1  # accepted: the red rule 3 counts as yellow
    assert "match no group" not in capsys.readouterr().out


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX allows literal backslashes")
@pytest.mark.parametrize("removed", [None, "literal", "nested"])
@pytest.mark.parametrize("prefix", ["", "keep-all "])
def test_backslash_review_is_refused_even_after_either_group_disappears(
    root: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    removed: str | None,
    prefix: str,
) -> None:
    """A handwritten or stale entry must never authorize cleanup of the other group."""
    groups = {
        "literal": _ladder(root, r"sub\a.md", ["longer", "short"]),
        "nested": _ladder(root / "sub", "a.md", ["longer", "short"]),
    }
    first, second = check_folder(scan_folder(root)).groups
    fp = fingerprint(first.contents)
    assert fp == fingerprint(second.contents)
    review, backup = tmp_path / "review", tmp_path / "backup"
    review.write_bytes(f"# old review\n{prefix}{fp}  sub\\a.md\r\n".encode())
    if removed is not None:
        for path in groups.pop(removed):
            path.unlink()

    args = (root, "--accept", review)
    assert _run("check", *args) == 2
    out = " ".join(capsys.readouterr().out.split())
    assert "line 2" in out
    assert "backslash" in out
    assert "check --write-flagged" in out
    assert "use /" in out
    assert _run("clean", *args, "--skip-flagged", "--apply", "--yes", "--backup-dir", backup) == 2
    assert "backslash" in capsys.readouterr().out
    assert not backup.exists()
    for plain, copy in groups.values():
        assert plain.read_bytes() == b"longer"
        assert copy.read_bytes() == b"short"


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX allows literal backslashes")
@pytest.mark.parametrize(
    ("name", "first", "second"),
    [
        ("b\u2028c.md", "backslash", "line separator"),
        ("0\u2028c.md", "line separator", "backslash"),
    ],
)
def test_literal_backslashes_are_reported_separately_from_rule_9_and_line_separators(
    root: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    name: str,
    first: str,
    second: str,
) -> None:
    """Rule 9 comes first, then path omissions in scan order, with no entry to accept."""
    folder = root / r"sub\dir"
    _ladder(folder, "a.md", ["longer", "short"])
    _ladder(folder, "empty.md", ["", ""])
    _ladder(folder, name, ["longer", "short"])
    review = tmp_path / "review"

    assert _run("check", root, "--write-flagged", review) == 2
    out = " ".join(capsys.readouterr().out.split())
    assert out.endswith(
        f"1 of them cannot be accepted (rule 9); 1 without an entry ({first} in path); "
        f"1 without an entry ({second} in path)"
    )
    assert "--accept" not in out
    assert _run("clean", root, "--accept", review) == 2
    refusal = capsys.readouterr().out
    assert "backslash" in refusal
    assert "--accept" not in refusal


def test_flagged_file_for_a_name_with_a_line_separator_is_readable_and_accepts_nothing(
    root: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The file written for such a name is not rejected as unreadable; `clean` still refuses."""
    _ladder(root, f"a{chr(0x2028)}b.md", ["longer text", "short"])
    flagged = tmp_path / "flagged.txt"
    assert _run("check", root, "--write-flagged", flagged) == 2
    out = " ".join(capsys.readouterr().out.split())
    assert "1 without an entry (line separator in path)" in out
    assert "cannot be accepted (rule 9)" not in out
    header = flagged.read_text(encoding="utf-8").split("\n\n", 1)[0]
    assert "line separator" in header

    code = _run("clean", root, "--accept", flagged)

    out = " ".join(capsys.readouterr().out.split())
    assert code == 2
    assert "Cannot use the accept file" not in out
    assert "flagged" in out


def test_handwritten_entry_for_a_line_separator_cannot_authorize_cleanup(
    root: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A path omitted from the generated review file stays protected even with a valid hash."""
    name = "a\u2028b.md"
    paths = _ladder(root, name, ["longer text", "short"])
    (group,) = check_folder(scan_folder(root)).groups
    review = tmp_path / "review.txt"
    backup = tmp_path / "backup"
    assert _run("clean", root) == 2
    assert "--accept" not in capsys.readouterr().out
    review.write_bytes(f"{fingerprint(group.contents)}  {name}\n".encode())

    assert _run("clean", root, "--accept", review, "--apply", "--yes", "--backup-dir", backup) == 2

    assert "line separator" in " ".join(capsys.readouterr().out.split())
    assert all(path.exists() for path in paths)
    assert not backup.exists()


def test_check_write_flagged_says_which_groups_cannot_be_accepted(
    root: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Each omitted entry counts once, even if a rule 9 group also has a line separator."""
    _ladder(root, "e.md", ["", ""])
    _ladder(root, "bad.md", ["longer text", "short"])
    _ladder(root, "empty\u2028name.md", ["", ""])
    _ladder(root, "other\u2028name.md", ["longer text", "short"])
    flagged = tmp_path / "flagged.txt"

    assert _run("check", root, "--write-flagged", flagged) == 2

    out = " ".join(capsys.readouterr().out.split())
    assert "4 flagged group(s) written" in out
    assert "2 of them cannot be accepted (rule 9)" in out
    assert "1 without an entry (line separator in path)" in out
    assert "--accept" in out
    assert _run("clean", root, "--accept", flagged) == 2
    refusal = " ".join(capsys.readouterr().out.split()).partition("Not cleaning:")[2]
    assert "2 fail rule 9" in refusal
    assert "--accept" in refusal

    _uncomment_all(flagged)
    assert _run("clean", root, "--accept", flagged) == 2
    out = " ".join(capsys.readouterr().out.split())
    assert "3 groups are flagged red" in out
    assert "--accept" not in out
    assert "--skip-flagged" in out


def test_check_names_accepted_paths_of_groups_that_fail_rule_9(
    root: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """An entry added by hand for such a group is reported, and the group stays flagged."""
    _ladder(root, "e.md", ["", ""])
    flagged = tmp_path / "flagged.txt"
    group = check_folder(scan_folder(root)).groups[0]
    flagged.write_text(f"{fingerprint(group.contents)}  e.md\n", encoding="utf-8")

    code = _run("check", root, "--accept", flagged)

    out = " ".join(capsys.readouterr().out.split())
    assert code == 2
    assert "fail rule 9 and cannot be accepted: e.md" in out
    assert "changed since" not in out
    assert _run("clean", root, "--accept", flagged, "--apply", "--yes") == 2
    assert (root / "e (1).md").exists()


def test_check_lists_each_ignored_review_once_in_warning_order(
    root: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str], wide_console: None
) -> None:
    """Rule 9 takes priority over path problems, which retain review order despite stale hashes."""
    names = ["z.md", "z\u2028x.md", "empty\u2028x.md", "gone.md", "a\u2028x.md", "a.md"]
    for name in names:
        if name != "gone.md":
            _ladder(root, name, ["longer", "" if name.startswith("empty") else "new"])
    review = tmp_path / "review.txt"
    review.write_bytes("".join(f"0123456789abcdef  {name}\n" for name in names).encode())

    assert _run("check", root, "--accept", review) == 2

    warnings = capsys.readouterr().out.partition("Folder:")[0].strip().split("\n")
    assert warnings == [
        "1 accepted path(s) match no group: gone.md",
        "1 accepted group(s) fail rule 9 and cannot be accepted: empty\u2028x.md",
        (
            "2 group(s) cannot be accepted because their paths contain a line separator: "
            r"'z\u2028x.md', 'a\u2028x.md'"
        ),
        "2 group(s) changed since the review. Ignoring their --accept entries: a.md, z.md",
    ]


def test_check_reports_stale_acceptance(
    root: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """An accepted group that changed after review is reported and stays flagged."""
    _ladder(root, "a.md", ["longer text", "short"])
    flagged = tmp_path / "flagged.txt"
    _run("check", root, "--write-flagged", flagged)
    _uncomment_all(flagged)
    (root / "a (1).md").write_text("tiny", encoding="utf-8")  # still smaller: still red
    capsys.readouterr()

    assert _run("check", root, "--accept", flagged) == 2
    assert "changed since" in capsys.readouterr().out


def test_clean_dry_run_changes_nothing(root: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Without `--apply`, `clean` only prints the plan."""
    paths = _ladder(root, "a.md", ["a\n", "a\nb\n"])

    assert _run("clean", root) == 0

    assert all(p.exists() for p in paths)
    assert "Dry run" in capsys.readouterr().out


@pytest.mark.parametrize("keep_all", [False, True], ids=["ordinary", "reviewed keep-all"])
def test_streamed_drive_allows_review_but_refuses_cleanup_before_confirmation(
    root: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    wide_console: None,
    *,
    keep_all: bool,
) -> None:
    """Neither an ordinary plan nor explicit approval authorizes changes on streamed Drive.

    Args:
        root: Scanned folder.
        tmp_path: Parent of the review and proposed backup.
        monkeypatch: Simulates the Windows volume and records any prompt.
        capsys: Captures the preview and refusal.
        wide_console: Avoids wrapping the message.
        keep_all: Use a reviewed group with two approved renames and skip the prompt.
    """
    data = ["longer note", "one", "two"] if keep_all else ["a\n", "a\nb\n", "a\nb\nc\n"]
    _ladder(root, "note.md", data)
    original = {p.name: p.read_bytes() for p in root.iterdir()}
    backup = tmp_path / "backup"
    options: list[str | Path] = []
    _streamed_drive(monkeypatch)
    assert _run("scan", root) == 0
    if keep_all:
        review = tmp_path / "review"
        assert _run("check", root, "--write-flagged", review) == 2
        _keep_all(review)
        options = ["--accept", review, "--yes", "--skip-flagged", "--include-warned"]
    else:
        assert _run("check", root) == 0
    assert _run("clean", root, *options) == 0
    preview = capsys.readouterr().out
    assert "Dry run" in preview
    if keep_all:
        assert "note - 2.md" in preview

    questions = _record_confirmations(monkeypatch, answer=True)
    assert _run("clean", root, *options, "--apply", "--backup-dir", backup) == 2

    message = capsys.readouterr().out
    assert "streamed Google Drive" in message
    assert "without --apply" in message
    assert "note.md" not in message
    assert not questions
    assert not backup.exists()
    assert {p.name: p.read_bytes() for p in root.iterdir()} == original


@pytest.mark.parametrize("with_group", [False, True], ids=["empty", "selected"])
@pytest.mark.parametrize("missing", ["device", "inode"])
def test_zero_root_identifier_allows_review_but_refuses_apply(
    root: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    missing: str,
    *,
    with_group: bool,
) -> None:
    """Even matching zero identifiers cannot establish that the scanned folder is unchanged.

    Args:
        root: Scanned folder.
        tmp_path: Parent of the proposed backup.
        monkeypatch: Supplies a missing identifier and records any prompt.
        capsys: Captures the refusal.
        missing: Component the filesystem cannot supply.
        with_group: Include a clear group or leave the selection empty.
    """
    paths = _ladder(root, "note.md", ["a\n", "a\nb\n"]) if with_group else []
    backup = tmp_path / "backup"
    lstat = Path.lstat

    def missing_identifier(path: Path) -> os.stat_result:
        """Return the normal entry type but no usable identity for the root."""
        info = lstat(path)
        if path != root:
            return info
        inode = 0 if missing == "inode" else info.st_ino
        device = 0 if missing == "device" else info.st_dev
        return os.stat_result((info.st_mode, inode, device, *info[3:]))

    monkeypatch.setattr(Path, "lstat", missing_identifier)
    assert _run("scan", root) == 0
    assert _run("check", root) == 0
    assert _run("clean", root) == 0
    capsys.readouterr()
    questions = _record_confirmations(monkeypatch, answer=True)
    assert _run("clean", root, "--apply", "--backup-dir", backup) == 2
    message = capsys.readouterr().out
    assert "identity" in message
    assert "without --apply" in message
    assert not questions
    assert not backup.exists()
    assert all(p.exists() for p in paths)


def test_clean_rechecks_the_volume_after_confirmation(
    root: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    wide_console: None,
) -> None:
    """A changed mount at the prompt prevents even the first backup write."""
    paths = _ladder(root, "note.md", ["a\n", "a\nb\n"])
    backup = tmp_path / "backup"
    questions = _record_confirmations(monkeypatch, answer=True)
    before_first_call(monkeypatch, Confirm, "ask", lambda: _streamed_drive(monkeypatch))

    assert _run("clean", root, "--apply", "--backup-dir", backup) == 2

    assert questions
    assert "streamed Google Drive" in capsys.readouterr().out
    assert not backup.exists()
    assert all(p.exists() for p in paths)


def test_clean_refuses_an_unknown_volume_without_exposing_probe_details(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Failure to identify the volume blocks writes without claiming it is Google Drive."""
    backup = tmp_path / "backup"

    def unavailable(folder: Path) -> None:
        """Simulate a Windows error with private details."""
        raise OSError("private volume details")

    monkeypatch.setattr(cleanup, "_windows_volume", unavailable)
    assert _run("clean", root) == 0
    capsys.readouterr()
    assert _run("clean", root, "--apply", "--yes", "--backup-dir", backup) == 2

    message = capsys.readouterr().out
    assert "Cannot check the Windows volume" in message
    assert "Google Drive" not in message
    assert "private volume details" not in message
    assert not backup.exists()


@pytest.mark.parametrize("options", [(), ("--yes", "--skip-flagged", "--include-warned")])
def test_clean_refuses_an_incomplete_scan_before_confirmation(
    root: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    wide_console: None,
    options: tuple[str, ...],
) -> None:
    """A missed sibling folder blocks cleanup before any prompt or change.

    Args:
        root: Scanned folder.
        tmp_path: Parent of the proposed backup folder.
        monkeypatch: Simulates the listing error and records confirmation prompts.
        capsys: Captures the refusal and the name of the unreadable folder.
        wide_console: Keeps the folder heading on one line.
        options: Run with the defaults or bypass confirmation and include warned groups.
    """
    plain, copy = _ladder(root / "ok", "a.md", ["a\n", "a\nb\n"])
    (root / "locked").mkdir()
    _make_unlistable(monkeypatch, root / "locked")
    questions = _record_confirmations(monkeypatch, answer=True)
    backup = tmp_path / "backup"

    code = _run("clean", root, "--apply", "--backup-dir", backup, *options)

    assert code == 2
    assert not questions
    assert not backup.exists()
    assert plain.read_bytes() == b"a\n"
    assert copy.read_bytes() == b"a\nb\n"
    out = capsys.readouterr().out
    assert "Not cleaning:" in out
    assert "incomplete scan" in out
    assert _section(out, "Folders that could not be listed (1)") == ["locked"]


def test_clean_incomplete_scan_with_no_groups(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """An unlistable root cannot establish that there is nothing to clean."""
    _make_unlistable(monkeypatch, root)
    backup = tmp_path / "backup"

    assert _run("clean", root) == 1
    assert _run("clean", root, "--skip-flagged") == 1
    assert _run("clean", root, "--apply", "--yes", "--backup-dir", backup) == 2

    assert not backup.exists()
    assert "Nothing to clean." not in capsys.readouterr().out


def test_clean_dry_run_shows_a_partial_plan_unless_flagged_groups_block_it(
    root: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    wide_console: None,
) -> None:
    """A red group blocks a dry run unless skipped. Apply always refuses the incomplete scan."""
    _ladder(root, "clear.md", ["a\n", "a\nb\n"])
    _ladder(root, "red.md", ["longer text", "short"])
    _ladder(root, "warned.md", ["a\nb\n", "a\nc\nd\n"])
    (root / "locked").mkdir()
    _make_unlistable(monkeypatch, root / "locked")

    assert _run("check", root) == 2
    assert "incomplete scan" in _verdict(capsys.readouterr().out)
    assert _run("clean", root) == 2
    assert "Not cleaning: 1 group is flagged red" in capsys.readouterr().out
    backup = tmp_path / "backup"
    assert _run("clean", root, "--apply", "--yes", "--backup-dir", backup) == 2
    assert "Not cleaning: incomplete scan" in capsys.readouterr().out
    assert not backup.exists()
    assert _run("clean", root, "--skip-flagged") == 1

    out = capsys.readouterr().out
    assert _section(out, "Folders that could not be listed (1)") == ["locked"]
    assert "incomplete scan" in out
    assert "Partial plan" in out
    assert "Left alone: 1 flagged and 1 warned groups" in out
    assert "clear.md" in out
    assert "Add --apply" not in out
    assert "--include-warned" not in out


def test_clean_can_apply_when_the_unlistable_folder_is_excluded(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An intentional exclusion leaves the scan complete."""
    plain, copy = _ladder(root, "a.md", ["a\n", "a\nb\n"])
    (root / "locked").mkdir()
    _make_unlistable(monkeypatch, root / "locked")
    backup = tmp_path / "backup"

    code = _run(
        "clean", root, "--exclude-dir", "locked", "--apply", "--yes", "--backup-dir", backup
    )

    assert code == 0
    assert plain.read_bytes() == b"a\nb\n"
    assert not copy.exists()


def test_clean_leaves_warned_groups_unless_included(root: Path, tmp_path: Path) -> None:
    """Warned groups are cleaned only with `--include-warned`."""
    warned = _ladder(root, "w.md", ["a\nb\n", "a\nc\nd\n"])
    _ladder(root, "c.md", ["a\n", "a\nb\n"])

    first = _run("clean", root, "--apply", "--yes", "--backup-dir", tmp_path / "bk1")
    kept_warned = all(p.exists() for p in warned)
    second = _run(
        "clean", root, "--apply", "--yes", "--include-warned", "--backup-dir", tmp_path / "bk2"
    )

    assert first == 0
    assert kept_warned
    assert not (root / "c (1).md").exists()
    assert second == 0
    assert sorted(p.name for p in root.iterdir()) == ["c.md", "w.md"]


def test_yellow_verdict_about_the_folder_only_does_not_suggest_include_warned(
    root: Path, capsys: pytest.CaptureFixture[str], wide_console: None
) -> None:
    """With no warned group, the verdict names the folder rule and leaves out the option."""
    (root / "Projects (1)").mkdir()

    assert _run("check", root) == 1

    verdict = _verdict(capsys.readouterr().out)
    assert "YELLOW" in verdict
    assert "warnings about the folder only (rule 10)" in verdict
    assert "--include-warned" not in verdict


def test_yellow_verdict_names_rule_1_when_only_that_folder_rule_is_yellow(
    root: Path, capsys: pytest.CaptureFixture[str], wide_console: None
) -> None:
    """Rule 1 alone, with every group clear, is a folder warning too."""
    _ladder(root, "a.md", ["a\n", "a\nb\n"])
    _ladder(root, "b.md", ["a\n", "a\nb\n", "a\nb\nc\n"])

    assert _run("check", root) == 1

    verdict = _verdict(capsys.readouterr().out)
    assert "warnings about the folder only (rule 1)" in verdict
    assert "--include-warned" not in verdict


def test_yellow_verdict_with_a_warned_group_suggests_include_warned(
    root: Path, capsys: pytest.CaptureFixture[str], wide_console: None
) -> None:
    """A warned group gets the suggestion, and the folder is not blamed."""
    _ladder(root, "w.md", ["a\nb\n", "a\nc\nd\n"])

    assert _run("check", root) == 1

    verdict = _verdict(capsys.readouterr().out)
    assert "clean acts on clear and accepted groups, plus --include-warned" in verdict
    assert "folder" not in verdict


def test_yellow_verdict_with_folder_and_group_warnings_names_both(
    root: Path, capsys: pytest.CaptureFixture[str], wide_console: None
) -> None:
    """With a warned group and a numbered folder, the line has the option and the folder rule."""
    _ladder(root, "w.md", ["a\nb\n", "a\nc\nd\n"])
    (root / "Projects (1)").mkdir()

    assert _run("check", root) == 1

    verdict = _verdict(capsys.readouterr().out)
    assert "1 warned" in verdict
    assert "about the folder (rule 10)" in verdict
    assert "plus --include-warned" in verdict


def test_clean_include_warned_keeps_the_as_asked_wording(
    root: Path, capsys: pytest.CaptureFixture[str], wide_console: None
) -> None:
    """With `--include-warned` the verdict says warned groups are cleaned as asked."""
    _ladder(root, "w.md", ["a\nb\n", "a\nc\nd\n"])

    assert _run("clean", root, "--include-warned") == 0

    verdict = _verdict(capsys.readouterr().out)
    assert "and, as asked, on warned ones" in verdict
    assert "plus --include-warned" not in verdict


def test_yellow_verdict_does_not_suggest_include_warned_for_accepted_groups(
    root: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str], wide_console: None
) -> None:
    """An accepted group is cleaned anyway, so the option would change nothing."""
    _ladder(root, "a.md", ["longer text", "short"])
    flagged = tmp_path / "flagged.txt"
    _run("check", root, "--write-flagged", flagged)
    _uncomment_all(flagged)
    capsys.readouterr()

    assert _run("check", root, "--accept", flagged) == 1

    verdict = _verdict(capsys.readouterr().out)
    assert "YELLOW" in verdict
    assert "--include-warned" not in verdict


def test_yellow_verdict_suggests_include_warned_for_an_accepted_group_in_a_numbered_folder(
    root: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str], wide_console: None
) -> None:
    """Acceptance does not cover the numbered folder, so the option still changes the plan."""
    _ladder(root / "Projects (1)", "a.md", ["longer text", "short"])
    flagged = tmp_path / "flagged.txt"
    _run("check", root, "--write-flagged", flagged)
    _uncomment_all(flagged)
    capsys.readouterr()

    assert _run("check", root, "--accept", flagged) == 1

    verdict = _verdict(capsys.readouterr().out)
    assert "plus --include-warned" in verdict


def test_clean_leaves_an_accepted_group_in_a_numbered_folder_unless_included(
    root: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """An accepted group inside a numbered folder is cleaned only with `--include-warned`."""
    _ladder(root / "Projects (1)", "a.md", ["longer text", "short"])
    flagged = tmp_path / "flagged.txt"
    _run("check", root, "--write-flagged", flagged)
    _uncomment_all(flagged)
    capsys.readouterr()

    first = _run(
        "clean", root, "--accept", flagged, "--apply", "--yes", "--backup-dir", tmp_path / "bk1"
    )
    left_alone = sorted(p.name for p in (root / "Projects (1)").iterdir())
    out = " ".join(capsys.readouterr().out.split())
    second = _run(
        "clean",
        root,
        "--accept",
        flagged,
        "--include-warned",
        "--apply",
        "--yes",
        "--backup-dir",
        tmp_path / "bk2",
    )

    assert first == 0
    assert "Nothing to clean." in out
    assert left_alone == ["a (1).md", "a.md"]
    assert second == 0
    assert [p.name for p in (root / "Projects (1)").iterdir()] == ["a.md"]


def test_red_verdict_suggests_accept_for_a_group_that_can_be_accepted(
    root: Path, capsys: pytest.CaptureFixture[str], wide_console: None
) -> None:
    """A group flagged by rule 3 alone can be reviewed and accepted, so the line says how."""
    _ladder(root, "a.md", ["longer text", "short"])

    assert _run("check", root) == 2

    verdict = _verdict(capsys.readouterr().out)
    assert "accept reviewed groups with --accept" in verdict
    assert "--skip-flagged" in verdict


def test_red_verdict_does_not_suggest_accept_when_every_flagged_group_fails_rule_9(
    root: Path, capsys: pytest.CaptureFixture[str], wide_console: None
) -> None:
    """An empty kept copy fails rule 9, which no review can accept, so `--accept` is left out."""
    _ladder(root, "e.md", ["", ""])

    assert _run("check", root) == 2

    verdict = _verdict(capsys.readouterr().out)
    assert "--accept" not in verdict
    assert "leave them out with --skip-flagged" in verdict


def test_clean_leaves_groups_inside_numbered_folders_unless_included(
    root: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Such a group is listed as warned and left alone; `--include-warned` cleans it."""
    _ladder(root / "Projects (1)", "f.md", ["a\n", "a\nb\n"])
    _ladder(root / "Projects (1)" / "sub", "f.md", ["a\n", "a\nb\n"])

    assert _run("clean", root) == 0
    out = " ".join(capsys.readouterr().out.split())
    code = _run("clean", root, "--apply", "--yes", "--backup-dir", tmp_path / "bk1")
    left_alone = sorted(p.name for p in (root / "Projects (1)").iterdir())
    included = _run(
        "clean", root, "--apply", "--yes", "--include-warned", "--backup-dir", tmp_path / "bk2"
    )

    assert "Warned groups (2)" in out
    assert "Projects (1)/f.md" in out
    assert "Nothing to clean." in out
    assert code == 0
    assert left_alone == ["f (1).md", "f.md", "sub"]
    assert included == 0
    assert sorted(p.name for p in (root / "Projects (1)").iterdir()) == ["f.md", "sub"]
    assert sorted(p.name for p in (root / "Projects (1)" / "sub").iterdir()) == ["f.md"]


def test_check_json_report_has_a_rule_10_result_for_groups_in_numbered_folders(
    root: Path, tmp_path: Path
) -> None:
    """`--json` gives those groups a yellow rule 10 result and counts it with the folder's."""
    _ladder(root / "Projects (1)", "f.md", ["a\n", "a\nb\n"])
    _ladder(root, "c.md", ["a\n", "a\nb\n"])
    report_path = tmp_path / "report.json"

    assert _run("check", root, "--json", report_path) == 1

    report = json.loads(report_path.read_text(encoding="utf-8"))
    groups = {g["group"]: g for g in report["groups"]}
    warned = groups["Projects (1)/f.md"]
    (rule_10,) = (r for r in warned["results"] if r["rule"] == 10)
    assert rule_10["status"] == "yellow"
    assert "Projects (1)" in rule_10["detail"]
    assert warned["verdict"] == "yellow"
    assert {r["rule"] for r in groups["c.md"]["results"]} == set(range(2, 10))
    assert next(r for r in report["rules"] if r["rule"] == 10)["counts"] == {"yellow": 2}


def test_diff_distinguishes_a_tab_from_seven_spaces(
    root: Path, capsys: pytest.CaptureFixture[str], wide_console: None
) -> None:
    """Rich would expand the tab after the minus sign to the same seven spaces."""
    _ladder(root, "note.md", ["\tChecklist\n", "       Checklist\n"])

    assert _run("check", root, "--diff") == 1

    output = capsys.readouterr().out
    assert "8: 1 line of other copies not in (1) (plain: 1)" in output
    lines = output.splitlines()
    assert r"[escaped] -\tChecklist" in lines
    assert "+       Checklist" in lines
    assert r"[escaped] lines use \t for a tab and \\ for a backslash." in lines


def test_diff_distinguishes_literal_escapes_from_tabs(
    root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A literal tab spelling stays distinct even within a line containing real tabs."""
    plain = r"\t[red] \\" + "\n"
    kept = "\t" + r"[red] \\" + "\n\t\t" + r"\t[escaped]" + "\t\n"
    _ladder(root, "note.md", [plain, kept])

    assert _run("check", root, "--diff") == 1

    lines = capsys.readouterr().out.splitlines()
    assert r"-\t[red] \\" in lines
    assert r"[escaped] +\t[red] \\\\" in lines
    assert r"[escaped] +\t\t\\t[escaped]\t" in lines


def test_diff_keeps_ordinary_lines_literal(root: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Keep spaces, brackets, literal escapes and LaTeX line breaks with no escape hint."""
    _ladder(root, "m.md", [r"  [red] \text \\", r"   [blue] \t  \\"])

    _run("check", root, "--diff")

    lines = capsys.readouterr().out.splitlines()
    assert r"-  [red] \text \\" in lines
    assert r"+   [blue] \t  \\" in lines
    assert not any("[escaped]" in line for line in lines)


def test_diff_previews_use_checked_text_and_limit_each_older_copy(
    root: Path, capsys: pytest.CaptureFixture[str], wide_console: None
) -> None:
    """The four diffs have 40, 41, zero and 1,004 lines, including the headers."""
    old = b"".join(f"old {n}\r\n".encode() for n in range(36))
    (root / "note.md").write_bytes(old)
    (root / "note (1).md").write_bytes(old + b"\tvisible\r\n")
    (root / "note (2).md").write_bytes(b"kept\n")
    (root / "note (3).md").write_bytes(b"other\n" * 37 + b"\tomitted\n" * 963)
    (root / "note (4).md").write_bytes(b"kept")
    (report,) = check_folder(scan_folder(root), diff=True).groups
    root.rename(root.with_name("moved"))

    cli._print_diffs(report, root)

    # Skip the group heading. A final newline alone produces no diff for copy 2.
    assert capsys.readouterr().out.splitlines()[1:] == [
        "--- plain",
        "+++ (4)",
        "@@ -1,36 +1 @@",
        *(f"-old {n}" for n in range(36)),
        "+kept",
        "--- (1)",
        "+++ (4)",
        "@@ -1,37 +1 @@",
        *(f"-old {n}" for n in range(36)),
        r"[escaped] -\tvisible",
        "... 1 more diff lines",
        r"[escaped] lines use \t for a tab and \\ for a backslash.",
        "--- (3)",
        "+++ (4)",
        "@@ -1,1000 +1 @@",
        *(["-other"] * 37),
        "... 964 more diff lines",
    ]


def test_clean_apply_requires_confirmation_or_yes(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`--apply` asks first; declining changes nothing, `--yes` skips the question."""
    paths = _ladder(root, "a.md", ["a\n", "a\nb\n"])
    questions: list[object] = []

    def decline(question: object, **options: object) -> bool:
        """Record the question and answer no.

        Args:
            question: The question shown to the user.
            **options: Prompt options such as the console.

        Returns:
            bool: Always False.
        """
        questions.append(question)
        return False

    monkeypatch.setattr(Confirm, "ask", decline)

    declined = _run("clean", root, "--apply", "--backup-dir", tmp_path / "bk1")
    assert declined == 1
    assert len(questions) == 1
    assert "files/" in str(questions[0])
    assert "originals/" in str(questions[0])
    assert all(p.exists() for p in paths)

    accepted = _run("clean", root, "--apply", "--yes", "--backup-dir", tmp_path / "bk2")
    assert accepted == 0
    assert sorted(p.name for p in root.iterdir()) == ["a.md"]


def test_clean_counts_end_of_input_at_the_question_as_no(
    root: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """With standard input closed, `--apply` cancels instead of crashing, and changes nothing."""
    paths = _ladder(root, "a.md", ["a\n", "a\nb\n"])
    backup = tmp_path / "bk"
    monkeypatch.setattr("sys.stdin", io.StringIO(""))

    code = _run("clean", root, "--apply", "--backup-dir", backup)

    assert code == 1
    assert "Cancelled; nothing was changed." in capsys.readouterr().out
    assert all(p.exists() for p in paths)
    assert not backup.exists()


def test_clean_proceeds_when_the_answer_is_typed(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The real question still works: "y" and a newline clean the folder."""
    _ladder(root, "a.md", ["a\n", "a\nb\n"])
    monkeypatch.setattr("sys.stdin", io.StringIO("y\n"))

    code = _run("clean", root, "--apply", "--backup-dir", tmp_path / "bk")

    assert code == 0
    assert sorted(p.name for p in root.iterdir()) == ["a.md"]


@pytest.mark.parametrize("below", [False, True], ids=["backup itself", "ancestor"])
def test_clean_rejects_a_dangling_backup_link_before_confirmation(
    root: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    *,
    below: bool,
) -> None:
    """An unusable link is a path error before confirmation, even above the backup folder."""
    paths = _ladder(root, "a.md", ["a\n", "a\nb\n"])
    link = tmp_path / "missing-target"
    make_dangling_link(link, tmp_path)
    backup = link / "backup" if below else link
    questions = _record_confirmations(monkeypatch, answer=True)

    assert _run("clean", root, "--apply", "--backup-dir", backup) == 2

    output = capsys.readouterr().out
    assert "Not cleaning" in output
    assert "another run" not in output
    assert not questions
    assert all(path.exists() for path in paths)


def test_clean_refuses_a_backup_path_that_is_a_file(
    root: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A `--backup-dir` naming a file exits 2 with the reason, and nothing changes."""
    paths = _ladder(root, "a.md", ["a\n", "a\nb\n"])
    not_a_folder = tmp_path / "some-file.txt"
    not_a_folder.write_text("x", encoding="utf-8")

    code = _run("clean", root, "--apply", "--yes", "--backup-dir", not_a_folder)

    out = "".join(capsys.readouterr().out.split())
    assert code == 2
    assert "Notcleaning:" in out
    assert "some-file.txt" in out
    assert all(p.exists() for p in paths)
    assert not_a_folder.read_text(encoding="utf-8") == "x"


def test_clean_refuses_a_backup_path_below_a_file_before_asking(
    root: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A `--backup-dir` below a file cannot become a folder: exit 2 before the question."""
    paths = _ladder(root, "a.md", ["a\n", "a\nb\n"])
    not_a_folder = tmp_path / "some-file.txt"
    not_a_folder.write_text("x", encoding="utf-8")
    backup = not_a_folder / "sub"
    questions = _record_confirmations(monkeypatch, answer=True)

    code = _run("clean", root, "--apply", "--backup-dir", backup)

    out = "".join(capsys.readouterr().out.split())
    assert code == 2
    assert questions == []
    assert "Notcleaning:" in out
    assert "".join(str(backup).split()) in out
    assert all(p.exists() for p in paths)
    assert not_a_folder.read_text(encoding="utf-8") == "x"


def test_clean_exits_2_when_the_backup_folder_cannot_be_used(
    root: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A file-system error while the run sets up its backup folder is a refusal, no traceback."""
    paths = _ladder(root, "a.md", ["a\n", "a\nb\n"])
    backup = tmp_path / "bk"
    backup.mkdir()
    real_check = cleanup.check_backup_dir

    def check_then_remove_the_folder(root: Path, backup_dir: Path) -> None:
        """Check for real, then let another program remove the empty folder.

        Args:
            root: The scanned folder.
            backup_dir: The backup folder.
        """
        real_check(root, backup_dir)
        backup_dir.rmdir()

    # Only `apply_cleanup` looks the check up in `cleanup`; the command's own check is untouched.
    monkeypatch.setattr(cleanup, "check_backup_dir", check_then_remove_the_folder)

    code = _run("clean", root, "--apply", "--yes", "--backup-dir", backup)

    out = "".join(capsys.readouterr().out.split())
    assert code == 2
    assert "Notcleaning:" in out
    assert "cannotbeused" in out
    assert all(p.exists() for p in paths)


@pytest.mark.parametrize("how", ["stand-in", pytest.param("permissions", marks=posix_permissions)])
def test_clean_exits_2_when_the_backup_folder_cannot_be_listed(
    root: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    how: str,
) -> None:
    """An empty backup folder that cannot be listed is refused before the question, exit 2.

    The stand-in makes `Path.iterdir` fail for the folder so that Windows runs the test too; the
    other case takes the permissions away for real.

    Args:
        root: Source that must remain unchanged.
        tmp_path: Parent of the backup.
        monkeypatch: Records prompts and injects a listing error for the portable case.
        capsys: Captures the refusal.
        how: Use the stand-in or change the folder's POSIX permissions.
    """
    paths = _ladder(root, "a.md", ["a\n", "a\nb\n"])
    backup = tmp_path / "bk"
    backup.mkdir()
    questions = _record_confirmations(monkeypatch, answer=True)
    if how == "permissions":
        backup.chmod(0)
    else:
        deny_path(monkeypatch, "iterdir", backup)
    try:
        code = _run("clean", root, "--apply", "--backup-dir", backup)
    finally:
        if how == "permissions":
            backup.chmod(stat.S_IRWXU)

    out = "".join(capsys.readouterr().out.split())
    assert code == 2
    assert questions == []
    assert "Notcleaning:" in out
    assert "cannotbechecked" in out
    assert "".join(str(backup).split()) in out
    assert all(p.exists() for p in paths)


@pytest.mark.parametrize("how", ["stand-in", pytest.param("permissions", marks=posix_permissions)])
def test_clean_exits_2_when_the_default_backup_folder_cannot_be_looked_at(
    root: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    how: str,
) -> None:
    """Without `--backup-dir`, an unsearchable `~/numbered-copies-backups` is refused, exit 2.

    The stand-in makes `Path.stat` fail below that folder; the other case takes its permissions
    away for real.

    Args:
        root: Source that must remain unchanged.
        tmp_path: Parent of the throwaway home folder.
        monkeypatch: Sets the home folder and tracks prompts.
        capsys: Captures the refusal.
        how: Use a failing stat call or real POSIX permissions.
    """
    paths = _ladder(root, "a.md", ["a\n", "a\nb\n"])
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))  # POSIX
    monkeypatch.setenv("USERPROFILE", str(home))  # Windows
    backups = home / "numbered-copies-backups"
    backups.mkdir(parents=True)
    questions = _record_confirmations(monkeypatch, answer=True)
    if how == "permissions":
        backups.chmod(0)
    else:
        deny_path(monkeypatch, "stat", backups, children=True)
    try:
        code = _run("clean", root, "--apply")
    finally:
        if how == "permissions":
            backups.chmod(stat.S_IRWXU)

    out = "".join(capsys.readouterr().out.split())
    assert code == 2
    assert questions == []
    assert "Notcleaning:" in out
    assert "cannotbechecked" in out
    assert all(p.exists() for p in paths)


@pytest.mark.parametrize("kind", ["inside", "not empty"])
def test_clean_refuses_a_bad_backup_folder_before_asking(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    """A backup folder inside the scanned folder, or with files in it, is refused unasked."""
    paths = _ladder(root, "a.md", ["a\n", "a\nb\n"])
    if kind == "inside":
        backup = root / "inside"
    else:
        backup = tmp_path / "old-backup"
        backup.mkdir()
        (backup / "old.txt").write_text("x", encoding="utf-8")
    questions = _record_confirmations(monkeypatch, answer=True)

    code = _run("clean", root, "--apply", "--backup-dir", backup)

    assert code == 2
    assert questions == []
    assert all(p.exists() for p in paths)
    assert sorted(p.name for p in root.iterdir()) == ["a (1).md", "a.md"]
    assert not (backup / "manifest.json").exists()


@pytest.mark.parametrize("kind", ["root", "empty", "missing"])
def test_clean_checks_the_backup_folder_identity_before_asking(
    root: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], kind: str
) -> None:
    """Only a genuinely separate folder can reach the confirmation prompt."""
    paths = _ladder(root, "a.md", ["a\n", "a\nb\n"])
    alternate, backup = capitalized_root_and_backup(root, kind)
    questions = _record_confirmations(monkeypatch, answer=False)

    code = _run("clean", root, "--apply", "--backup-dir", backup)

    if alternate.samefile(root):
        assert code == 2
        assert not questions
        assert "must lie outside" in " ".join(capsys.readouterr().out.split())
    else:
        assert code == 1
        assert len(questions) == 1
    assert all(path.exists() for path in paths)
    assert not (backup / "manifest.json").exists()
    if kind == "missing":
        assert not backup.exists()


@pytest.mark.parametrize("kind", ["missing", "empty"])
def test_clean_asks_and_cleans_with_a_usable_backup_folder(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    """A missing or empty backup folder outside the scanned folder gets the question."""
    _ladder(root, "a.md", ["a\n", "a\nb\n"])
    backup = tmp_path / "bk"
    if kind == "empty":
        backup.mkdir()
    questions = _record_confirmations(monkeypatch, answer=True)

    code = _run("clean", root, "--apply", "--backup-dir", backup)

    assert code == 0
    assert len(questions) == 1
    assert sorted(p.name for p in root.iterdir()) == ["a.md"]
    assert (backup / "manifest.json").is_file()


def test_clean_exits_2_when_another_run_takes_the_backup_folder_first(
    root: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A run that loses the race for the backup folder is refused with exit 2, changing nothing."""
    paths = _ladder(root, "a.md", ["a\n", "a\nb\n"])
    backup = tmp_path / "bk"
    real_check = cleanup.check_backup_dir

    def check_then_let_another_run_reserve(root: Path, backup_dir: Path) -> None:
        """Check for real, then reserve the folder as another run would.

        Args:
            root: The scanned folder.
            backup_dir: The backup folder.
        """
        real_check(root, backup_dir)
        backup_dir.mkdir()
        (backup_dir / "manifest.json").write_text("{}", encoding="utf-8")

    # Only `apply_cleanup` looks the check up in `cleanup`; the command's own check is untouched.
    monkeypatch.setattr(cleanup, "check_backup_dir", check_then_let_another_run_reserve)

    code = _run("clean", root, "--apply", "--yes", "--backup-dir", backup)

    out = "".join(capsys.readouterr().out.split())
    assert code == 2
    assert "inusebyanotherrun" in out
    assert all(p.exists() for p in paths)
    assert [p.name for p in backup.iterdir()] == ["manifest.json"]


@pytest.mark.parametrize("stage", ["claim", "plan", "edit", "interrupted save", "flush", "normal"])
def test_clean_rechecks_the_destination_when_publishing_the_manifest(
    root: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    stage: str,
) -> None:
    """Only replace the empty claim or the last manifest this run published.

    Args:
        root: Source with two clear groups.
        tmp_path: Parent of the backup and displaced manifest.
        monkeypatch: Changes the destination while the temporary file is being flushed.
        capsys: Captures recovery guidance.
        stage: Change the claim or plan during publication, interrupt the run before or
            during publication, or let both groups finish.
    """
    first = _ladder(root, "a.md", ["a\n", "a\nb\n"])
    second = _ladder(root, "b.md", ["b\n", "b\nc\n"])
    backup, saved = tmp_path / "bk", tmp_path / "saved"
    manifest = backup / "manifest.json"
    temporary = backup / "manifest.json.tmp"
    flush = os.fsync

    def occupy_during_flush(descriptor: int) -> None:
        """Change the destination after the selected temporary file reaches disk.

        Args:
            descriptor: The file to flush for real.

        Raises:
            KeyboardInterrupt: When interrupting publication itself.
        """
        flush(descriptor)
        if not temporary.exists() or not os.path.samestat(os.fstat(descriptor), temporary.stat()):
            return
        previous = manifest.stat()
        if stage != "claim" and previous.st_size == 0:
            return
        monkeypatch.setattr(os, "fsync", flush)
        if stage == "edit":
            saved.write_bytes(manifest.read_bytes())
            manifest.write_bytes(b"x" * previous.st_size)
            os.utime(manifest, ns=(previous.st_atime_ns, previous.st_mtime_ns))
        else:
            manifest.rename(saved)
            manifest.write_bytes(b"other writer")
        if stage == "flush":
            raise KeyboardInterrupt

    if stage != "normal":
        monkeypatch.setattr(os, "fsync", occupy_during_flush)
    if stage == "interrupted save":
        monkeypatch.setattr(
            cleanup, "rename_without_replacing", Mock(side_effect=KeyboardInterrupt)
        )

    code = _run("clean", root, "--apply", "--yes", "--backup-dir", backup)

    output = " ".join(capsys.readouterr().out.split())
    if stage == "normal":
        assert code == 0
        assert [p.read_bytes() for p in (first[0], second[0])] == [b"a\nb\n", b"b\nc\n"]
        assert [g["status"] for g in json.loads(manifest.read_bytes())["groups"]] == ["done"] * 2
        assert not temporary.exists()
        return
    assert code == {"claim": 2, "plan": 3, "edit": 3, "interrupted save": 130, "flush": 130}[stage]
    assert manifest.read_bytes() == (
        b"x" * saved.stat().st_size if stage == "edit" else b"other writer"
    )
    assert all(p.exists() for p in second)
    assert not (backup / "files" / second[0].name).exists()
    if stage == "claim":
        assert saved.read_bytes() == b""
        assert not (backup / "files").exists()
        assert all(p.exists() for p in first)
    else:
        assert json.loads(saved.read_bytes())["groups"] == []
        assert "unverified" in output
        assert "manifest.json holds" not in output
        assert "journal.jsonl lists" not in output
        assert first[1].exists() == (stage == "interrupted save")


@pytest.mark.parametrize(
    ("stage", "group_count", "exit_code"),
    [("initial", 0, 2), ("progress", 1, 3), ("final", 2, 3), ("interrupted", 1, 130)],
)
@pytest.mark.parametrize("change", ["grow", "truncate", "edit"])
def test_clean_rejects_changed_temporary_manifest_after_flush(
    root: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    stage: str,
    group_count: int,
    exit_code: int,
    change: str,
) -> None:
    """Keep the previous manifest and journal when the new bytes change in place.

    Args:
        root: Source for two clear groups.
        tmp_path: Parent of the backup folder.
        monkeypatch: Changes the temporary file after a real fsync.
        capsys: Captures the recovery instructions.
        stage: Which save to damage.
        group_count: Number of outcomes in that save.
        exit_code: Expected command result for this stage.
        change: Append, truncate or edit without changing the length.
    """
    first = _ladder(root, "a.md", ["a\n", "a\nb\n"])
    second = _ladder(root, "b.md", ["b\n", "b\nc\n"])
    live = {path: path.read_bytes() for path in first + second}
    backup = tmp_path / "bk"
    manifest = backup / "manifest.json"
    journal = backup / "journal.jsonl"
    temporary = backup / "manifest.json.tmp"
    previous: dict[Path, bytes] = {}
    flush = os.fsync

    def damage_after_flush(descriptor: int) -> None:
        """Change the selected version in place just after flushing it.

        Args:
            descriptor: The file to flush for real.
        """
        flush(descriptor)
        if not temporary.exists() or not os.path.samestat(os.fstat(descriptor), temporary.stat()):
            return
        data = temporary.read_bytes()
        if len(json.loads(data)["groups"]) != group_count:
            return
        previous[manifest] = manifest.read_bytes()
        if journal.exists():
            previous[journal] = journal.read_bytes()
        if change == "grow":
            temporary.write_bytes(data + b"extra")
        elif change == "truncate":
            temporary.write_bytes(data[:-1])
        else:
            temporary.write_bytes(data.replace(b"a.md", b"x.md", 1))

    monkeypatch.setattr(os, "fsync", damage_after_flush)
    if stage == "interrupted":
        monkeypatch.setattr(
            cleanup, "rename_without_replacing", Mock(side_effect=KeyboardInterrupt)
        )

    code = _run("clean", root, "--apply", "--yes", "--backup-dir", backup)

    output = " ".join(capsys.readouterr().out.split())
    assert code == exit_code
    assert manifest.read_bytes() == previous[manifest]
    if stage == "initial":
        assert previous[manifest] == b""
        assert not journal.exists()
        assert not (backup / "files").exists()
        assert {path: path.read_bytes() for path in root.iterdir()} == live
        return
    assert journal.read_bytes() == previous[journal]
    saved = json.loads(previous[manifest])
    assert [g["group"] for g in saved["groups"]] == (["a.md"] if stage == "final" else [])
    if stage != "final":
        assert all(path.read_bytes() == live[path] for path in second)
        assert not (backup / "files" / "b.md").exists()
    if stage == "interrupted":
        assert "could not be rewritten" in output
        assert "Verify this run's journal.jsonl" in output
    else:
        assert "earlier snapshot" in output
        assert "journal.jsonl lists" in output


@pytest.mark.parametrize(
    ("owner", "function", "broken", "named"),
    [
        (cleanup, "rename_without_replacing", "manifest.json.tmp", "manifest"),
        (cleanup, "_copy_backup", "journal.jsonl", "journal"),
    ],
    ids=["manifest after a move", "journal before a move"],
)
def test_clean_exits_3_when_its_records_cannot_be_written(
    root: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    owner: object,
    function: str,
    broken: str,
    named: str,
) -> None:
    """A manifest or journal write that fails ends the run with exit 3, naming the backup folder.

    The folder in the place of the file makes the write fail on every platform, and the run ends
    with a message instead of a traceback, which would reach `_run` as an exception.
    """
    _ladder(root, "a.md", ["a\n", "a\nb\n"])
    other = _ladder(root, "b.md", ["b\n", "b\nc\n"])
    backup = tmp_path / "bk"
    before_first_call(monkeypatch, owner, function, (backup / broken).mkdir)

    code = _run("clean", root, "--apply", "--yes", "--backup-dir", backup)

    out = "".join(capsys.readouterr().out.split())
    assert code == 3
    assert f"the{named}cannotbewritten" in out
    assert "".join(str(backup).split()) in out
    assert all(path.exists() for path in other)


@pytest.mark.parametrize(
    "manifest_broken", [False, True], ids=["manifest fine", "manifest broken"]
)
def test_clean_prints_what_an_interrupt_left_and_exits_130(
    root: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    *,
    manifest_broken: bool,
) -> None:
    """Ctrl+C after a move ends `clean` with exit 130, the backup folder, and the note.

    The command catches the interrupt itself, because cyclopts would turn it into a bare exit 130
    and the note about a manifest that could not be rewritten would never be seen.

    Args:
        root: Source where one move succeeds.
        tmp_path: Parent of the backup.
        monkeypatch: Interrupts the cleanup after a real move.
        capsys: Captures the diagnostic.
        manifest_broken: Also block the final manifest rewrite to exercise the attached note.
    """
    _ladder(root, "a.md", ["a\n", "a\nb\n"])
    backup = tmp_path / "bk"
    rename = cleanup.rename_without_replacing

    def move_then_interrupt(source: Path, target: Path) -> None:
        """Move for real, break the manifest if requested, and interrupt like Ctrl+C.

        Args:
            source: File to move.
            target: Its new name.

        Raises:
            KeyboardInterrupt: Always.
        """
        rename(source, target)
        if manifest_broken:
            (backup / "manifest.json.tmp").mkdir()
        raise KeyboardInterrupt

    monkeypatch.setattr(cleanup, "rename_without_replacing", move_then_interrupt)

    code = _run("clean", root, "--apply", "--yes", "--backup-dir", backup)

    out = "".join(capsys.readouterr().out.split())
    assert code == 130
    assert "Interrupted" in out
    assert "".join(str(backup).split()) in out
    assert ("manifest.json" + "couldnotberewritten" in out) is manifest_broken


def test_clean_refuses_red_exit_2(root: Path, tmp_path: Path) -> None:
    """A flagged group stops `clean --apply` before anything changes."""
    paths = _ladder(root, "a.md", ["longer text", "short"])

    assert _run("clean", root, "--apply", "--yes", "--backup-dir", tmp_path / "bk") == 2
    assert all(p.exists() for p in paths)


def test_clean_skip_flagged_cleans_the_rest(root: Path, tmp_path: Path) -> None:
    """`--skip-flagged` cleans the unflagged groups and leaves flagged ones alone."""
    bad = _ladder(root, "bad.md", ["longer text", "short"])
    _ladder(root, "good.md", ["a\n", "a\nb\n"])

    code = _run(
        "clean", root, "--apply", "--yes", "--skip-flagged", "--backup-dir", tmp_path / "bk"
    )

    assert code == 0
    assert all(p.exists() for p in bad)
    assert not (root / "good (1).md").exists()
    assert (root / "good.md").read_text(encoding="utf-8") == "a\nb\n"


def test_check_json_report_marks_a_copy_that_changed_during_the_check(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`--json` flags the copy, records no state for it, and shows rule 9 red."""
    paths = _ladder(root, "a.md", ["a\n", "a\nb\n"])
    _edit_after_scan(monkeypatch, paths[1], "a\nb\nc\n")
    report_path = tmp_path / "report.json"

    assert _run("check", root, "--json", report_path) == 2

    (group,) = json.loads(report_path.read_text(encoding="utf-8"))["groups"]
    plain, changed = group["copies"]
    assert [plain["changed_during_check"], changed["changed_during_check"]] == [False, True]
    assert (changed["sha256"], changed["kind"], changed["characters"]) == (None, None, None)
    assert {r["rule"]: r["status"] for r in group["results"]}[9] == "red"


def test_clean_refuses_a_group_that_changed_during_the_check(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A group whose copy changed between the scan and the read is flagged like any other."""
    paths = _ladder(root, "a.md", ["a\n", "a\nb\n"])
    _edit_after_scan(monkeypatch, paths[1], "a\nb\nc\n")

    assert _run("clean", root, "--apply", "--yes", "--backup-dir", tmp_path / "bk") == 2
    assert all(p.exists() for p in paths)


def test_clean_skip_flagged_leaves_a_group_that_changed_during_the_check(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With `--skip-flagged` the changed group is left alone and the run still succeeds."""
    paths = _ladder(root, "a.md", ["a\n", "a\nb\n"])
    _edit_after_scan(monkeypatch, paths[1], "a\nb\nc\n")

    code = _run(
        "clean", root, "--apply", "--yes", "--skip-flagged", "--backup-dir", tmp_path / "bk"
    )

    assert code == 0
    assert all(p.exists() for p in paths)


def test_check_help_explains_reasons_for_omitting_an_entry(
    capsys: pytest.CaptureFixture[str], wide_console: None
) -> None:
    """The rendered help explains why a flagged group may have no entry to uncomment."""
    app(["check", "--help"], result_action="return_value", exit_on_error=False)
    help_text = capsys.readouterr().out
    assert "rule 9" in help_text
    assert "line separator" in help_text
    assert "backslash" in help_text


@pytest.mark.parametrize("command", ["check", "clean"])
def test_review_help_shows_the_keep_all_syntax(
    command: str, capsys: pytest.CaptureFixture[str], wide_console: None
) -> None:
    """The help renderer must preserve both placeholders and the two-space separator."""
    app([command, "--help"], result_action="return_value", exit_on_error=False)
    assert "keep-all <fingerprint>  <relative path>" in capsys.readouterr().out


def test_clean_help_names_the_default_backup_folder(
    capsys: pytest.CaptureFixture[str], wide_console: None
) -> None:
    """The help renderer must preserve both placeholders in the default path."""
    app(["clean", "--help"], result_action="return_value", exit_on_error=False)
    help_text = capsys.readouterr().out
    assert "~/numbered-copies-backups/<folder name>-<YYYYmmdd-HHMMSS>" in help_text
    assert "same filesystem" in help_text
    assert "originals/" in help_text


@pytest.mark.parametrize(
    ("linked", "spaces"),
    [(False, ""), (False, " "), (True, "  "), (True, "\u00a0")],
    ids=["unwrapped", "space", "linked-adjacent-spaces", "linked-nbsp"],
)
def test_demo_commands_in_temporary_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, linked: bool, spaces: str
) -> None:
    """Preview and confirm only the clear group, hiding the real temporary paths.

    Args:
        tmp_path: Disposable parent of the demo workspace.
        monkeypatch: Overrides the temporary root and terminal width.
        linked: Reach the workspace through a folder link.
        spaces: Whitespace at the wrap boundary, or empty for an unwrapped path.
    """
    monkeypatch.setattr(demo, "COLUMNS", 80 if spaces else 400)
    # A full line of x's makes Rich drop the following spaces in both path reports.
    prefix = f"temp {'x' * demo.COLUMNS}{spaces}" if spaces else "temporary  "
    temporary = tmp_path / f"{prefix}demo-root"
    temporary.mkdir()
    if linked:
        make_folder_link(tmp_path / "link", temporary)
        temporary = tmp_path / "link"
    monkeypatch.setattr(tempfile, "tempdir", str(temporary))

    before, check, preview, clean, after = demo.run_demo()

    for output in (check, preview, clean):
        assert f"\x1b[1mFolder:\x1b[0m {demo.SHOWN_FOLDER}" in output.splitlines()
        assert "demo-root" not in output
    assert "thesis.tex" in check
    assert "budget.xlsx" in check
    assert "Dry run:" in preview
    assert "meeting-notes.md" in preview
    assert "Proceed?" not in preview
    assert f"Backup folder: {demo.SHOWN_BACKUPS}" in clean.splitlines()
    assert clean.index("Proceed?") < clean.index("1 group cleaned")
    assert f"Backups, originals and records: {demo.SHOWN_BACKUPS}" in clean.splitlines()
    original = {name: (size, modified) for name, size, modified in before}
    original["meeting-notes.md"] = original.pop("meeting-notes (3).md")
    del original["meeting-notes (1).md"], original["meeting-notes (2).md"]
    assert {name: (size, modified) for name, size, modified in after} == original
    assert not any(temporary.iterdir())


def test_demo_scene_changes_fade_the_whole_frame_including_the_loop() -> None:
    """Two solid views fade uniformly, without a moving boundary across the picture."""
    size = (demo.WIDTH * demo.SCALE, demo.HEIGHT * demo.SCALE)
    dark = demo.Shot(Image.new("RGB", size, "black"), demo.WHOLE_VIEW, 1500)
    light = demo.Shot(Image.new("RGB", size, "white"), demo.WHOLE_VIEW, 2000)
    frames = demo.render(iter([dark, light]))
    samples: list[tuple[int, int]] = []
    for frame, delay in frames:
        low, high = frame.getchannel("R").getextrema()
        assert isinstance(low, int)
        assert low == high
        samples.append((low, delay))
    assert [(value, delay) for value, delay in samples if delay > 17] == [(0, 1500), (255, 2000)]
    turn = samples.index((255, 2000))
    for motion in (samples[1:turn], samples[turn + 1 :]):
        assert all(delay in {16, 17} for _, delay in motion)
        assert any(0 < value < 255 for value, _ in motion)


def test_demo_closeup_magnifies_the_scene_and_returns_to_the_overview() -> None:
    """A centered shape grows continuously and shrinks again before the loop."""
    width, height = demo.WIDTH, demo.HEIGHT
    scene = Image.new("RGB", (width * demo.SCALE, height * demo.SCALE), "black")
    w, h = scene.size
    scene.paste("white", (3 * w // 8, 3 * h // 8, 5 * w // 8, 5 * h // 8))
    view = (width / 4, height / 4, 3 * width / 4, 3 * height / 4)
    close = demo.Shot(scene, view, 2500)
    widths = []
    for frame, delay in demo.render(iter([close])):
        # Ignore the soft edge from resampling. A fade or wipe between two
        # pre-rendered pictures would jump straight to the final width.
        box = frame.getchannel("R").point(lambda x: 255 if x >= 128 else 0).getbbox()
        assert box is not None
        widths.append(box[2] - box[0])
        if width // 4 < widths[-1] < width // 2:
            assert delay in {16, 17}
    assert widths[0] == widths[-1] == width // 4
    assert max(widths) == width // 2
    turn = widths.index(width // 2)
    assert len(set(widths[:turn])) >= 20
    assert len(set(widths[turn:])) >= 20
    assert all(a <= b for a, b in pairwise(widths[: turn + 1]))
    assert all(a >= b for a, b in pairwise(widths[turn:]))


def test_demo_rejects_a_different_unwrapped_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two spaces inside a line cannot be replaced with one."""
    monkeypatch.setattr(demo, "COLUMNS", 400)
    heading = f"\x1b[1mFolder:\x1b[0m {tmp_path / 'one space'}"
    result = subprocess.CompletedProcess(["check"], 2, heading.encode(), b"")
    monkeypatch.setattr(subprocess, "run", Mock(return_value=result))

    with pytest.raises(RuntimeError, match="does not name the folder") as stopped:
        demo.run_command(tmp_path / "one  space", "check")
    assert heading in str(stopped.value)


def test_demo_stops_on_unexpected_exit_codes_and_includes_stderr(tmp_path: Path) -> None:
    """An empty demo or a failed cleanup cannot produce a misleading animation."""
    with pytest.raises(RuntimeError, match="check exited 0, expected 2"):
        demo.run_command(tmp_path, "check")
    with pytest.raises(RuntimeError, match="clean exited") as stopped:
        demo.run_command(tmp_path, "clean", "--unknown")
    assert "--unknown" in str(stopped.value)
    with pytest.raises(RuntimeError, match="does not name the folder") as stopped:
        demo.run_command(tmp_path, "check", "--unknown")
    assert "--unknown" in str(stopped.value)


def test_folder_must_exist(tmp_path: Path) -> None:
    """A folder that does not exist is a usage error."""
    with pytest.raises(CycloptsError):
        _run("check", tmp_path / "missing")


def _streamed_drive(monkeypatch: pytest.MonkeyPatch) -> None:
    """Simulate the three volume properties observed on the Windows test mount."""
    mount = Mock(spec=Path)
    mount.stat.return_value.st_nlink = 0
    monkeypatch.setattr(cleanup, "_windows_volume", lambda _root: (mount, "Google Drive", "FAT32"))


def _record_confirmations(monkeypatch: pytest.MonkeyPatch, *, answer: bool) -> list[object]:
    """Replace the confirmation prompt with a stand-in that records its questions.

    Args:
        monkeypatch: Fixture that replaces `Confirm.ask` for the test.
        answer: What the stand-in answers every question.

    Returns:
        list[object]: Gets every question asked, in order.
    """
    questions: list[object] = []

    def ask(question: object, **options: object) -> bool:
        """Record the question and answer it.

        Args:
            question: The question shown to the user.
            **options: Prompt options such as the console.

        Returns:
            bool: The configured answer.
        """
        questions.append(question)
        return answer

    monkeypatch.setattr(Confirm, "ask", ask)
    return questions


def _set_mtime(path: Path, mtime_ns: int) -> None:
    """Give a file a modification time, skipping the test where the file system cannot hold it.

    A file system refuses such a time or, as ext4 and APFS do past their range, stores the
    nearest time it can.

    Args:
        path: The file.
        mtime_ns: Modification time in nanoseconds since 1970.
    """
    try:
        os.utime(path, ns=(mtime_ns, mtime_ns))
    except (OSError, OverflowError):
        pytest.skip(f"this file system cannot store the time {mtime_ns}")
    if path.stat().st_mtime_ns != mtime_ns:
        pytest.skip(f"this file system stores {path.stat().st_mtime_ns} for the time {mtime_ns}")


def _table_column(out: str, index: int) -> dict[str, str]:
    """Read one column of a table of three columns, keyed by the first column.

    Only the first line of a row has a first cell, so for a multi-line cell this reads its
    first line. The header row is read like the others, since a legacy Windows console draws
    it with the same bar.

    Args:
        out: What a command printed.
        index: Position of the column to read: 1 or 2.

    Returns:
        dict[str, str]: The cell text for each row's first-column text.
    """
    cells = {}
    for line in out.splitlines():
        parts = [part.strip() for part in line.strip("\u2502").split("\u2502")]
        if line.startswith("\u2502") and len(parts) == 3 and parts[0]:
            cells[parts[0]] = parts[index]
    return cells


def _make_unlistable(monkeypatch: pytest.MonkeyPatch, folder: Path) -> None:
    """Make `os.scandir` refuse to list `folder`, as for a folder without permission.

    Args:
        monkeypatch: Pytest's monkeypatch fixture.
        folder: The folder to hide.
    """
    real_scandir = os.scandir

    def fake_scandir(path: str) -> object:
        """Refuse to list `folder`, list everything else for real.

        Args:
            path: Folder `os.walk` wants to list.

        Returns:
            object: The real `os.scandir` iterator for other folders.

        Raises:
            PermissionError: For `folder`.
        """
        if Path(path) == folder:
            raise PermissionError(13, "Access is denied", path)
        return real_scandir(path)

    monkeypatch.setattr(os, "scandir", fake_scandir)


def _section(out: str, heading: str) -> list[str]:
    """Read the indented lines under a heading of a command's output.

    Args:
        out: What a command printed.
        heading: The start of the heading line, such as ``"Numbered folders (2)"``.

    Returns:
        list[str]: The lines after the heading that start with a space, without the indent.
    """
    lines = out.splitlines()
    (start,) = (i for i, line in enumerate(lines) if line.startswith(heading))
    section = []
    for line in lines[start + 1 :]:
        if not line.startswith(" "):
            break
        section.append(line.strip())
    return section


def _verdict(out: str) -> str:
    """Find the verdict line of a `check` or `clean` output.

    Args:
        out: What the command printed, on a console wide enough that no line wraps.

    Returns:
        str: The line that starts with ``Verdict:``.
    """
    (line,) = (line for line in out.splitlines() if line.startswith("Verdict:"))
    return line


def _edit_after_scan(monkeypatch: pytest.MonkeyPatch, path: Path, content: str) -> None:
    """Make the CLI's scan be followed by a rewrite of `path`, as if a sync client saved it.

    Args:
        monkeypatch: Pytest's monkeypatch fixture.
        path: The file to rewrite, with a new modification time, right after the scan.
        content: Its new text.
    """

    def scan_then_edit(root: Path, *, exclude_dirs: Sequence[str] = ()) -> ScanResult:
        """Scan like the real scan, then rewrite the file.

        Args:
            root: Folder to scan.
            exclude_dirs: Folder name patterns to skip.

        Returns:
            ScanResult: What the scan found before the rewrite.
        """
        result = scan_folder(root, exclude_dirs=exclude_dirs)
        path.write_text(content, encoding="utf-8", newline="")
        os.utime(path, ns=(T0 + 99 * 10**9, T0 + 99 * 10**9))
        return result

    monkeypatch.setattr("numbered_copies.cli.scan_folder", scan_then_edit)


def _keep_all(path: Path, name: str | None = None) -> None:
    """Replace the comment prefix on the requested review entries with 'keep-all '."""
    pattern = r"(?m)^# (?=[0-9a-f]{16}  " + (re.escape(name) + "$" if name else "") + ")"
    text = path.read_text(encoding="utf-8")
    path.write_text(re.sub(pattern, "keep-all ", text), encoding="utf-8")


def _uncomment_all(path: Path) -> None:
    """Accept every entry of a flagged file by removing the comment mark from entry lines.

    Args:
        path: The flagged file.
    """
    lines = path.read_text(encoding="utf-8").splitlines()
    entry = re.compile(r"^# [0-9a-f]{16}  ")
    path.write_text(
        "\n".join(line[2:] if entry.match(line) else line for line in lines), encoding="utf-8"
    )
