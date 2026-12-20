"""Exercise comparison and recovery through the public command on disposable trees."""

import ctypes
import hashlib
import io
import json
import os
import sys
from pathlib import Path
from typing import BinaryIO

import pytest
from rich.console import Console

from numbered_copies import cleanup, cli, compare, fileops
from tests import manifests
from tests.helpers import before_first_call, deny_path, make_folder_link, make_hard_link, run_cli

_T0 = 1_700_000_000


@pytest.fixture
def trees(tmp_path: Path) -> tuple[Path, Path, Path]:
    """Two separate trees with one possible revert and a proposed backup path."""
    vault, mirror = tmp_path / "vault", tmp_path / "mirror"
    _write(vault / "Note.md", b"old", 3)
    _group(mirror, "note.md")
    return vault, mirror, tmp_path / "recovery"


def test_read_only_comparison_prioritizes_hashes_then_strict_time(
    trees: tuple[Path, Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    """Compare by folded relative path and expose the limits of each kind of evidence."""
    vault, mirror, backup = trees
    _group(mirror, "same.md", kept=b"old")
    _write(vault / "same.md", b"old", 5)
    _group(mirror, "sub/note.md")
    _write(vault / "SUB/note.md", b"edit", 2)
    _group(mirror, "tie.md")
    _write(vault / "tie.md", b"edit", 1)
    _group(mirror, "other.md")
    _write(mirror / "other.md", b"old", 4)
    _write(vault / "other.md", b"edit", 3)
    _group(mirror, "missing.md")
    _write(vault / "ungrouped.md", b"a", 1)
    _write(mirror / "ungrouped.md", b"a", 1)
    _group(mirror, ".trash/lost.md")
    _write(vault / ".Trash/lost.md", b"old", 1)
    _write(vault / "attachment.bin", b"data", 0)
    before = _contents(vault), _contents(mirror)

    assert _compare(vault, mirror) == 0
    out = capsys.readouterr().out
    assert "in sync  same.md" in out
    assert "possible revert  Note.md" in out
    assert "newer in vault  SUB/note.md (mtime only)" in out
    assert "diverged  tie.md" in out
    assert "diverged  other.md" in out
    assert "mirror only  missing.md" in out
    assert "no mirror group  ungrouped.md" in out
    assert "lost.md" not in out
    assert "attachment.bin" not in out
    assert _compare(vault, mirror, "--restore", "Note.md", "--backup-dir", backup) == 0
    assert "Dry run" in capsys.readouterr().out
    assert before == (_contents(vault), _contents(mirror))
    assert not backup.exists()


def test_long_compare_path_can_be_copied_into_restore(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Keep the exact vault spelling and both preview paths intact at 80 columns."""
    monkeypatch.setattr(cli, "_console", Console(width=80, highlight=False))
    vault, mirror = tmp_path / "vault", tmp_path / "mirror"
    title = "[red] Travel  Plans for the Summer Conference and Research Workshop"
    name = f"Ideas (1)/2026/{title}.md"
    _write(vault / name, b"old", 0)
    _group(mirror, f"ideas (1)/2026/{title}.md", kept=b"old\nnew")
    before = _contents(vault), _contents(mirror)

    assert _compare(vault, mirror) == 0
    finding = capsys.readouterr().out.splitlines()[0]
    selection = finding.removeprefix("possible revert  ").partition(" (matches ")[0]
    assert selection == name
    assert finding.endswith(f"kept {title} (1).md)")
    assert _compare(vault, mirror, "--restore", selection) == 0
    lines = capsys.readouterr().out.splitlines()
    assert f"Restore {name} from ideas (1)/2026/{title} (1).md" in lines
    assert f"  Warning for {name} (rule 10): inside the numbered folder ideas (1)" in lines
    assert before == (_contents(vault), _contents(mirror))


def test_compare_escapes_nonprinting_names(
    trees: tuple[Path, Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    """Make an invisible character visible in both the finding and the restore preview."""
    vault, mirror, _ = trees
    name = "Draft\u200b.md"
    _write(vault / name, b"old", 0)
    _group(mirror, name)
    assert _compare(vault, mirror, "--restore", name) == 0
    out = capsys.readouterr().out
    assert "\u200b" not in out
    assert r"possible revert  Draft\u200b.md" in out
    assert r"Restore Draft\u200b.md from Draft\u200b (1).md" in out


@pytest.mark.parametrize("apply", [False, True])
def test_restore_shows_warnings_only_for_selected_notes(
    trees: tuple[Path, Path, Path],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    *,
    apply: bool,
) -> None:
    """Distinguish line loss from an added line inside nested numbered folders."""
    vault, mirror, backup = trees
    mirror = mirror.rename(mirror.with_name("mirror (1)"))
    nested = "Work/Ideas (2)/Drafts (3)/a.md"
    _write(vault / nested, b"old", 0)
    _group(mirror, "work/ideas (2)/Drafts (3)/a.md", kept=b"old\nnew")
    _write(vault / "Ideas/Edit.md", b"old", 0)
    _group(mirror, "ideas/edit.md", kept=b"replacement")
    _write(vault / "clear.md", b"old", 0)
    _group(mirror, "clear.md", kept=b"old\nnew")
    _write(vault / "short.md", b"old", 0)
    _group(mirror, "short.md", kept=b"x")
    before = _contents(vault), _contents(mirror)
    selection = ("--restore", nested, "--restore", "Ideas/Edit.md", "--restore", "clear.md")

    if apply:
        monkeypatch.setattr(sys, "stdin", io.StringIO("n\n"))
        assert _compare(vault, mirror, *selection, "--apply", "--backup-dir", backup) == 1
    else:
        assert _compare(vault, mirror, *selection) == 0

    out = capsys.readouterr().out
    plan, end, _ = out.partition("Proceed?" if apply else "Dry run")
    assert end
    assert "restore blocked by rule 3" in " ".join(plan.split())
    assert "Restore clear.md from" in plan
    assert f"Warning for {nested} (rule 10): inside the numbered folder work/ideas (2)\n" in plan
    warning = "Warning for Ideas/Edit.md (rule 8)"
    assert f"{warning}: 1 line of other copies not in (1) (plain: 1)" in plan
    assert out.count("Warning") == 2  # Neither clear.md nor the unselected Note.md.
    assert before == (_contents(vault), _contents(mirror))
    assert not backup.exists()


def test_restore_shows_all_warnings_for_a_tied_copy(
    trees: tuple[Path, Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    """An eligible note can have both time and content warnings."""
    vault, mirror, _ = trees
    _write(mirror / "note.md", b"old", 1)
    assert _compare(vault, mirror, "--restore", "Note.md") == 0
    out = capsys.readouterr().out
    assert "rule 6" in out
    assert "shares its time with plain" in out
    assert "rule 7" in out
    assert "share the newest time with different content" in out
    assert "rule 8" in out


def test_restore_only_reviewed_notes_and_recover_originals(
    trees: tuple[Path, Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The recovery record locates both old versions, the source and the destination."""
    vault, mirror, backup = trees
    for name in ("notes/second.md", "leave.md"):
        _group(mirror, name)
        _write(vault / name, b"old", 0)
    events = manifests.observe_writes(monkeypatch, backup)
    sources = _contents(mirror)
    assert _apply(vault, mirror, backup, "--restore", "notes/second.md") == 0
    assert _contents(vault) == {
        "Note.md": b"old and new",
        "notes/second.md": b"old and new",
        "leave.md": b"old",
    }
    assert _contents(mirror) == sources
    records = [
        {
            "path": str(vault / name),
            "sha256": hashlib.sha256(b"old").hexdigest(),
            "source": str(mirror / source),
            "source_sha256": hashlib.sha256(b"old and new").hexdigest(),
            "backup": str(backup / "files" / name),
            "original": str(backup / "originals" / name),
            "staged": str(backup / "staged" / name),
        }
        for name, source in [
            ("Note.md", "note (1).md"),
            ("notes/second.md", "notes/second (1).md"),
        ]
    ]
    expected = {"vault": str(vault), "mirror": str(mirror), "plan": records}
    contents = (backup / "manifest.json").read_bytes()
    assert json.loads(contents.decode("utf-8")) == expected
    snapshots = [Path(record[key]) for record in records for key in ("backup", "staged")]
    assert events == [contents, backup, *snapshots]
    for record in records:
        note = Path(record["path"])
        assert Path(record["source"]).read_bytes() == note.read_bytes()
        assert not Path(record["staged"]).exists()
        original = Path(record["original"])
        assert original.read_bytes() == b"old"
        original.write_bytes(b"late save")
        assert Path(record["backup"]).read_bytes() == b"old"
        assert note.read_bytes() == b"old and new"


def test_linked_vault_note_can_be_reviewed_but_blocks_the_whole_restore(
    trees: tuple[Path, Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    """A later vault note sharing an older mirror file must prevent even the first move."""
    vault, mirror, backup = trees
    _group(mirror, "next.md")
    older = mirror / "next.md"
    note = vault / "next.md"
    make_hard_link(note, older)
    before = _contents(vault), _contents(mirror)
    assert _compare(vault, mirror) == 0
    assert "possible revert  next.md" in capsys.readouterr().out
    assert _compare(vault, mirror, "--restore", "next.md") == 0
    assert not backup.exists()

    assert _apply(vault, mirror, backup, "--restore", "next.md") == 3

    assert "hard link" in capsys.readouterr().out
    assert note.samefile(older)
    assert (_contents(vault), _contents(mirror)) == before
    assert not _contents(backup / "originals")


def test_restore_copies_from_a_linked_mirror_without_sharing_edits(
    trees: tuple[Path, Path, Path], tmp_path: Path
) -> None:
    """Only the selected vault original and the staged file are moved."""
    vault, mirror, backup = trees
    kept = mirror / "note (1).md"
    alias = tmp_path / "outside"
    make_hard_link(alias, kept)
    make_hard_link(vault / "unselected.md", mirror / "note.md")

    assert _apply(vault, mirror, backup) == 0

    live = vault / "Note.md"
    original = backup / "originals/Note.md"
    assert live.read_bytes() == kept.read_bytes() == b"old and new"
    assert not live.samefile(kept)
    assert not original.samefile(mirror / "note.md")
    live.write_bytes(b"edit")
    original.write_bytes(b"late save")
    assert alias.samefile(kept)
    assert alias.read_bytes() == b"old and new"
    assert (vault / "unselected.md").samefile(mirror / "note.md")
    assert (mirror / "note.md").read_bytes() == (backup / "files/Note.md").read_bytes() == b"old"


@pytest.mark.parametrize("failure", manifests.FAILURES)
def test_manifest_failure_stops_restore(
    trees: tuple[Path, Path, Path], monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    """Keep both versions in place without a durable recovery record."""
    manifests.check_failure(trees, monkeypatch, failure, lambda: _apply(*trees))


def test_apply_requires_paths_backup_and_confirmation(
    trees: tuple[Path, Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """An empty response cancels even with eligible notes."""
    vault, mirror, backup = trees
    assert _compare(vault, mirror, "--apply", "--backup-dir", backup, "--yes") == 2
    assert _compare(vault, mirror, "--apply", "--restore", "Note.md", "--yes") == 2
    monkeypatch.setattr(sys, "stdin", io.StringIO(""))
    assert _compare(vault, mirror, "--apply", "--restore", "Note.md", "--backup-dir", backup) == 1
    assert not backup.exists()
    assert (vault / "Note.md").read_bytes() == b"old"


@pytest.mark.parametrize(
    "extra", ["note.md", "Note.md", "../Note.md", "missing.md", "new.md", "diverged.md", "same.md"]
)
def test_one_bad_selection_refuses_all_before_backup(
    trees: tuple[Path, Path, Path], extra: str
) -> None:
    """Exact spelling, no repeated paths and an older match are all mandatory."""
    vault, mirror, backup = trees
    for name, data, time in (
        ("new.md", b"edit", 3),
        ("diverged.md", b"edit", 0),
        ("same.md", b"old and new", 0),
    ):
        _group(mirror, name)
        _write(vault / name, data, time)
    before = _contents(vault)
    assert _apply(vault, mirror, backup, "--restore", extra) == 2
    assert _contents(vault) == before
    assert not backup.exists()


def test_refuse_unsafe_groups(
    trees: tuple[Path, Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    """Block an empty, smaller or nested kept copy before changing any note."""
    vault, mirror, backup = trees
    _group(mirror, "empty.md", kept=b"")
    smaller = "Ideas (1)/smaller.md"
    _group(mirror, smaller, kept=b"x")
    _group(mirror, "nested.md")
    _write(mirror / "nested (1) (1).md", b"new", 3)
    for name in ("empty.md", smaller, "nested.md"):
        _write(vault / name, b"old", 0)
        assert _apply(vault, mirror, backup, "--restore", name) == 2
    out = capsys.readouterr().out
    assert "restore blocked by rule 3" in " ".join(out.split())
    assert "rule 9" in out
    assert "ambiguous  nested.md" in out
    assert not backup.exists()


def test_both_roots_and_backup_must_be_separate_unlinked_folders(
    trees: tuple[Path, Path, Path], tmp_path: Path
) -> None:
    """Reject nesting in either direction and a backup redirected by a junction."""
    vault, mirror, backup = trees
    assert _compare(vault, vault) == 2
    assert _compare(vault, tmp_path) == 2
    assert _compare(tmp_path, mirror) == 2
    for path in (vault / "save", mirror / "save", tmp_path):
        assert _apply(vault, mirror, path) == 2
    make_folder_link(backup, mirror)
    assert _apply(vault, mirror, backup / "save") == 2
    assert _compare(vault, backup) == 2
    assert not (mirror / "save").exists()
    assert not (vault / "save").exists()


@pytest.mark.parametrize("side", [0, 1], ids=["vault", "mirror"])
@pytest.mark.parametrize("child", ["", "Notes"], ids=["root", "ancestor"])
@pytest.mark.parametrize("short_name", [False, True], ids=["literal", "short"])
def test_compare_refuses_trash_before_offering_or_restoring_notes(
    trees: tuple[Path, Path, Path],
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    side: int,
    child: str,
    *,
    short_name: bool,
) -> None:
    """Neither spelling of a trash folder can make a note eligible for restore."""
    vault, mirror, backup = trees
    trash = tmp_path / ".trash"
    target = trash / child
    target.parent.mkdir(exist_ok=True)
    roots = [vault, mirror]
    roots[side].rename(target)
    before = _contents(tmp_path)
    roots[side] = _short_path(trash) / child if short_name else target
    vault, mirror = roots

    report = _compare(vault, mirror)
    preview = _compare(vault, mirror, "--restore", "Note.md")
    apply = _apply(vault, mirror, backup)
    assert (report, preview, apply) == (2, 2, 2)
    out = capsys.readouterr().out
    assert "outside .trash" in out
    assert "possible revert" not in out
    assert not backup.exists()
    assert _contents(tmp_path) == before


@pytest.mark.parametrize("short_name", [False, True], ids=["literal", "short"])
def test_restore_rechecks_trash_before_backup(
    trees: tuple[Path, Path, Path], *, short_name: bool
) -> None:
    """Resolving a parent step must not erase a protected component after review."""
    vault, mirror, backup = trees
    trash = mirror / ".Trash"
    trash.mkdir()
    through_trash = (_short_path(trash) if short_name else trash) / ".."
    before = _contents(vault), _contents(mirror)
    findings = compare.compare_folders(vault, mirror)
    plan = compare.plan_restore(findings, ["Note.md"], vault, mirror, None)

    assert _compare(vault, through_trash) == 2
    with pytest.raises(ValueError, match=r"outside \.trash"):
        compare.plan_restore(findings, ["Note.md"], vault, through_trash, None)
    with pytest.raises(ValueError, match=r"outside \.trash"):
        compare.apply_restore(plan, vault, through_trash, backup)
    assert not backup.exists()
    assert (_contents(vault), _contents(mirror)) == before


def test_short_name_of_live_folder_allows_restore(trees: tuple[Path, Path, Path]) -> None:
    """An ordinary live folder stays eligible through its real short name."""
    vault, mirror, backup = trees
    live = vault.rename(vault.with_name("Live notes"))
    alias = _short_path(live)
    before = _contents(live), _contents(mirror)
    assert _compare(alias, mirror) == 0
    assert _compare(alias, mirror, "--restore", "Note.md") == 0
    assert (_contents(live), _contents(mirror)) == before
    assert not backup.exists()
    assert _apply(alias, mirror, backup) == 0
    assert _contents(live) == {"Note.md": b"old and new"}
    assert _contents(backup / "originals") == {"Note.md": b"old"}
    assert _contents(mirror) == before[1]


@pytest.mark.parametrize("other", ["vault note", "mirror group", "mirror singleton"])
def test_folded_paths_are_ambiguous_only_for_distinct_entries(
    trees: tuple[Path, Path, Path], capsys: pytest.CaptureFixture[str], other: str
) -> None:
    """Two names can refer to one folder on macOS and two on other volumes."""
    vault, mirror, backup = trees
    _write(vault / "straße/a.md", b"old", 0)
    _group(mirror, "strasse/a.md")
    extra = vault / "strasse" if other == "vault note" else mirror / "straße"
    if extra.exists():
        # Both spellings already lead to the same entry. Only the exact vault
        # spelling can select it, even when the file system accepts both.
        before = _contents(vault), _contents(mirror)
        assert _compare(vault, mirror, "--restore", "strasse/a.md") == 2
        assert _compare(vault, mirror, "--restore", "straße/a.md") == 0
        assert "ambiguous" not in capsys.readouterr().out
        assert before == (_contents(vault), _contents(mirror))
        return
    if other == "mirror group":
        _group(extra, "a.md")
    else:
        _write(extra / "a.md", b"unrelated", 0)
    before = _contents(vault), _contents(mirror)
    assert _apply(vault, mirror, backup, "--restore", "straße/a.md") == 2
    assert "ambiguous  strasse/a.md" in capsys.readouterr().out
    assert before == (_contents(vault), _contents(mirror))
    assert not backup.exists()


@pytest.mark.parametrize(
    ("plain", "sibling"),
    [("a.md", None), ("a.md", "a (2) (1).md"), ("a (2).md", "a.md")],
)
@pytest.mark.parametrize("options", [(), ("--apply", "--yes")], ids=["preview", "apply"])
def test_competing_copy_stays_ambiguous_when_grouped(
    trees: tuple[Path, Path, Path],
    capsys: pytest.CaptureFixture[str],
    plain: str,
    sibling: str | None,
    options: tuple[str, ...],
) -> None:
    """A competing a (2).md can match by its literal name or as copy 2 of a.md."""
    vault, mirror, backup = trees
    name = f"Strasse/{plain}"
    _write(vault / name, b"old", 0)
    _group(mirror, name)
    other = mirror / "Straße"
    if other.exists():
        pytest.skip("This volume treats Straße and Strasse as the same folder")
    _write(other / "a (2).md", b"competing", 2)
    if sibling:
        _write(other / sibling, b"sibling", 3)
    before = _contents(vault), _contents(mirror)
    assert _compare(vault, mirror, "--restore", name, "--backup-dir", backup, *options) == 2
    out = capsys.readouterr().out
    assert f"ambiguous  {name.casefold()}" in out
    assert "mirror/Straße/a (2).md" in out
    assert before == (_contents(vault), _contents(mirror))
    assert not backup.exists()


def test_restore_uses_exact_vault_spelling_despite_an_unrelated_conflict(
    trees: tuple[Path, Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    """Only the selected note changes, even where notes and Notes name one folder."""
    vault, mirror, backup = trees
    _write(vault / "Notes/a.md", b"old", 0)
    _group(mirror, "notes/a.md")
    _write(vault / "Strasse/a.md", b"old", 0)
    _group(mirror, "Strasse/a.md", kept=b"other version")
    _group(mirror, "Straße/a (2).md")
    notes, sources = _contents(vault), _contents(mirror)
    alias = ("--restore", "notes/a.md", "--backup-dir", backup)
    for options in ((), ("--apply", "--yes")):
        assert _compare(vault, mirror, *alias, *options) == 2
        assert (notes, sources) == (_contents(vault), _contents(mirror))
        assert not backup.exists()
    selection = ("--restore", "Notes/a.md", "--backup-dir", backup)
    assert _compare(vault, mirror, *selection) == 0
    assert "ambiguous  strasse/a.md" in capsys.readouterr().out.casefold()
    assert (notes, sources) == (_contents(vault), _contents(mirror))
    assert not backup.exists()
    assert _compare(vault, mirror, *selection, "--apply", "--yes") == 0
    assert _contents(vault) == {**notes, "Notes/a.md": b"old and new"}
    assert _contents(mirror) == sources


@pytest.mark.parametrize("side", [0, 1])
def test_incomplete_listing_or_unreadable_note_blocks_restore(
    trees: tuple[Path, Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    side: int,
) -> None:
    """Failure on either side cannot be treated as an empty folder or absent copy."""
    vault, mirror, backup = trees
    _write(vault / "hidden/a.md", b"old", 0)
    _group(mirror, "hidden/a.md")
    hidden = trees[side] / "hidden"
    with monkeypatch.context() as patch:
        deny_path(patch, "iterdir", hidden)
        assert _compare(vault, mirror) == 1
        out = capsys.readouterr().out
        assert "uncertain  hidden/a.md" in out
        assert "mirror only" not in out
        assert "no mirror group" not in out
        assert _apply(vault, mirror, backup) == 2
    real_open = fileops.open_regular_file
    unreadable = [vault / "Note.md", mirror / "note.md"][side]

    def deny_read(path: Path) -> BinaryIO:
        """Simulate a file the user can list but cannot open.

        Args:
            path: The file to read.

        Returns:
            BinaryIO: The real file for other paths.

        Raises:
            PermissionError: For the selected unreadable file.
        """
        if path == unreadable:
            raise PermissionError(str(path))
        return real_open(path)

    monkeypatch.setattr(fileops, "open_regular_file", deny_read)
    assert _compare(vault, mirror) == 1
    assert _apply(vault, mirror, backup) == 2
    assert not backup.exists()


def test_folder_links_are_never_entered(
    trees: tuple[Path, Path, Path], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Junctions and symlinked folders supply no evidence."""
    vault, mirror, backup = trees
    _group(tmp_path / "outside", "secret.md")
    make_folder_link(mirror / "linked", tmp_path / "outside")
    make_folder_link(vault / "linked", tmp_path / "outside")
    assert _apply(vault, mirror, backup) == 2
    assert "secret.md" not in capsys.readouterr().out
    assert not backup.exists()


def test_special_files_and_linked_copies_are_never_evidence(
    trees: tuple[Path, Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    """Even a higher numbered link or FIFO must not be silently left out of a group."""
    if sys.platform == "win32":
        pytest.skip("POSIX FIFOs and file symlinks")
    vault, mirror, backup = trees
    os.mkfifo(mirror / "note (2).md")
    (mirror / "note (3).md").symlink_to(vault / "Note.md")
    assert _apply(vault, mirror, backup) == 2
    out = capsys.readouterr().out
    assert "in sync" not in out
    assert "possible revert" not in out
    assert not backup.exists()


def test_changed_history_of_later_selection_invalidates_entire_review(
    trees: tuple[Path, Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Same size and time, same possible revert, but different intervening bytes."""
    vault, mirror, backup = trees
    _write(vault / "next.md", b"old", 0)
    _group(mirror, "next.md", kept=b"one")
    _write(mirror / "next (2).md", b"old and new", 2)
    before_first_call(
        monkeypatch, cleanup, "copy_verified", lambda: _write(mirror / "next (1).md", b"two", 1)
    )
    assert _apply(vault, mirror, backup, "--restore", "next.md") == 3
    assert _contents(vault) == {"Note.md": b"old", "next.md": b"old"}
    assert not _contents(backup / "originals")


@pytest.mark.parametrize("change", ["vault", "source", "added", "staged", "snapshot", "manifest"])
def test_changes_during_preparation_stop_before_the_first_move(
    trees: tuple[Path, Path, Path], monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    """Changes to the evidence or either saved version invalidate the review."""
    vault, mirror, backup = trees
    target = {
        "vault": vault / "Note.md",
        "source": mirror / "note (1).md",
        "added": mirror / "note (2).md",
        "staged": backup / "staged" / "Note.md",
        "snapshot": backup / "files" / "Note.md",
        "manifest": backup / "manifest.json",
    }[change]
    real_copy = cleanup.copy_verified

    def change_after_staging(
        source: Path, dest: Path, sha256: str | None, *, expected_size: int
    ) -> bool:
        """Save both files for real and inject a concurrent edit after verification."""
        verified = real_copy(source, dest, sha256, expected_size=expected_size)
        if source.parent == mirror:
            target.write_bytes(b"edit")
        return verified

    monkeypatch.setattr(cleanup, "copy_verified", change_after_staging)
    assert _apply(vault, mirror, backup) == 3
    assert target.read_bytes() == b"edit"
    assert (vault / "Note.md").read_bytes() == (b"edit" if change == "vault" else b"old")
    assert not (backup / "originals" / "Note.md").exists()


@pytest.mark.parametrize("size", [0, fileops._HASH_CHUNK + 3])
def test_saved_file_requires_exact_length_even_with_matching_digest(
    tmp_path: Path, size: int
) -> None:
    """Verify an empty or multi-chunk file and reject early EOF and extra bytes."""
    saved = tmp_path / "saved.md"
    data = b"x" * size
    saved.write_bytes(data)
    digest = hashlib.sha256(data).hexdigest()
    assert fileops.digest_matches(saved, size, digest)
    assert not fileops.digest_matches(saved, size + 1, digest)
    saved.write_bytes(data + b"!")
    assert not fileops.digest_matches(saved, size, digest)


@pytest.mark.parametrize(
    ("folder", "verification"),
    [
        ("files", 1),
        ("staged", 1),
        ("files", 2),
        ("staged", 2),
        ("files", 3),
        ("staged", 3),
        ("staged", 4),
    ],
)
def test_growth_during_each_restore_verification(
    trees: tuple[Path, Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    folder: str,
    verification: int,
) -> None:
    """Grow a saved file after opening it and count bytes returned on each pass.

    Args:
        trees: Two disposable trees and a proposed backup folder.
        monkeypatch: Fixture for observing real file reads.
        capsys: Capture the recovery guidance.
        folder: Vault snapshots or staged replacements.
        verification: Change the file after copying (1), during the batch check (2),
            before moving its original (3) or just before installation (4).
    """
    vault, mirror, backup = trees
    _write(vault / "next.md", b"old", 0)
    _group(mirror, "next.md")
    sources = _contents(mirror)
    target = backup / folder / "next.md"
    size = len(b"old" if folder == "files" else b"old and new")
    reads: list[int] = []
    real_open = fileops.open_regular_file

    def observe(path: Path) -> BinaryIO:
        """Append after the metadata check, then measure the real file reads.

        Args:
            path: File being opened for reading.

        Returns:
            The open file, with a byte counter for the selected file.
        """
        handle = real_open(path)
        if path != target:
            return handle
        reads.append(0)
        if len(reads) == verification:
            with path.open("ab") as writer:
                writer.write(b"more")
        read = handle.read

        def count(size: int = -1) -> bytes:
            """Count only bytes delivered to the verifier."""
            data = read(size)
            reads[-1] += len(data)
            return data

        monkeypatch.setattr(handle, "read", count)
        return handle

    monkeypatch.setattr(fileops, "open_regular_file", observe)
    assert _apply(vault, mirror, backup, "--restore", "next.md") == 3
    assert reads == [size] * (verification - 1) + [size + 1]
    assert _contents(mirror) == sources
    live = {"Note.md": b"old", "next.md": b"old"}
    originals = {}
    if verification >= 3:
        live["Note.md"] = b"old and new"
        originals["Note.md"] = b"old"
    if verification == 4:
        originals["next.md"] = live.pop("next.md")
    assert _contents(vault) == live
    assert _contents(backup / "originals") == originals
    out = " ".join(capsys.readouterr().out.split())
    assert "Keep sync paused" in out
    for name in ("manifest.json", "originals/", "files/", "staged/"):
        assert name in out


@pytest.mark.parametrize(
    ("folder", "damage", "seconds"), [("staged", b"old and bad", 1), ("files", b"bad", 0)]
)
def test_damaged_second_restore_file_stops_before_any_move(
    trees: tuple[Path, Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    folder: str,
    damage: bytes,
    seconds: int,
) -> None:
    """Detect damage to the second note after staging and before the first move.

    The damaged file must remain available for inspection. Both live trees must
    retain their original bytes and no vault note may reach `originals/`.

    Args:
        trees: Vault, mirror and proposed backup folder.
        monkeypatch: Alter the selected file just after verifying the last replacement.
        folder: `files` for the vault snapshot or `staged` for the replacement.
        damage: Different bytes of the same length as the selected file.
        seconds: Offset from the test epoch that preserves its modification time.
    """
    vault, mirror, backup = trees
    _write(vault / "next.md", b"old", 0)
    _group(mirror, "next.md")
    before = _contents(vault), _contents(mirror)
    target = backup / folder / "next.md"
    real_copy = cleanup.copy_verified

    def damage_after_staging(
        source: Path, dest: Path, sha256: str | None, *, expected_size: int
    ) -> bool:
        """Return the real verification result even when the saved bytes change afterward.

        Args:
            source: Vault note or kept mirror copy.
            dest: Snapshot or staging path. Staging the second note triggers the edit.
            sha256: Expected digest of the saved bytes.
            expected_size: Reviewed byte count for the verification read.

        Returns:
            Whether the copy passed verification before the edit.

        Raises:
            OSError: If copying, verifying or editing the file fails.
        """
        verified = real_copy(source, dest, sha256, expected_size=expected_size)
        if dest == backup / "staged" / "next.md":
            _write(target, damage, seconds)
        return verified

    monkeypatch.setattr(cleanup, "copy_verified", damage_after_staging)
    assert _apply(vault, mirror, backup, "--restore", "next.md") == 3
    assert target.read_bytes() == damage
    assert (_contents(vault), _contents(mirror)) == before
    assert not _contents(backup / "originals")


@pytest.mark.parametrize("folder", ["staged", "files", "vault"])
def test_damage_after_first_install_stops_before_moving_second_note(
    trees: tuple[Path, Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    folder: str,
) -> None:
    """Stop before moving the second note if its live or saved bytes change.

    The first replacement stays live and only its original moves to `originals/`.
    A late vault edit must survive alongside the intact snapshot and staged
    replacement. The mirror stays unchanged in every case.

    Args:
        trees: Vault, mirror and proposed backup folder.
        monkeypatch: Alter the second note just after installing the first.
        capsys: Capture the warning to keep sync paused and the recovery paths.
        folder: Edit the live note (`vault`), its snapshot (`files`) or its
            replacement (`staged`). A live edit preserves size and modification time.
    """
    vault, mirror, backup = trees
    _write(vault / "next.md", b"old", 0)
    _group(mirror, "next.md")
    sources = _contents(mirror)
    changed_folder = vault if folder == "vault" else backup / folder
    rename = cleanup.rename_without_replacing

    def damage_after_install(source: Path, target: Path) -> None:
        """Change one version of the second note once the first replacement is live."""
        rename(source, target)
        if target == vault / "Note.md":
            # Match the live note's size and timestamp so only its digest reveals the edit.
            _write(changed_folder / "next.md", b"bad", 0)

    monkeypatch.setattr(cleanup, "rename_without_replacing", damage_after_install)
    assert _apply(vault, mirror, backup, "--restore", "next.md") == 3
    live = b"bad" if folder == "vault" else b"old"
    assert _contents(vault) == {"Note.md": b"old and new", "next.md": live}
    assert _contents(mirror) == sources
    assert _contents(backup / "originals") == {"Note.md": b"old"}
    out = " ".join(capsys.readouterr().out.split())
    if folder == "vault":
        assert "Note changed" in out
        assert _contents(backup / "files") == {"Note.md": b"old", "next.md": b"old"}
        assert _contents(backup / "staged") == {"next.md": b"old and new"}
    assert "Keep sync paused" in out
    for name in ("manifest.json", "originals/", "files/", "staged/"):
        assert name in out


@pytest.mark.parametrize("arrival", ["edit", "occupy"])
def test_late_edit_or_taken_original_is_never_overwritten(
    trees: tuple[Path, Path, Path], monkeypatch: pytest.MonkeyPatch, arrival: str
) -> None:
    """A competing save survives even in the gap between the last check and rename."""
    vault, mirror, backup = trees
    original = backup / "originals" / "Note.md"
    note = vault / "Note.md"
    target = note if arrival == "edit" else original
    before_first_call(
        monkeypatch, cleanup, "rename_without_replacing", lambda: target.write_bytes(b"late")
    )
    assert _apply(vault, mirror, backup) == 3
    assert original.read_bytes() == b"late"
    assert (backup / "files" / "Note.md").read_bytes() == b"old"
    if arrival == "edit":
        assert not note.exists()
    else:
        assert note.read_bytes() == b"old"


@pytest.mark.parametrize(
    "event",
    ["arrival", "interrupt", "changed source", "mirror link", "late write", "linked stage"],
)
def test_stop_after_move_with_recovery_record_and_guidance(
    trees: tuple[Path, Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    event: str,
) -> None:
    """No fallback overwrites an arriving edit or installs a changed mirror version."""
    vault, mirror, backup = trees
    note = vault / "Note.md"
    rename = cleanup.rename_without_replacing

    def move_then_react(source: Path, target: Path) -> None:
        """Check the durable plan, move the live file, then simulate another client.

        Args:
            source: File being moved.
            target: Its new name.

        Raises:
            KeyboardInterrupt: When testing interruption during the install.
        """
        record = json.loads((backup / "manifest.json").read_bytes())["plan"][0]
        assert Path(record["backup"]).read_bytes() == b"old"
        assert record["source_sha256"] == hashlib.sha256(b"old and new").hexdigest()
        rename(source, target)
        if event == "late write":
            if target == note:
                Path(record["original"]).write_bytes(b"late")
            return
        if source == note:
            if event == "interrupt":
                raise KeyboardInterrupt
            if event == "arrival":
                note.write_bytes(b"keep me")
            elif event == "mirror link":
                make_folder_link(mirror / "note (1) (1).md", backup / "files")
            elif event == "linked stage":
                make_hard_link(backup / "alias", Path(record["staged"]))
            else:
                (mirror / "note (1).md").write_bytes(b"changed")

    monkeypatch.setattr(cleanup, "rename_without_replacing", move_then_react)
    assert _apply(vault, mirror, backup) == (130 if event == "interrupt" else 3)
    out = capsys.readouterr().out
    assert "manifest.json" in out
    assert "originals/" in out
    if event == "late write":
        assert (backup / "originals" / "Note.md").read_bytes() == b"late"
        assert (backup / "files" / "Note.md").read_bytes() == b"old"
        assert note.read_bytes() == b"old and new"
        return
    assert (backup / "originals" / "Note.md").read_bytes() == b"old"
    assert (backup / "staged" / "Note.md").read_bytes() == b"old and new"
    if event == "linked stage":
        assert "hard link" in out
        assert (backup / "alias").samefile(backup / "staged" / "Note.md")
    if event == "arrival":
        assert note.read_bytes() == b"keep me"
    else:
        assert not note.exists()


def _short_path(folder: Path) -> Path:
    """Use the short name Windows assigned, skipping volumes without one.

    Args:
        folder: Existing temporary directory.

    Returns:
        Path: The same directory with only its final component shortened.

    Raises:
        OSError: If Windows cannot look up the short path.
    """
    if sys.platform != "win32":
        pytest.skip("NTFS short names require Windows")
    short = ctypes.create_unicode_buffer(32768)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    length = kernel32.GetShortPathNameW(str(folder), short, len(short))
    if not length:
        raise ctypes.WinError(ctypes.get_last_error())
    assert length < len(short)
    alias = folder.with_name(Path(short.value).name)
    if alias == folder:
        pytest.skip("No NTFS short name on this volume")
    assert alias.samefile(folder)
    return alias


def _write(path: Path, data: bytes, seconds: int) -> None:
    """Write a note with a fixed modification time relative to the test epoch."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    os.utime(path, (_T0 + seconds, _T0 + seconds))


def _group(root: Path, name: str, kept: bytes = b"old and new") -> None:
    """Make a plain file and copy 1 with strictly increasing times."""
    path = root / name
    _write(path, b"old", 0)
    _write(path.with_stem(f"{path.stem} (1)"), kept, 1)


def _contents(root: Path) -> dict[str, bytes]:
    """Capture a small ordinary test tree for comparison before and after the command."""
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*") if p.is_file()}


def _compare(*tokens: str | Path) -> int:
    """Run the real compare command and return its exit code."""
    return run_cli("compare", *tokens)


def _apply(vault: Path, mirror: Path, backup: Path, *extra: str) -> int:
    """Request a restore of Note.md with any extra options under test."""
    return _compare(
        vault, mirror, "--restore", "Note.md", "--apply", "--backup-dir", backup, "--yes", *extra
    )
