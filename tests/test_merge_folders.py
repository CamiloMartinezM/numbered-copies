"""Exercise a single explicit folder merge through the command line."""

import ctypes
import hashlib
import io
import json
import os
import stat
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

from numbered_copies import cleanup
from tests import manifests
from tests.helpers import before_first_call, deny_path, make_folder_link
from tests.helpers import run_cli as _run

_GROUP_CONFLICTS = [
    pytest.param(("a (1).tar.gz", "a.tar (1).gz"), id="duplicate"),
    pytest.param(("a.md", "a (1).md", "a (1) (1).md"), id="nested"),
]


@pytest.fixture
def trees(tmp_path: Path) -> tuple[Path, Path, Path]:
    """Make two siblings and leave the backup path unused."""
    source, destination = tmp_path / "D.v1 (1)", tmp_path / "D.v1"
    source.mkdir()
    destination.mkdir()
    (source / "notes.md").write_bytes(b"incoming")
    (destination / "notes.md").write_bytes(b"existing")
    return source, destination, tmp_path / "backup"


def test_preview_then_merge_and_check(
    trees: tuple[Path, Path, Path], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Reserve both ladders, keep identical bytes and expose collisions to ordinary check."""
    source, destination, backup = trees
    (source / "sub/empty/deeper").mkdir(parents=True)
    (destination / "sub").mkdir()
    (source / "sub/new").write_bytes(b"unique")
    (destination / "untouched").write_bytes(b"existing")
    for root in (source, destination):
        (root / "sub/.env").write_bytes(b"same")
        (root / "sub/data.tar.gz").write_bytes(b"archive")
    (source / "sub/data.tar (1).gz").write_bytes(b"one")
    (destination / "sub/data (2).tar.gz").write_bytes(b"two")
    (source / "notes (1).md").write_bytes(b"reserved")
    other = tmp_path / "D.v1 (2)"
    other.mkdir()
    before = _contents(tmp_path)

    assert _run("merge-folders", source, "--yes", "--backup-dir", backup) == 0
    out = capsys.readouterr().out
    for detail in (
        str(source),
        str(destination),
        str(destination / "notes (2).md"),
        "data (3).tar.gz",
        "deeper",
        "Dry run",
    ):
        assert detail in out
    assert _contents(tmp_path) == before

    assert _apply(source, backup) == 0
    assert not source.exists()
    assert other.is_dir()
    assert _contents(destination) == {
        "notes.md": b"existing",
        "notes (1).md": b"reserved",
        "notes (2).md": b"incoming",
        "untouched": b"existing",
        "sub": None,
        "sub/.env": b"same",
        "sub/.env (1)": b"same",
        "sub/data.tar.gz": b"archive",
        "sub/data.tar (1).gz": b"one",
        "sub/data (2).tar.gz": b"two",
        "sub/data (3).tar.gz": b"archive",
        "sub/empty": None,
        "sub/empty/deeper": None,
        "sub/new": b"unique",
    }
    manifest = json.loads((backup / "manifest.json").read_bytes())
    assert manifest["source"] == str(source)
    assert manifest["destination"] == str(destination)
    assert manifest["create"] == [
        str(destination / "sub/empty"),
        str(destination / "sub/empty/deeper"),
    ]
    assert manifest["remove"][-1] == str(source)
    assert str(source / "sub/empty/deeper") in manifest["remove"]
    assert {Path(f["path"]) for f in manifest["files"]} == {
        tmp_path / name for name, data in before.items() if data is not None
    }
    for record in manifest["files"]:
        original = Path(record["path"])
        snapshot = Path(record["backup"])
        assert snapshot.is_relative_to(backup)
        data = snapshot.read_bytes()
        assert data == before[original.relative_to(tmp_path).as_posix()]
        assert record["sha256"] == hashlib.sha256(data).hexdigest()
        assert Path(record["to"]).read_bytes() == data

    report = tmp_path / "check.json"
    # The incoming notes are shorter. A merge never overrides the ordinary rules.
    assert _run("check", destination, "--json", report) == 2
    groups = json.loads(report.read_bytes())["groups"]
    assert {g["group"]: g["kept"] for g in groups} == {
        "notes.md": 2,
        "sub/.env": 1,
        "sub/data.tar.gz": 3,
    }
    assert all(not c.get("collision") for g in groups for c in g["copies"])


def test_read_only_destination_keeps_its_bytes_and_mode(
    trees: tuple[Path, Path, Path],
) -> None:
    """Snapshot an untouched read-only file without changing it or truncating a final Ctrl+Z."""
    source, destination, backup = trees
    existing = destination / "notes.md"
    saved = backup / "files" / destination.name / existing.name
    existing.write_bytes(b"existing\x1a")
    existing.chmod(stat.S_IREAD)
    try:
        assert _apply(source, backup) == 0
        assert existing.read_bytes() == saved.read_bytes() == b"existing\x1a"
        assert not existing.stat().st_mode & stat.S_IWRITE
        assert not saved.stat().st_mode & stat.S_IWRITE
        assert (destination / "notes (1).md").read_bytes() == b"incoming"
    finally:
        existing.chmod(stat.S_IREAD | stat.S_IWRITE)
        if saved.exists():
            saved.chmod(stat.S_IREAD | stat.S_IWRITE)


@pytest.mark.parametrize(
    ("name", "sibling"),
    [
        ("Report (2).pdf", "Report.pdf"),
        ("archive (1).tar.gz", "archive.tar.gz"),
        ("1. Projects (8)", "1. Projects"),
    ],
)
def test_empty_source_uses_the_folder_parser(tmp_path: Path, name: str, sibling: str) -> None:
    """Even an empty numbered folder has a recoverable removal."""
    source = tmp_path / name
    plain = tmp_path / sibling
    source.mkdir()
    plain.mkdir()
    assert _apply(source, tmp_path / "backup") == 0
    assert plain.is_dir()
    assert not source.exists()


def test_requires_explicit_source_exact_sibling_and_confirmation(
    trees: tuple[Path, Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Invalid or cancelled selections leave both trees and the backup path alone."""
    source, destination, backup = trees
    assert _run("merge-folders", source, "--apply", "--yes") == 2
    monkeypatch.setattr(sys, "stdin", io.StringIO(""))
    assert _run("merge-folders", source, "--apply", "--backup-dir", backup) == 1
    assert _apply(destination, backup) == 2
    with monkeypatch.context() as patch:
        patch.chdir(source)
        assert _apply(Path(), backup) == 2
    for name in ("Gone (2)", "D.v1 (01)", ". (1)", ".. (1)", "D.v1 (1) (1)"):
        folder = source.with_name(name)
        folder.mkdir()
        assert _apply(folder, backup) == 2
        assert folder.exists()
    destination.rename(destination.with_name("d.V1"))
    assert _apply(source, backup) == 2
    assert (source / "notes.md").read_bytes() == b"incoming"
    assert not backup.exists()


def test_refuse_unsafe_backup_paths(trees: tuple[Path, Path, Path]) -> None:
    """No backup may overlap, share a nonempty folder or pass through a junction."""
    source, destination, backup = trees
    backup.mkdir()
    (backup / "keep").touch()
    for path in (source / "save", destination / "save", source.parent, backup):
        assert _apply(source, path) == 2
    link = source.parent / "link"
    make_folder_link(link, destination)
    assert _apply(source, link / "save") == 2
    assert _apply(source, link / ".." / "new") == 2
    assert _apply(link / ".." / source.name, source.parent / "new") == 2
    assert not (source.parent / "new").exists()
    assert not (destination / "save").exists()
    assert not (source / "save").exists()


def test_refuse_backup_on_another_device(
    trees: tuple[Path, Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A missing recovery folder inherits its nearest existing ancestor's device."""
    source, _, backup = trees
    backup.mkdir()
    real_stat = Path.stat

    def stat(path: Path, *, follow_symlinks: bool = True) -> os.stat_result:
        """Report a separate filesystem for the backup parent."""
        info = real_stat(path, follow_symlinks=follow_symlinks)
        if path == backup:
            return os.stat_result((*info[:2], info.st_dev + 1, *info[3:]))
        return info

    monkeypatch.setattr(Path, "stat", stat)
    assert _apply(source, backup / "recovery") == 2
    assert not list(backup.iterdir())
    assert (source / "notes.md").exists()


@pytest.mark.parametrize(
    ("incoming", "existing"),
    [
        ("FILE", "file"),
        ("café", "cafe\u0301"),
        ("File (2).md", "file.md"),
        ("notes (1).md", "notes (1).md"),
        ("data (1).tar.gz", "data.tar (1).gz"),
        ("notes (2) (1).md", "notes (2) (2).md"),
        ("Notes (2) (1).md", "Notes (2) (2).md"),
        ("dir/", "dir"),
        ("dir", "dir/"),
        ("dir/", "DIR/"),
    ],
)
def test_refuse_ambiguous_names_before_any_change(
    trees: tuple[Path, Path, Path], incoming: str, existing: str
) -> None:
    """Ambiguous combined names block the entire merge."""
    source, destination, backup = trees
    for root, name in ((source, incoming), (destination, existing)):
        if name.endswith("/"):
            (root / name).mkdir()
        else:
            (root / name).write_bytes(b"data")
    before = _contents(source.parent)
    assert _apply(source, backup) == 2
    assert _contents(source.parent) == before


@pytest.mark.parametrize("names", _GROUP_CONFLICTS)
@pytest.mark.parametrize("match", ["absent", "empty", "deeper"])
def test_merge_leaves_existing_groups_in_unchanged_listings(
    trees: tuple[Path, Path, Path],
    names: tuple[str, ...],
    match: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Allow existing conflicts when the immediate names in `Archive` stay the same.

    Preview must warn without changing either tree. Applying the merge must
    back up both trees, remove the source and leave the conflicting files in place.

    Args:
        trees: Numbered source folder, plain sibling and proposed backup folder.
        names: Destination files that create duplicate copy numbers or nested groups.
        match: The source has no `Archive`, an empty one or a file under an
            existing child of the destination's `Archive`.
        capsys: Capture the preview warning about remaining conflicts.
    """
    source, destination, backup = trees
    archive = destination / "Archive"
    (archive / "child").mkdir(parents=True)
    for name in names:
        (archive / name).write_bytes(name.encode())
    if match == "empty":
        (source / "Archive").mkdir()
    if match == "deeper":
        (source / "Archive/child").mkdir(parents=True)
        (source / "Archive/child/new").write_bytes(b"new")
    before = _contents(source.parent)
    expected = _contents(destination)
    expected["notes (1).md"] = b"incoming"
    if match == "deeper":
        expected["Archive/child/new"] = b"new"

    assert _run("merge-folders", source) == 0
    preview = " ".join(capsys.readouterr().out.split())
    assert "duplicate copy numbers and nested groups can remain" in preview
    assert _contents(source.parent) == before
    assert _apply(source, backup) == 0
    assert not source.exists()
    assert _contents(destination) == expected
    assert _contents(backup / "files") == before


@pytest.mark.parametrize("names", _GROUP_CONFLICTS)
@pytest.mark.parametrize("arrival", ["file", "folder", "new tree"])
def test_refuse_group_conflicts_in_new_or_changed_listings(
    trees: tuple[Path, Path, Path], names: tuple[str, ...], arrival: str
) -> None:
    """Refuse conflicts anywhere in a new or changed `Archive` listing.

    Preview and apply must both refuse the merge, leaving both siblings intact
    and the backup folder absent.

    Args:
        trees: Numbered source folder, plain sibling and proposed backup folder.
        names: Files that create duplicate copy numbers or nested groups.
        arrival: Add an unrelated file or empty folder beside the conflicting
            files, or bring in the entire conflicting `Archive` as a new tree.
    """
    source, destination, backup = trees
    incoming = source / "Archive"
    incoming.mkdir()
    archive = (source if arrival == "new tree" else destination) / "Archive"
    archive.mkdir(exist_ok=True)
    for name in names:
        (archive / name).write_bytes(name.encode())
    if arrival == "file":
        (incoming / "unrelated").touch()
    if arrival == "folder":
        (incoming / "empty").mkdir()
    before = _contents(source.parent)

    assert _run("merge-folders", source) == 2
    assert _apply(source, backup) == 2
    assert _contents(source.parent) == before


def test_empty_match_still_checks_ambiguous_spellings(trees: tuple[Path, Path, Path]) -> None:
    """Keep checking the spelling of a copy's plain name even without incoming files."""
    source, destination, backup = trees
    (source / "Archive").mkdir()
    (destination / "Archive").mkdir()
    (destination / "Archive/file.md").touch()
    (destination / "Archive/File (1).md").touch()
    assert _apply(source, backup) == 2
    assert not backup.exists()


def test_unlisted_alias_of_a_target_is_occupied(
    trees: tuple[Path, Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Simulate a short name that works on lookup but is absent from the listing."""
    source, destination, backup = trees
    (source / "LONGNA~1.TXT").touch()
    long_name = destination / "long name.txt"
    long_name.write_bytes(b"untouched")
    lstat = Path.lstat

    def lookup(path: Path) -> os.stat_result:
        """Resolve only the simulated alias."""
        return lstat(long_name if path == destination / "LONGNA~1.TXT" else path)

    monkeypatch.setattr(Path, "lstat", lookup)
    assert _apply(source, backup) == 2
    assert long_name.read_bytes() == b"untouched"
    assert not backup.exists()


def test_merge_preserves_unicode_spelling_when_numbering_a_copy(
    trees: tuple[Path, Path, Path],
) -> None:
    """An unaccented name stays separate from a collision with a decomposed accent."""
    source, destination, backup = trees
    (source / "Cafe\u0301.MD").write_bytes(b"incoming")
    (destination / "Cafe\u0301.MD").write_bytes(b"existing")
    (destination / "Cafe (1).MD").write_bytes(b"unrelated")

    assert _apply(source, backup) == 0
    merged = _contents(destination)
    assert merged["Cafe\u0301 (1).MD"] == b"incoming"
    assert merged["Cafe\u0301.MD"] == b"existing"
    assert merged["Cafe (1).MD"] == b"unrelated"


@pytest.mark.parametrize("kind", ["file", "folder", "unrelated"])
def test_generated_copy_preserves_planned_names(
    trees: tuple[Path, Path, Path], capsys: pytest.CaptureFixture[str], kind: str
) -> None:
    """Keep a literal file or folder name even when NTFS would give it to the copy."""
    source, destination, backup = trees
    plain, copy = "ABCDEF long name.md", "ABCDEF long name (1).md"
    (source / "notes.md").rename(source / plain)
    (destination / "notes.md").rename(destination / plain)
    name = "OTHER~2.MD" if kind == "unrelated" else _short_name(source.parent, plain, copy)
    if kind == "folder":
        (source / name).mkdir()
        (source / name / "child").write_bytes(b"child")
        action = f"Create folder: {destination / name}"
    else:
        (source / name).write_bytes(b"separate")
        action = f"Move: {source / name} -> {destination / name}"
    incoming, existing = _contents(source), _contents(destination)
    folder_id = destination.stat().st_ino
    plain_id = (destination / plain).stat().st_ino

    assert _run("merge-folders", source, "--backup-dir", backup) == 0
    preview = capsys.readouterr().out
    move = f"Move: {source / plain} -> {destination / copy}"
    assert preview.index(action) < preview.index(move)
    assert _contents(source) == incoming
    assert _contents(destination) == existing
    assert not backup.exists()

    assert _apply(source, backup) == 0
    applied = capsys.readouterr().out
    assert applied.startswith(preview.partition("Dry run.")[0])
    assert not source.exists()
    assert destination.stat().st_ino == folder_id
    assert (destination / plain).stat().st_ino == plain_id
    assert _contents(destination) == {**incoming, **existing, copy: incoming[plain]}
    assert _contents(backup / "files" / source.name) == incoming
    assert _contents(backup / "files" / destination.name) == existing


def test_new_short_name_after_move_stops_with_recovery(
    trees: tuple[Path, Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    """An unchanged long name can acquire a different alias in its new folder."""
    source, destination, backup = trees
    existing, incoming = "ABCDEF different name.md", "ABCDEF long name.md"
    name = _short_name(source.parent, existing, incoming)
    (destination / "notes.md").rename(destination / existing)
    (source / "notes.md").rename(source / incoming)
    (source / name).write_bytes(b"separate")
    before = _contents(source), _contents(destination)

    assert _run("merge-folders", source) == 0
    assert _apply(source, backup) == 3
    out = capsys.readouterr().out.partition("Stopped:")[2]
    for detail in (str(destination / name), "short name", "Keep sync paused", "manifest.json"):
        assert detail in out
    assert _contents(source) == {name: b"separate"}
    assert _contents(destination) == {existing: b"existing", incoming: b"incoming"}
    assert (destination / name).samefile(destination / incoming)
    assert _contents(backup / "files" / source.name) == before[0]
    assert _contents(backup / "files" / destination.name) == before[1]


@pytest.mark.parametrize("side", [0, 1])
def test_incomplete_listing_or_link_on_either_side_blocks_apply(
    trees: tuple[Path, Path, Path], side: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Even destination-only subtrees must be safe and readable."""
    source, _, backup = trees
    hidden = trees[side] / "sub"
    hidden.mkdir()
    with monkeypatch.context() as patch:
        deny_path(patch, "iterdir", hidden)
        assert _apply(source, backup) == 2
    (hidden / "alias").hardlink_to(source / "notes.md")
    assert _apply(source, backup) == 2
    (hidden / "alias").unlink()
    make_folder_link(hidden / "link", source)
    assert _apply(source, backup) == 2
    assert not backup.exists()


def test_special_files_are_never_opened(trees: tuple[Path, Path, Path]) -> None:
    """A FIFO cannot provide a regular-file snapshot."""
    if sys.platform == "win32":
        pytest.skip("POSIX special files")
    source, destination, backup = trees
    os.mkfifo(destination / "pipe")
    assert _apply(source, backup) == 2
    assert not backup.exists()


@pytest.mark.parametrize(
    "change", ["source", "destination", "added", "snapshot", "manifest", "empty folder"]
)
def test_recheck_everything_after_snapshots(
    trees: tuple[Path, Path, Path], monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    """A late change while saving either tree blocks even the first mkdir."""
    source, destination, backup = trees
    (source / "new").mkdir()
    real_copy = cleanup.copy_verified

    def edit_after_copy(path: Path, saved: Path, sha256: str | None) -> bool:
        """Change a live entry or recovery record after copying.

        Args:
            path: File in one of the original trees.
            saved: Snapshot of the file.
            sha256: Expected digest.

        Returns:
            bool: The result of the original verification.
        """
        ok = real_copy(path, saved, sha256)
        if path.parent != destination:
            return ok
        if change == "empty folder":
            (backup / "files" / source.name / "new").rmdir()
        else:
            changed = {
                "source": source / "extra",
                "destination": path,
                "added": destination / "notes (1).md",
                "snapshot": saved,
                "manifest": backup / "manifest.json",
            }[change]
            changed.write_bytes(b"changed")
        return ok

    monkeypatch.setattr(cleanup, "copy_verified", edit_after_copy)
    assert _apply(source, backup) == 3
    assert (source / "notes.md").read_bytes() == b"incoming"
    assert not (destination / "new").exists()


def test_late_edit_in_unchanged_listing_stops_before_moves(
    trees: tuple[Path, Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A tolerated duplicate slot still participates in the full comparison after backup."""
    source, destination, backup = trees
    (source / "Archive").mkdir()
    (destination / "Archive").mkdir()
    untouched = destination / "Archive/a (1).tar.gz"
    untouched.write_bytes(b"first")
    (destination / "Archive/a.tar (1).gz").write_bytes(b"second")
    before = _contents(source.parent)
    real_copy = cleanup.copy_verified

    def edit_after_copy(path: Path, saved: Path, sha256: str | None) -> bool:
        """Edit the live file only after its original bytes have been saved."""
        ok = real_copy(path, saved, sha256)
        if path == untouched:
            path.write_bytes(b"later")
        return ok

    monkeypatch.setattr(cleanup, "copy_verified", edit_after_copy)
    assert _apply(source, backup) == 3
    assert _contents(backup / "files") == before
    assert untouched.read_bytes() == b"later"
    assert (source / "notes.md").read_bytes() == b"incoming"
    assert not (destination / "notes (1).md").exists()


def test_manifest_precedes_snapshots_of_both_trees(
    trees: tuple[Path, Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Record the incoming file before the existing one, then snapshot in that order."""
    source, destination, backup = trees
    events = manifests.observe_writes(monkeypatch, backup)
    incoming = source / "notes.md"
    existing = destination / "notes.md"
    records = [
        {
            "path": str(path),
            "to": str(target),
            "backup": str(backup / "files" / path.parent.name / path.name),
            "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        }
        for path, target in [(incoming, destination / "notes (1).md"), (existing, existing)]
    ]
    expected = {
        "source": str(source),
        "destination": str(destination),
        "create": [],
        "files": records,
        "remove": [str(source)],
    }
    assert _apply(source, backup) == 0
    contents = (backup / "manifest.json").read_bytes()
    assert json.loads(contents.decode("utf-8")) == expected
    assert events == [contents, backup, *(Path(record["backup"]) for record in records)]


@pytest.mark.parametrize("failure", manifests.FAILURES)
def test_manifest_failure_leaves_both_trees_in_place(
    trees: tuple[Path, Path, Path], monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    """An incomplete recovery record cannot authorize the first live change."""
    source, _, backup = trees
    manifests.check_failure(trees, monkeypatch, failure, lambda: _apply(source, backup))


def test_arrival_during_folder_removal_survives(
    trees: tuple[Path, Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Even after the final empty listing, rmdir must leave an arrival intact."""
    source, destination, backup = trees
    late = source / "late"
    before_first_call(monkeypatch, Path, "rmdir", lambda: late.write_bytes(b"keep"))
    assert _apply(source, backup) == 3
    assert late.read_bytes() == b"keep"
    assert (destination / "notes (1).md").read_bytes() == b"incoming"


def test_recreated_source_during_final_check_stops_merge(
    trees: tuple[Path, Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A writer can recreate the numbered folder while destination files are verified."""
    source, destination, backup = trees
    iterdir = Path.iterdir

    def list_with_arrival(path: Path) -> Iterator[Path]:
        """Simulate a writer arriving after removal, during the final listing."""
        if path == destination and not source.exists():
            source.mkdir()
            (source / "late.md").write_bytes(b"new")
        return iterdir(path)

    monkeypatch.setattr(Path, "iterdir", list_with_arrival)
    assert _apply(source, backup) == 3
    assert (source / "late.md").read_bytes() == b"new"
    assert (destination / "notes (1).md").read_bytes() == b"incoming"
    assert (backup / "files" / source.name / "notes.md").read_bytes() == b"incoming"


def test_late_arrival_is_never_replaced(
    trees: tuple[Path, Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The real exclusive move refuses a target occupied at the last instant."""
    source, destination, backup = trees
    target = destination / "notes (1).md"
    before_first_call(
        monkeypatch, cleanup, "rename_without_replacing", lambda: target.write_bytes(b"arrival")
    )
    assert _apply(source, backup) == 3
    assert target.read_bytes() == b"arrival"
    assert (source / "notes.md").read_bytes() == b"incoming"


@pytest.mark.parametrize(
    "event", ["interrupt", "reappeared", "target edited", "plain edited", "new file"]
)
def test_stop_after_move_without_rollback_or_recursive_deletion(
    trees: tuple[Path, Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    event: str,
) -> None:
    """A partial merge leaves both snapshots and a plan that locates the moved file."""
    source, destination, backup = trees
    (source / "second").write_bytes(b"later")
    (destination / "second").write_bytes(b"untouched")
    rename = cleanup.rename_without_replacing

    def move_then_stop(old: Path, new: Path) -> None:
        """Check recovery before the first move and inject an interruption or edit.

        Args:
            old: Original source file.
            new: Planned destination.

        Raises:
            KeyboardInterrupt: When simulating Ctrl+C.
        """
        records = json.loads((backup / "manifest.json").read_bytes())["files"]
        assert {Path(f["backup"]).read_bytes() for f in records} == {
            b"incoming",
            b"existing",
            b"later",
            b"untouched",
        }
        assert any(f["path"] == str(old) and f["to"] == str(new) for f in records)
        rename(old, new)
        if event == "interrupt":
            raise KeyboardInterrupt
        path = {
            "reappeared": old,
            "target edited": new,
            "plain edited": destination / old.name,
            "new file": source / "late",
        }[event]
        path.write_bytes(b"edit")

    monkeypatch.setattr(cleanup, "rename_without_replacing", move_then_stop)
    assert _apply(source, backup) == (130 if event == "interrupt" else 3)
    out = capsys.readouterr().out
    assert "manifest.json" in out
    assert "sync paused" in out
    assert (source / "second").read_bytes() == b"later"
    assert (destination / "second").read_bytes() == b"untouched"
    assert (destination / "notes (1).md").exists()
    assert (destination / "notes.md").read_bytes() == (
        b"edit" if event == "plain edited" else b"existing"
    )


def _short_name(tmp_path: Path, existing: str, incoming: str) -> str:
    """Read the real NTFS alias in a separate disposable folder.

    Args:
        tmp_path: Parent of the test trees.
        existing: File to create first, as in the destination.
        incoming: File whose short name another entry needs.

    Returns:
        The short name assigned to the second file, skipping if unavailable.
    """
    if sys.platform != "win32":
        pytest.skip("Windows short names")
    probe = tmp_path / "probe"
    probe.mkdir()
    (probe / existing).touch()
    target = probe / incoming
    target.touch()
    buffer = ctypes.create_unicode_buffer(32768)
    length = ctypes.windll.kernel32.GetShortPathNameW(str(target), buffer, len(buffer))
    assert 0 < length < len(buffer)
    name = Path(buffer.value).name
    if name == incoming:
        pytest.skip("No NTFS short name on this volume")
    assert (probe / name).samefile(target)
    return name


def _contents(root: Path) -> dict[str, bytes | None]:
    """Capture files and empty folders in an ordinary disposable tree."""
    return {
        p.relative_to(root).as_posix(): p.read_bytes() if p.is_file() else None
        for p in root.rglob("*")
    }


def _apply(source: Path, backup: Path) -> int:
    """Confirm a merge with a specific backup path."""
    return _run("merge-folders", source, "--apply", "--backup-dir", backup, "--yes")
