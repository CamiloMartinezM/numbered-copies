"""Tests for planning and applying a cleanup."""

import ctypes
import errno
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import textwrap
import threading
import types
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, BinaryIO
from unittest.mock import Mock

import pytest

from numbered_copies import cleanup, copies, fileops
from numbered_copies.cleanup import (
    CleanupRefusedError,
    CleanupStoppedError,
    apply_cleanup,
    check_backup_dir,
    default_backup_dir,
    plan_cleanup,
)
from numbered_copies.copies import scan_folder
from numbered_copies.rules import (
    FolderReport,
    Review,
    Status,
    check_folder,
    fingerprint,
)
from tests.helpers import (
    T0,
    before_first_call,
    deny_path,
    make_dangling_link,
    make_folder_link,
    make_hard_link,
)
from tests.helpers import text_ladder as _ladder

if sys.platform == "win32":
    import _winapi
    import msvcrt

windows_only = pytest.mark.skipif(
    sys.platform != "win32", reason="needs the Windows read-only attribute or file locking"
)
# Root ignores folder permissions, so the POSIX tests cannot fail for it.
posix_permissions = pytest.mark.skipif(
    sys.platform == "win32" or os.geteuid() == 0,
    reason="needs POSIX folder permissions, which Windows and root do not have",
)


@pytest.fixture
def root(tmp_path: Path) -> Path:
    """A scanned folder kept apart from the backup folders the tests create."""
    folder = tmp_path / "synced"
    folder.mkdir()
    return folder


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A home folder inside `tmp_path`, so the default backup folders never touch the real one."""
    folder = tmp_path / "home"
    monkeypatch.setenv("HOME", str(folder))  # POSIX
    monkeypatch.setenv("USERPROFILE", str(folder))  # Windows
    return folder


def test_plan_refuses_flagged_without_skip(root: Path) -> None:
    """A flagged group stops the plan unless flagged groups are skipped."""
    _ladder(root, "bad.md", ["longer text", "short"])

    with pytest.raises(CleanupRefusedError, match="flagged"):
        plan_cleanup(_check(root), skip_flagged=False)


def test_plan_refusal_suggests_accept_for_groups_that_can_be_accepted(root: Path) -> None:
    """Groups flagged by rules 2 to 7 can be reviewed and accepted, so the refusal says how."""
    _ladder(root, "bad.md", ["longer text", "short"])

    with pytest.raises(CleanupRefusedError) as refused:
        plan_cleanup(_check(root), skip_flagged=False)

    assert "--accept" in str(refused.value)
    assert "rule 9" not in str(refused.value)


def test_plan_refusal_counts_groups_that_fail_rule_9(root: Path) -> None:
    """With some groups failing rule 9, the refusal suggests --accept and counts those."""
    _ladder(root, "bad.md", ["longer text", "short"])
    _ladder(root, "empty.md", ["", ""])

    with pytest.raises(CleanupRefusedError) as refused:
        plan_cleanup(_check(root), skip_flagged=False)

    message = str(refused.value)
    assert "--accept" in message
    assert re.search(r"\b1\b[^.]*rule 9", message)


def test_plan_refusal_does_not_suggest_accept_when_every_flagged_group_fails_rule_9(
    root: Path,
) -> None:
    """Nothing can be accepted, so the refusal only offers --skip-flagged."""
    _ladder(root, "empty.md", ["", ""])
    _ladder(root, "other.md", ["", ""])

    with pytest.raises(CleanupRefusedError) as refused:
        plan_cleanup(_check(root), skip_flagged=False)

    message = str(refused.value)
    assert "--accept" not in message
    assert "rule 9" in message
    assert "--skip-flagged" in message


def test_plan_skip_flagged_keeps_only_unflagged(root: Path) -> None:
    """With `skip_flagged`, flagged groups are left out and returned separately."""
    _ladder(root, "bad.md", ["longer text", "short"])
    _ladder(root, "good.md", _growing(2))

    plan = plan_cleanup(_check(root), skip_flagged=True)

    assert [p.report.group.plain_name for p in plan.selected] == ["good.md"]
    assert [s.group.plain_name for s in plan.flagged] == ["bad.md"]


def test_plan_leaves_warned_groups_out_unless_included(root: Path) -> None:
    """Only unaccepted warnings need consent outside numbered folders."""
    _ladder(root, "clear.md", _growing(2))
    _ladder(root, "warned.md", ["a\nb\n", "a\nc\nd\n"])  # loses line "b": rule 8 yellow
    _ladder(root, "reviewed.md", ["longer text", "short"])
    report = _check(root, accepted=_accept(root, "reviewed.md"))

    default = plan_cleanup(report, skip_flagged=False)
    included = plan_cleanup(report, skip_flagged=False, include_warned=True)

    assert [p.report.group.plain_name for p in default.selected] == ["clear.md", "reviewed.md"]
    assert [g.group.plain_name for g in default.omitted_warned] == ["warned.md"]
    assert included.omitted_warned == []
    assert [p.report.group.plain_name for p in included.selected] == [
        "clear.md",
        "reviewed.md",
        "warned.md",
    ]


def test_plan_leaves_groups_inside_numbered_folders_out_unless_included(root: Path) -> None:
    """A group in a numbered folder, or below one, is warned, so it is cleaned only on request."""
    _ladder(root, "clear.md", _growing(2))
    _ladder(root / "Projects (1)", "f.md", _growing(2))
    _ladder(root / "Projects (1)" / "sub", "f.md", _growing(2))
    report = _check(root)

    default = plan_cleanup(report, skip_flagged=False)
    included = plan_cleanup(report, skip_flagged=False, include_warned=True)

    assert [p.report.group.relative_to(root) for p in default.selected] == ["clear.md"]
    assert sorted(p.report.group.relative_to(root) for p in included.selected) == [
        "Projects (1)/f.md",
        "Projects (1)/sub/f.md",
        "clear.md",
    ]


def test_plan_leaves_groups_inside_numbered_folders_with_a_dot_out_unless_included(
    root: Path,
) -> None:
    """A dot before " (N)" in the folder name does not let its groups be cleaned unasked."""
    _ladder(root / "1. Projects (1)", "n.md", _growing(2))
    _ladder(root / "D.v1 (1)" / "sub", "n.md", _growing(2))
    report = _check(root)

    default = plan_cleanup(report, skip_flagged=False)
    included = plan_cleanup(report, skip_flagged=False, include_warned=True)

    assert default.selected == []
    assert sorted(p.report.group.relative_to(root) for p in included.selected) == [
        "1. Projects (1)/n.md",
        "D.v1 (1)/sub/n.md",
    ]


def test_plan_leaves_accepted_groups_inside_numbered_folders_out_unless_included(
    root: Path,
) -> None:
    """Accepting covers red results, not the warning about where the group is."""
    _ladder(root / "Projects (1)", "f.md", ["longer text", "short"])
    _ladder(root, "reviewed.md", ["longer text", "short"])
    accepted = {**_accept(root, "Projects (1)/f.md"), **_accept(root, "reviewed.md")}
    report = _check(root, accepted=accepted)

    default = plan_cleanup(report, skip_flagged=False)
    included = plan_cleanup(report, skip_flagged=False, include_warned=True)

    assert [p.report.group.relative_to(root) for p in default.selected] == ["reviewed.md"]
    assert [g.group.relative_to(root) for g in default.omitted_warned] == ["Projects (1)/f.md"]
    assert sorted(p.report.group.relative_to(root) for p in included.selected) == [
        "Projects (1)/f.md",
        "reviewed.md",
    ]


def test_plan_cleans_the_groups_of_a_numbered_scanned_folder(tmp_path: Path) -> None:
    """When the numbered folder is the scanned folder, its groups are not warned for that."""
    scanned = tmp_path / "Projects (1)"
    _ladder(scanned, "f.md", _growing(2))

    plan = plan_cleanup(_check(scanned), skip_flagged=False)

    assert [p.report.group.plain_name for p in plan.selected] == ["f.md"]


def test_plan_orders_moves_high_to_low(root: Path) -> None:
    """Moves run from the highest non-kept copy down to the plain file."""
    _ladder(root, "a.md", _growing(4))

    (planned,) = plan_cleanup(_check(root), skip_flagged=False).selected

    assert [c.number for c in planned.move] == [2, 1, 0]
    assert [(c.number, target) for c, target in planned.rename] == [(3, root / "a.md")]


def test_plan_orders_reviewed_sparse_ladders(root: Path) -> None:
    """Gaps preserve descending moves and ascending keep-all renames in scan order."""
    for stem in ("separate", "ordinary"):
        paths = _ladder(root, f"{stem}.md", _growing(4))
        paths[2].rename(root / f"{stem} (9).md")
        paths[3].rename(root / f"{stem} (100003).md")
    reviews = {
        r.group.plain_name: Review(
            fingerprint(r.contents), keep_all=r.group.plain_name == "separate.md"
        )
        for r in _check(root).groups
    }

    ordinary, separate = plan_cleanup(_check(root, reviews), skip_flagged=False).selected

    assert [c.number for c in ordinary.move] == [9, 1, 0]
    assert [(c.number, target) for c, target in ordinary.rename] == [
        (100003, root / "ordinary.md")
    ]
    assert separate.move == []
    assert [c.number for c, _ in separate.rename] == [1, 9, 100003]


def test_default_backup_dir_is_outside_and_timestamped(root: Path, home: Path) -> None:
    """The default backup folder lives under the home folder and carries the folder name."""
    backup = default_backup_dir(root, datetime(2026, 11, 30, 14, 5, 9, tzinfo=UTC))

    assert backup == home / "numbered-copies-backups" / "synced-20261130-140509"


def test_default_backup_dir_adds_a_suffix_when_the_name_is_taken(root: Path, home: Path) -> None:
    """Runs started in the same second get `-2`, `-3`, ... instead of one shared folder."""
    now = datetime(2026, 11, 30, 14, 5, 9, tzinfo=UTC)
    names = []

    for _attempt in range(3):
        backup = default_backup_dir(root, now)
        backup.mkdir(parents=True)
        names.append(backup.name)

    assert names == [
        "synced-20261130-140509",
        "synced-20261130-140509-2",
        "synced-20261130-140509-3",
    ]
    assert backup.parent == home / "numbered-copies-backups"


def test_dangling_backup_names_are_taken_and_cannot_be_used(root: Path, home: Path) -> None:
    """A missing link target neither frees the name nor provides a usable parent."""
    now = datetime(2026, 11, 30, 14, 5, 9, tzinfo=UTC)
    taken = default_backup_dir(root, now)
    taken.parent.mkdir(parents=True)
    make_dangling_link(taken, home)

    assert default_backup_dir(root, now) == taken.with_name(f"{taken.name}-2")
    for path in (taken, taken / "sub"):
        with pytest.raises(CleanupRefusedError, match=re.escape(str(taken))):
            check_backup_dir(root, path)
    assert os.path.lexists(taken)


def test_apply_keeps_max_under_plain_name_and_backs_up_every_copy(
    root: Path, tmp_path: Path
) -> None:
    """The kept copy takes the plain name; every copy, the kept one too, is backed up first."""
    plain, first, kept = _ladder(root / "sub", "a.md", _growing(3))
    originals = {p: _sha(p) for p in (plain, first, kept)}
    backup = tmp_path / "backup"
    planned = plan_cleanup(_check(root), skip_flagged=False)

    (outcome,) = apply_cleanup(planned, root=root, backup_dir=backup)

    assert outcome.status == "done"
    assert sorted(p.name for p in (root / "sub").iterdir()) == ["a.md"]
    assert _sha(root / "sub" / "a.md") == originals[kept]
    assert _sha(backup / "files" / "sub" / "a.md") == originals[plain]
    assert _sha(backup / "files" / "sub" / "a (1).md") == originals[first]
    assert _sha(backup / "files" / "sub" / "a (2).md") == originals[kept]
    retained = backup / "originals" / "sub"
    assert {p.name: _sha(p) for p in retained.iterdir()} == {
        p.name: originals[p] for p in (plain, first)
    }
    manifest = json.loads((backup / "manifest.json").read_text(encoding="utf-8"))
    (group,) = manifest["groups"]
    assert group["group"] == "sub/a.md"
    assert group["status"] == "done"
    assert [a["action"] for a in group["actions"]] == [
        "backup",
        "backup",
        "backup",
        "move",
        "move",
        "rename",
    ]
    assert {a["backup"] for a in group["actions"] if a["action"] == "backup"} == {
        str(backup / "files" / "sub" / name) for name in ("a.md", "a (1).md", "a (2).md")
    }


@pytest.mark.parametrize("linked", [0, 2], ids=["plain", "kept"])
def test_link_outside_the_group_blocks_even_the_first_move(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, linked: int
) -> None:
    """A link added during backup to a later source must leave the entire group intact."""
    paths = _ladder(root, "a.md", _growing(3))
    before = {path: path.read_bytes() for path in paths}
    planned = plan_cleanup(_check(root), skip_flagged=False)
    backup = tmp_path / "backup"
    alias = tmp_path / "outside"
    _after_journal(monkeypatch, "backup", lambda: make_hard_link(alias, paths[linked]))

    (outcome,) = apply_cleanup(planned, root=root, backup_dir=backup)

    assert outcome.status == "skipped"
    assert "hard link" in outcome.detail
    assert alias.samefile(paths[linked])
    assert {path: path.read_bytes() for path in paths} == before
    assert [row["action"] for row in _journal(backup)] == ["backup"] * 3
    snapshot = backup / "files" / paths[linked].name
    assert not snapshot.samefile(alias)
    assert snapshot.read_bytes() == alias.read_bytes()


@pytest.mark.parametrize("linked", [0, 2], ids=["unchanged plain file", "last rename"])
def test_keep_all_checks_hard_links_only_for_the_files_being_renamed(
    root: Path, tmp_path: Path, linked: int
) -> None:
    """An untouched plain file may have another name, but every rename must be safe."""
    paths = _ladder(root, "a.md", ["longer", "one", "two"])
    alias = tmp_path / "outside"
    make_hard_link(alias, paths[linked])
    review = Review(fingerprint(_check(root).groups[0].contents), keep_all=True)
    planned = plan_cleanup(_check(root, {"a.md": review}), skip_flagged=False)
    backup = tmp_path / "backup"

    (outcome,) = apply_cleanup(planned, root=root, backup_dir=backup)

    assert alias.samefile(paths[linked])
    assert paths[0].read_bytes() == b"longer"
    if linked == 0:
        assert outcome.status == "done"
        assert (root / "a - 1.md").read_bytes() == b"one"
        assert (root / "a - 2.md").read_bytes() == b"two"
        assert not (backup / "files/a.md").samefile(alias)
    else:
        assert outcome.status == "skipped"
        assert "hard link" in outcome.detail
        assert [p.read_bytes() for p in paths[1:]] == [b"one", b"two"]
        assert set(root.iterdir()) == set(paths)


@pytest.mark.parametrize(
    "name",
    ["manifest.json", "manifest.json.tmp", "MANIFEST.JSON"],
    ids=["manifest", "temporary file", "upper case"],
)
def test_top_level_file_named_like_the_manifest_keeps_its_backup(
    root: Path, tmp_path: Path, name: str
) -> None:
    """The manifest never overwrites a backup, whatever the scanned files are called."""
    plain, _copy = _ladder(root, name, _growing(2))
    original = plain.read_bytes()
    planned = plan_cleanup(_check(root), skip_flagged=False)
    backup = tmp_path / "backup"

    (outcome,) = apply_cleanup(planned, root=root, backup_dir=backup)

    assert outcome.status == "done"
    manifest = json.loads((backup / "manifest.json").read_text(encoding="utf-8"))
    (group,) = manifest["groups"]
    (plain_backup,) = [
        Path(a["backup"])
        for a in group["actions"]
        if a["action"] == "backup" and a["path"] == str(plain)
    ]
    assert plain_backup.read_bytes() == original


def test_every_backup_in_the_manifest_exists_with_its_recorded_hash(
    root: Path, tmp_path: Path
) -> None:
    """After a whole run, each backup action points at a file with the hash it records."""
    _ladder(root, "manifest.json", _growing(3))
    _ladder(root, "manifest.json.tmp", _growing(2, prefix="tmp"))
    _ladder(root / "sub", "a.md", _growing(3, prefix="sub"))
    planned = plan_cleanup(_check(root), skip_flagged=False)
    backup = tmp_path / "backup"

    outcomes = apply_cleanup(planned, root=root, backup_dir=backup)

    assert [o.status for o in outcomes] == ["done"] * 3
    manifest = json.loads((backup / "manifest.json").read_text(encoding="utf-8"))
    backups = [
        action
        for group in manifest["groups"]
        for action in group["actions"]
        if action["action"] == "backup"
    ]
    assert len(backups) == 8
    assert len({action["backup"] for action in backups}) == 8
    for action in backups:
        assert _sha(Path(action["backup"])) == action["sha256"]


@pytest.mark.parametrize("short_name", [False, True], ids=["hard link", "NTFS short name"])
def test_a_second_group_cannot_overwrite_a_verified_backup(
    root: Path, tmp_path: Path, *, short_name: bool
) -> None:
    """Two spellings of a backup name must never allow a second write.

    Args:
        root: Folder with the literal short name created before the long name.
        tmp_path: Also holds the backup on the test volume.
        short_name: Use a real short name if available, or create a deterministic alias.
    """
    later = _ladder(root, "ABCDEF~2.MD" if short_name else "z.md", ["x\n", "x\nx\n"])
    earlier = _ladder(root, "ABCDEF long name.md" if short_name else "a.md", ["z\n", "z\nz\n"])
    planned = plan_cleanup(_check(root), skip_flagged=False)
    backup = tmp_path / "backup"
    first = backup / "files" / earlier[0].name
    alias = first.with_name(later[0].name)

    def alias_first_backup(outcome: cleanup.GroupOutcome) -> None:
        """Expose the first plain backup under the later group's plain name."""
        if outcome.group != earlier[0].name:
            return
        if not short_name:
            alias.hardlink_to(first)
        elif not alias.exists() or not alias.samefile(first):
            pytest.skip("this volume did not assign the expected NTFS short name")

    outcomes = apply_cleanup(planned, root=root, backup_dir=backup, on_group=alias_first_backup)

    assert [o.status for o in outcomes] == ["done", "skipped"]
    assert alias.name in outcomes[1].detail
    assert [path.read_bytes() for path in later] == [b"x\n", b"x\nx\n"]
    assert first.read_bytes() == b"z\n"
    for group in _manifest(backup)["groups"]:
        for action in group["actions"]:
            if action["action"] == "backup":
                assert _sha(Path(action["backup"])) == action["sha256"]


@pytest.mark.parametrize(
    ("label", "filesystem", "links", "refused"),
    [
        ("Google Drive", "FAT32", 0, True),
        ("Local", "FAT32", 0, False),
        ("Google Drive", "NTFS", 0, False),
        ("Google Drive", "FAT32", 1, False),
    ],
)
def test_apply_cleanup_checks_all_three_streamed_drive_properties(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    label: str,
    filesystem: str,
    links: int,
    *,
    refused: bool,
) -> None:
    """Direct callers get the same protection, independent of the folder's name.

    Args:
        tmp_path: Parent of the synthetic source and backup.
        monkeypatch: Supplies simulated Windows volume metadata.
        label: Volume label.
        filesystem: Filesystem name.
        links: Link count on the volume root.
        refused: Whether the volume matches the tested signature.
    """
    root = tmp_path / "Google Drive" / "My Drive"
    plain, kept = _ladder(root, "note.md", _growing(2))
    planned = plan_cleanup(_check(root), skip_flagged=False)
    backup = tmp_path / "backup"
    mount = Mock(spec=Path)
    mount.stat.return_value.st_nlink = links
    monkeypatch.setattr(cleanup, "_windows_volume", lambda _root: (mount, label, filesystem))

    if refused:
        with pytest.raises(CleanupRefusedError, match="streamed Google Drive"):
            apply_cleanup(planned, root=root, backup_dir=backup)
        assert not backup.exists()
        assert plain.exists()
        assert kept.exists()
    else:
        (outcome,) = apply_cleanup(planned, root=root, backup_dir=backup)
        assert outcome.status == "done"
        assert plain.read_text(encoding="utf-8") == _growing(2)[1]
        assert not kept.exists()


def test_backup_on_a_different_filesystem_is_refused_before_it_is_created(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A missing destination inherits the device of the nearest existing parent."""
    paths = _ladder(root, "a.md", _growing(2))
    planned = plan_cleanup(_check(root), skip_flagged=False)
    mount = tmp_path / "mount"
    mount.mkdir()
    stat_path = Path.stat

    def stat_on_other_device(path: Path, *, follow_symlinks: bool = True) -> os.stat_result:
        """Report a different device for the mount point."""
        info = stat_path(path, follow_symlinks=follow_symlinks)
        if path != mount:
            return info
        return os.stat_result((*info[:2], info.st_dev + 1, *info[3:]))

    monkeypatch.setattr(Path, "stat", stat_on_other_device)
    with pytest.raises(CleanupRefusedError, match="same filesystem"):
        apply_cleanup(planned, root=root, backup_dir=mount / "new" / "backup")

    assert not (mount / "new").exists()
    assert all(p.exists() for p in paths)


def test_backup_dir_inside_folder_is_refused(root: Path) -> None:
    """A backup folder inside the scanned folder is refused before anything changes."""
    paths = _ladder(root, "a.md", _growing(2))
    planned = plan_cleanup(_check(root), skip_flagged=False)

    with pytest.raises(CleanupRefusedError, match="outside"):
        apply_cleanup(planned, root=root, backup_dir=root / "backup")

    assert all(p.exists() for p in paths)


@pytest.mark.parametrize("kind", ["root", "empty", "missing"])
def test_backup_under_another_spelling_of_the_root(root: Path, kind: str) -> None:
    """Even an empty plan must keep its manifest outside the scan, including through aliases."""
    alternate = root.with_name("Synced")
    alternate.mkdir(exist_ok=True)
    backup = alternate if kind == "root" else alternate / "backup"
    if kind == "empty":
        backup.mkdir()
    planned = plan_cleanup(_check(root), skip_flagged=False)

    if alternate.samefile(root):
        with pytest.raises(CleanupRefusedError, match="must lie outside"):
            apply_cleanup(planned, root=root, backup_dir=backup)
        if kind == "missing":
            assert not backup.exists()
        else:
            assert not list(backup.iterdir())
    else:
        apply_cleanup(planned, root=root, backup_dir=backup)
        assert (backup / "manifest.json").is_file()
        assert not list(root.iterdir())


def test_backup_cannot_be_inside_the_target_of_a_linked_root(root: Path, tmp_path: Path) -> None:
    """A direct caller can spell the scan root through a link and the backup without it."""
    link = tmp_path / "link"
    make_folder_link(link, root)
    with pytest.raises(CleanupRefusedError, match="must lie outside"):
        check_backup_dir(link, root / "backup")


def test_backup_dir_not_empty_is_refused(root: Path, tmp_path: Path) -> None:
    """A backup folder that already holds files is refused, so backups never mix."""
    _ladder(root, "a.md", _growing(2))
    backup = tmp_path / "backup"
    backup.mkdir()
    (backup / "old.txt").write_text("x", encoding="utf-8")
    planned = plan_cleanup(_check(root), skip_flagged=False)

    with pytest.raises(CleanupRefusedError, match="empty"):
        apply_cleanup(planned, root=root, backup_dir=backup)


@pytest.mark.parametrize("with_group", [False, True], ids=["empty", "selected"])
def test_apply_refuses_an_incomplete_scan_before_backup(
    root: Path, tmp_path: Path, *, with_group: bool
) -> None:
    """Even a partial plan with nothing selected cannot reserve a backup."""
    paths = _ladder(root, "a.md", _growing(2)) if with_group else []
    scan = scan_folder(root)
    scan.unreadable_dirs.append(root / "locked")
    planned = plan_cleanup(check_folder(scan), skip_flagged=True, include_warned=True)
    backup = tmp_path / "backup"

    assert bool(planned.selected) is with_group
    with pytest.raises(CleanupRefusedError, match="incomplete scan"):
        apply_cleanup(planned, root=root, backup_dir=backup)

    assert not backup.exists()
    assert all(path.exists() for path in paths)


@pytest.mark.parametrize("with_group", [False, True], ids=["empty", "selected"])
def test_apply_refuses_a_different_root_before_backup(
    root: Path, tmp_path: Path, *, with_group: bool
) -> None:
    """An ancestor can contain every selected path and still be the wrong root."""
    scanned = root / "sub"
    scanned.mkdir()
    paths = _ladder(scanned, "a.md", _growing(2)) if with_group else []
    planned = plan_cleanup(_check(scanned), skip_flagged=False)
    backup = tmp_path / "backup"

    with pytest.raises(CleanupRefusedError, match="scanned folder"):
        apply_cleanup(planned, root=root, backup_dir=backup)

    assert not backup.exists()
    assert all(path.exists() for path in paths)


@pytest.mark.parametrize("with_group", [False, True], ids=["empty", "selected"])
@pytest.mark.parametrize("when", ["after scan", "after planning", "after backup check"])
def test_apply_refuses_a_replaced_root_before_backup(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, when: str, *, with_group: bool
) -> None:
    """Matching paths, contents and times cannot authorize cleanup of a different folder.

    Args:
        root: Scanned folder.
        tmp_path: Parent of both folders and the proposed backup.
        monkeypatch: Allows a change just before backup reservation.
        when: Point at which the replacement takes the scanned name.
        with_group: Include a clear group or plan no changes.
    """
    if with_group:
        _ladder(root, "a.md", _growing(2))
    expected = {p.name: p.read_bytes() for p in root.iterdir()}
    saved = tmp_path / "saved"
    backup = tmp_path / "backup"

    def replace_root() -> None:
        """Keep the original folder and put an identical tree at the same path."""
        root.rename(saved)
        shutil.copytree(saved, root)

    scan = scan_folder(root)
    if when == "after scan":
        replace_root()
    planned = plan_cleanup(check_folder(scan), skip_flagged=False)
    if when == "after planning":
        replace_root()
    if when == "after backup check":
        _after_backup_check(monkeypatch, replace_root)

    assert bool(planned.selected) is with_group
    with pytest.raises(CleanupRefusedError, match="scanned folder"):
        apply_cleanup(planned, root=root, backup_dir=backup)

    assert not backup.exists()
    for folder in (root, saved):
        assert {p.name: p.read_bytes() for p in folder.iterdir()} == expected


def test_link_to_the_original_root_cannot_authorize_a_backup(root: Path, tmp_path: Path) -> None:
    """A link or junction to the same folder still changes the scanned entry."""
    planned = plan_cleanup(_check(root), skip_flagged=False)
    saved = root.rename(tmp_path / "saved")
    make_folder_link(root, saved)
    backup = tmp_path / "backup"

    with pytest.raises(CleanupRefusedError, match="scanned folder's identity"):
        apply_cleanup(planned, root=root, backup_dir=backup)
    assert not backup.exists()
    assert not list(saved.iterdir())


def test_root_changed_during_scan_stays_unverified(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A walk across two identities cannot authorize either folder, even after a swap back."""
    saved = tmp_path / "saved"
    backup = tmp_path / "backup"

    def replace_root() -> None:
        """Start the walk in a different folder."""
        root.rename(saved)
        root.mkdir()

    before_first_call(monkeypatch, copies, "walk_tree", replace_root)
    planned = plan_cleanup(_check(root), skip_flagged=False)
    with pytest.raises(CleanupRefusedError, match="scanned folder's identity"):
        apply_cleanup(planned, root=root, backup_dir=backup)
    root.rmdir()
    saved.rename(root)
    with pytest.raises(CleanupRefusedError, match="scanned folder's identity"):
        apply_cleanup(planned, root=root, backup_dir=backup)
    assert not backup.exists()


@pytest.mark.parametrize("when", ["scan", "apply"])
def test_unavailable_root_identity_allows_only_preview(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, when: str
) -> None:
    """A failed identity lookup at either end blocks even a complete, clear plan."""
    paths = _ladder(root, "a.md", _growing(2))
    with monkeypatch.context() as patch:
        if when == "scan":
            deny_path(patch, "lstat", root)
        scan = scan_folder(root)
    planned = plan_cleanup(check_folder(scan), skip_flagged=False)
    assert planned.selected
    assert not planned.incomplete
    if when == "apply":
        deny_path(monkeypatch, "lstat", root)
    backup = tmp_path / "backup"
    with pytest.raises(CleanupRefusedError, match="scanned folder's identity"):
        apply_cleanup(planned, root=root, backup_dir=backup)
    assert not backup.exists()
    assert all(p.exists() for p in paths)


def test_apply_cannot_redirect_a_relative_scan_by_changing_folders(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The same relative path in a different working folder names a different root."""
    plain, kept = _ladder(root, "a.md", _growing(2))
    monkeypatch.chdir(root)
    scan = scan_folder(Path())
    other = tmp_path / "other"
    other.mkdir()
    monkeypatch.chdir(other)
    planned = plan_cleanup(check_folder(scan), skip_flagged=False)
    backup = tmp_path / "backup"

    with pytest.raises(CleanupRefusedError, match="scanned folder"):
        apply_cleanup(planned, root=Path(), backup_dir=backup)

    assert not backup.exists()
    monkeypatch.chdir(root)
    (outcome,) = apply_cleanup(planned, root=Path(), backup_dir=backup)
    assert outcome.status == "done"
    assert plain.read_text(encoding="utf-8") == _growing(2)[1]
    assert not kept.exists()


def test_apply_rechecks_the_trusted_root_before_backup(root: Path, tmp_path: Path) -> None:
    """A trusted folder replaced by a link after planning blocks direct apply."""
    trusted, backup = tmp_path / "trusted", tmp_path / "backup"
    plain, kept = _ladder(root, "x.md", ["longer", "new"])
    _ladder(trusted, "x.md", ["new"])
    report = check_folder(scan_folder(root), trust_from=trusted)
    planned = plan_cleanup(report, skip_flagged=False)
    saved = trusted.rename(tmp_path / "saved")
    make_folder_link(trusted, saved)

    with pytest.raises(CleanupRefusedError, match="trust-from"):
        apply_cleanup(planned, root=root, backup_dir=backup)

    assert not backup.exists()
    assert plain.read_bytes() == b"longer"
    assert kept.read_bytes() == b"new"


def test_empty_plan_keeps_the_backup_outside_the_trusted_tree(root: Path, tmp_path: Path) -> None:
    """Even with no groups, a manifest must not be written into the trusted tree."""
    trusted = tmp_path / "trusted"
    trusted.mkdir()
    planned = plan_cleanup(check_folder(scan_folder(root), trust_from=trusted), skip_flagged=False)
    backup = trusted / "backup"

    with pytest.raises(CleanupRefusedError, match="trust-from"):
        apply_cleanup(planned, root=root, backup_dir=backup)

    assert not backup.exists()


def test_empty_plan_leaves_a_backup_folder_with_an_empty_manifest(
    root: Path, tmp_path: Path
) -> None:
    """The manifest is written before the first group, so a backup folder never lacks one."""
    backup = tmp_path / "backup"
    planned = plan_cleanup(_check(root), skip_flagged=False)

    outcomes = apply_cleanup(planned, root=root, backup_dir=backup)

    assert outcomes == []
    assert [p.name for p in backup.iterdir()] == ["manifest.json"]
    manifest = json.loads((backup / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["plan"] == []
    assert manifest["groups"] == []
    assert manifest["root"] == str(root)
    assert manifest["backup_dir"] == str(backup)


def test_manifest_exists_while_the_first_group_is_being_handled(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A run that dies in its first group still leaves a manifest next to the backups."""
    _ladder(root, "a.md", _growing(2))
    planned = plan_cleanup(_check(root), skip_flagged=False)
    backup = tmp_path / "backup"
    seen: list[bool] = []
    _after_moving(
        monkeypatch, root / "a.md", lambda: seen.append((backup / "manifest.json").is_file())
    )

    apply_cleanup(planned, root=root, backup_dir=backup)

    assert seen == [True]


def test_backup_dir_that_is_a_file_is_refused(root: Path, tmp_path: Path) -> None:
    """A backup path that names an existing file is refused with a message, not a traceback."""
    paths = _ladder(root, "a.md", _growing(2))
    not_a_folder = tmp_path / "some-file.txt"
    not_a_folder.write_text("x", encoding="utf-8")
    planned = plan_cleanup(_check(root), skip_flagged=False)

    with pytest.raises(CleanupRefusedError, match=r"some-file\.txt"):
        apply_cleanup(planned, root=root, backup_dir=not_a_folder)

    assert all(p.exists() for p in paths)
    assert not_a_folder.read_text(encoding="utf-8") == "x"


@pytest.mark.parametrize("below", ["sub", "sub/deeper"])
def test_backup_dir_below_a_file_is_refused(root: Path, tmp_path: Path, below: str) -> None:
    """A backup path below an existing file cannot become a folder, so it is refused up front."""
    paths = _ladder(root, "a.md", _growing(2))
    not_a_folder = tmp_path / "some-file.txt"
    not_a_folder.write_text("x", encoding="utf-8")
    backup = not_a_folder / below
    planned = plan_cleanup(_check(root), skip_flagged=False)

    with pytest.raises(CleanupRefusedError) as refused:
        apply_cleanup(planned, root=root, backup_dir=backup)

    assert str(backup) in str(refused.value)
    assert "below a file" in str(refused.value)
    assert "another run" not in str(refused.value)
    assert all(p.exists() for p in paths)
    assert not_a_folder.read_text(encoding="utf-8") == "x"


@pytest.mark.parametrize("when", ["before check", "after check"])
def test_link_above_backup_cannot_redirect_reservation(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, when: str
) -> None:
    """A linked ancestor must not receive the run folder or even its parents.

    Args:
        root: Source to clean.
        tmp_path: Parent of the proposed backup tree and the link target.
        monkeypatch: Inserts a link between the backup check and reservation.
        when: Whether the link is already present at the check.
    """
    paths = _ladder(root, "a.md", _growing(2))
    planned = plan_cleanup(_check(root), skip_flagged=False)
    link, other = tmp_path / "parent", tmp_path / "other"
    other.mkdir()
    backup = link / "new" / "backup"
    if when == "before check":
        make_folder_link(link, other)
        with pytest.raises(CleanupRefusedError, match="link"):
            check_backup_dir(root, backup)
    else:
        _after_backup_check(monkeypatch, lambda: make_folder_link(link, other))

    with pytest.raises(CleanupRefusedError, match="link"):
        apply_cleanup(planned, root=root, backup_dir=backup)

    assert not list(other.iterdir())
    assert all(p.exists() for p in paths)


def test_backup_dir_in_missing_parent_folders_is_created(root: Path, tmp_path: Path) -> None:
    """Parent folders that do not exist yet are no reason to refuse a backup folder."""
    _ladder(root, "a.md", _growing(2))
    backup = tmp_path / "new" / "parents" / "backup"
    planned = plan_cleanup(_check(root), skip_flagged=False)

    outcomes = apply_cleanup(planned, root=root, backup_dir=backup)

    assert [o.status for o in outcomes] == ["done"]
    assert (backup / "manifest.json").is_file()


def test_backup_folder_that_vanishes_after_the_check_is_refused(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An empty backup folder that another program removes after the check cannot be claimed.

    The run is refused with a message naming the folder, not ended by a `FileNotFoundError`, and
    the message does not blame another run.
    """
    paths = _ladder(root, "a.md", _growing(2))
    backup = tmp_path / "backup"
    backup.mkdir()
    planned = plan_cleanup(_check(root), skip_flagged=False)
    _after_backup_check(monkeypatch, backup.rmdir)

    with pytest.raises(CleanupRefusedError, match="cannot be used") as refused:
        apply_cleanup(planned, root=root, backup_dir=backup)

    assert str(backup) in str(refused.value)
    assert "another run" not in str(refused.value)
    assert all(p.exists() for p in paths)


@pytest.mark.parametrize("below", ["sub", "sub/deeper"])
def test_parent_folder_that_cannot_be_created_is_not_blamed_on_another_run(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, below: str
) -> None:
    """A file that takes the place of a parent folder after the check is refused honestly.

    `FileExistsError` from creating the parent folders is no sign that another run holds the
    backup folder, so the message must not say so.
    """
    paths = _ladder(root, "a.md", _growing(2))
    blocker = tmp_path / "blocker"
    backup = blocker / below
    planned = plan_cleanup(_check(root), skip_flagged=False)
    _after_backup_check(monkeypatch, lambda: blocker.write_text("x", encoding="utf-8"))

    with pytest.raises(CleanupRefusedError, match="cannot be used") as refused:
        apply_cleanup(planned, root=root, backup_dir=backup)

    assert str(backup) in str(refused.value)
    assert "another run" not in str(refused.value)
    assert all(p.exists() for p in paths)
    assert blocker.read_text(encoding="utf-8") == "x"


@pytest.mark.parametrize("occupant", ["file", "folder"])
def test_first_manifest_that_cannot_be_written_is_refused(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, occupant: str
) -> None:
    """Refuse the run without disturbing an entry that arrived after the folder check.

    Args:
        root: Source with a single group.
        tmp_path: Parent of the empty backup folder.
        monkeypatch: Occupies the temporary name before the first write.
        occupant: Kind of entry at the temporary name.
    """
    paths = _ladder(root, "a.md", _growing(2))
    backup = tmp_path / "backup"
    backup.mkdir()
    planned = plan_cleanup(_check(root), skip_flagged=False)
    temporary = backup / "manifest.json.tmp"
    if occupant == "file":
        _after_backup_check(monkeypatch, lambda: temporary.write_bytes(b"other writer"))
    else:
        _after_backup_check(monkeypatch, temporary.mkdir)

    with pytest.raises(CleanupRefusedError, match="manifest") as refused:
        apply_cleanup(planned, root=root, backup_dir=backup)

    assert str(backup) in str(refused.value)
    assert "remove" in str(refused.value)
    assert all(p.exists() for p in paths)
    assert not (backup / "files").exists()
    assert (backup / "manifest.json").read_bytes() == b""
    if occupant == "file":
        assert temporary.read_bytes() == b"other writer"
    else:
        assert temporary.is_dir()


@pytest.mark.parametrize("probe", ["stat", "iterdir"])
def test_check_backup_dir_refuses_a_folder_it_cannot_look_at(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, probe: str
) -> None:
    """A file-system error while the check looks at the backup folder is a refusal.

    The stand-ins make `Path.stat` or `Path.iterdir` fail for the folder, as a folder or a
    parent folder without permissions does; the tests below run it for real where POSIX
    permissions exist. Python 3.14's `Path.exists` hides such errors, so the check must stat the
    paths itself for the refusal to be the same on every version.
    """
    backup = tmp_path / "backup"
    backup.mkdir()
    deny_path(monkeypatch, probe, backup)

    with pytest.raises(CleanupRefusedError, match="cannot be checked") as refused:
        check_backup_dir(root, backup)

    assert str(backup) in str(refused.value)


def test_apply_cleanup_refuses_a_backup_folder_it_cannot_look_at(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first look at the backup folder, which comes before the check, is guarded too."""
    paths = _ladder(root, "a.md", _growing(2))
    backup = tmp_path / "backup"
    planned = plan_cleanup(_check(root), skip_flagged=False)
    deny_path(monkeypatch, "stat", backup)

    with pytest.raises(CleanupRefusedError, match="cannot be checked") as refused:
        apply_cleanup(planned, root=root, backup_dir=backup)

    assert str(backup) in str(refused.value)
    assert all(p.exists() for p in paths)
    assert not os.path.exists(backup)  # `os.path.exists` does not go through `Path.stat`


@posix_permissions
@pytest.mark.parametrize("locked", ["the folder", "its parent folder"])
def test_backup_folder_without_permissions_is_refused(
    root: Path, tmp_path: Path, locked: str
) -> None:
    """An unlistable empty folder, or one below an unsearchable folder, is refused.

    This runs with real permissions; the stand-in tests above cover Windows.
    """
    paths = _ladder(root, "a.md", _growing(2))
    backup = tmp_path / "parent" / "backup"
    backup.mkdir(parents=True)
    protected = backup if locked == "the folder" else backup.parent
    planned = plan_cleanup(_check(root), skip_flagged=False)
    protected.chmod(0)
    try:
        with pytest.raises(CleanupRefusedError, match="cannot be checked") as refused:
            apply_cleanup(planned, root=root, backup_dir=backup)
    finally:
        protected.chmod(stat.S_IRWXU)

    assert str(backup) in str(refused.value)
    assert all(p.exists() for p in paths)
    assert list(backup.iterdir()) == []


@pytest.mark.parametrize("how", ["stand-in", pytest.param("permissions", marks=posix_permissions)])
def test_default_backup_dir_refuses_a_folder_it_cannot_look_at(
    root: Path, home: Path, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    """A default backup folder that cannot be looked at is refused, not a `PermissionError`.

    The stand-in makes `Path.stat` fail for the folder the default name would take; the other
    case takes the permissions of `~/numbered-copies-backups` away for real.
    """
    backups = home / "numbered-copies-backups"
    backups.mkdir(parents=True)
    taken = backups / "synced-20261130-140509"
    if how == "permissions":
        backups.chmod(0)
    else:
        deny_path(monkeypatch, "stat", taken)
    try:
        with pytest.raises(CleanupRefusedError, match="cannot be checked") as refused:
            default_backup_dir(root, datetime(2026, 11, 30, 14, 5, 9, tzinfo=UTC))
    finally:
        if how == "permissions":
            backups.chmod(stat.S_IRWXU)

    assert str(taken) in str(refused.value)


@pytest.mark.parametrize(
    ("existing", "other_run_writes_manifest"),
    [(False, False), (False, True), (True, True)],
    ids=["missing folder appears", "missing folder reserved", "empty folder claimed"],
)
def test_run_that_loses_the_race_for_the_backup_folder_is_refused(
    root: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    existing: bool,
    other_run_writes_manifest: bool,
) -> None:
    """Another run takes the folder after the check: this run is refused and copies nothing."""
    paths = _ladder(root, "a.md", _growing(3))
    backup = tmp_path / "backup"
    if existing:
        backup.mkdir()
    planned = plan_cleanup(_check(root), skip_flagged=False)

    def other_run_reserves() -> None:
        """Take the backup folder, as a second run that passed the check first would."""
        backup.mkdir(exist_ok=True)
        if other_run_writes_manifest:
            (backup / "manifest.json").write_text('{"other": "run"}', encoding="utf-8")

    _after_backup_check(monkeypatch, other_run_reserves)

    with pytest.raises(CleanupRefusedError, match="in use by another run"):
        apply_cleanup(planned, root=root, backup_dir=backup)

    assert all(p.exists() for p in paths)
    assert not (backup / "files").exists()
    if other_run_writes_manifest:
        assert (backup / "manifest.json").read_text(encoding="utf-8") == '{"other": "run"}'


def test_run_that_creates_the_backup_folder_but_loses_the_claim_is_refused(
    root: Path, tmp_path: Path
) -> None:
    """Another run that finds the new, empty folder and claims it first wins; this run is refused.

    Creating the folder is not enough to reserve it: a second run can pass its check on the
    empty folder and create `manifest.json` before this run does.
    """
    paths = _ladder(root, "a.md", _growing(3))
    backup = tmp_path / "backup"
    planned = plan_cleanup(_check(root), skip_flagged=False)

    class ClaimedAfterMkdir(Path):
        """A path whose `mkdir` is followed at once by another run claiming the folder."""

        def mkdir(self, *args: Any, **kwargs: Any) -> None:
            """Create the folder, then let another run claim it with its manifest.

            Only the backup folder itself is claimed, not the parent folders `apply_cleanup`
            creates first.

            Args:
                *args: Passed on to `Path.mkdir`.
                **kwargs: Passed on to `Path.mkdir`.
            """
            super().mkdir(*args, **kwargs)
            if self == backup:
                (self / "manifest.json").write_text('{"other": "run"}', encoding="utf-8")

    with pytest.raises(CleanupRefusedError, match="in use by another run"):
        apply_cleanup(planned, root=root, backup_dir=ClaimedAfterMkdir(backup))

    assert all(p.exists() for p in paths)
    assert sorted(p.name for p in backup.iterdir()) == ["manifest.json"]
    assert (backup / "manifest.json").read_text(encoding="utf-8") == '{"other": "run"}'


@pytest.mark.parametrize("existing", [False, True], ids=["missing folder", "empty folder"])
def test_of_two_runs_given_one_backup_folder_exactly_one_goes_ahead(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, existing: bool
) -> None:
    """Two runs that pass the check together cannot overwrite each other's backups.

    Args:
        tmp_path: Parent of two separate sources and a shared backup location.
        monkeypatch: Synchronizes the runs after both have checked the backup path.
        existing: Whether the runs compete for an empty folder or create a missing one.
    """
    roots = [tmp_path / "one", tmp_path / "two"]
    plans = []
    for folder in roots:
        _ladder(folder, "a.md", _growing(2, prefix=folder.name))
        plans.append(plan_cleanup(_check(folder), skip_flagged=False))
    backup = tmp_path / "backup"
    if existing:
        backup.mkdir()
    both_checked = threading.Barrier(2, timeout=30)

    def check_then_wait(root: Path, backup_dir: Path) -> None:
        """Check the backup folder for real, then wait until the other run has checked too.

        Args:
            root: The scanned folder.
            backup_dir: The backup folder.
        """
        check_backup_dir(root, backup_dir)
        both_checked.wait()

    monkeypatch.setattr(cleanup, "check_backup_dir", check_then_wait)

    def run(index: int) -> list[cleanup.GroupOutcome] | CleanupRefusedError:
        """Clean one scanned folder into the shared backup folder.

        Args:
            index: Which of the two runs.

        Returns:
            list[cleanup.GroupOutcome] | CleanupRefusedError: The outcomes, or the refusal.
        """
        try:
            return apply_cleanup(plans[index], root=roots[index], backup_dir=backup)
        except CleanupRefusedError as refusal:
            return refusal

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(run, [0, 1]))

    refusals = [r for r in results if isinstance(r, CleanupRefusedError)]
    finished = [r for r in results if not isinstance(r, CleanupRefusedError)]
    assert len(refusals) == 1
    assert "in use by another run" in str(refusals[0])
    assert [[o.status for o in outcomes] for outcomes in finished] == [["done"]]
    winner = results.index(finished[0])
    assert sorted(p.name for p in roots[winner].iterdir()) == ["a.md"]
    assert sorted(p.name for p in roots[1 - winner].iterdir()) == ["a (1).md", "a.md"]
    manifest = json.loads((backup / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["root"] == str(roots[winner])
    backups = [
        action
        for group in manifest["groups"]
        for action in group["actions"]
        if action["action"] == "backup"
    ]
    assert len(backups) == 2
    for action in backups:
        assert _sha(Path(action["backup"])) == action["sha256"]


def test_apply_skips_group_changed_since_check(root: Path, tmp_path: Path) -> None:
    """A group edited after the check is skipped untouched; other groups still run."""
    changed = _ladder(root, "a.md", _growing(2))
    _ladder(root, "b.md", _growing(2))
    planned = plan_cleanup(_check(root), skip_flagged=False)
    changed[0].write_text("edited after the check", encoding="utf-8")

    outcomes = apply_cleanup(planned, root=root, backup_dir=tmp_path / "backup")

    assert [o.status for o in outcomes] == ["skipped", "done"]
    assert all(p.exists() for p in changed)
    assert not (root / "b (1).md").exists()


def test_backup_that_cannot_be_copied_skips_its_group_and_the_run_continues(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An error while copying a backup, with nothing moved yet, skips the group, not the run."""
    paths = _ladder(root, "a.md", _growing(3))
    _ladder(root, "b.md", _growing(2))
    planned = plan_cleanup(_check(root), skip_flagged=False)
    real_copy = cleanup._copy_backup

    def copy_unless_it_is_copy_1(src: Path, dst: Path) -> None:
        """Copy for real, except that the backup of copy 1 fails.

        Args:
            src: File to copy.
            dst: Where the copy goes.

        Raises:
            PermissionError: For `a (1).md`.
        """
        if src.name == "a (1).md":
            raise PermissionError(13, "Permission denied", str(src))
        real_copy(src, dst)

    monkeypatch.setattr(cleanup, "_copy_backup", copy_unless_it_is_copy_1)

    outcomes = apply_cleanup(planned, root=root, backup_dir=tmp_path / "backup")

    assert [o.status for o in outcomes] == ["skipped", "done"]
    assert "Permission denied" in outcomes[0].detail
    assert all(p.exists() for p in paths)
    # The kept copy was backed up before the failure, and the manifest says so.
    assert [a["action"] for a in outcomes[0].actions] == ["backup"]
    manifest = json.loads((tmp_path / "backup" / "manifest.json").read_text(encoding="utf-8"))
    assert [g["status"] for g in manifest["groups"]] == ["skipped", "done"]
    assert [a["action"] for a in manifest["groups"][0]["actions"]] == ["backup"]


def test_backup_that_differs_skips_its_group_before_any_move(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A backup whose hash differs skips the group, and the run goes on with the next one."""
    paths = _ladder(root, "a.md", _growing(3))
    _ladder(root, "b.md", _growing(2))
    planned = plan_cleanup(_check(root), skip_flagged=False)
    real_copy = cleanup._copy_backup

    def copy_garbling_copy_1(src: Path, dst: Path) -> None:
        """Copy for real, then damage the backup of copy 1.

        Args:
            src: File to copy.
            dst: Where the copy goes.
        """
        real_copy(src, dst)
        if src.name == "a (1).md":
            Path(dst).write_bytes(b"garbled")

    monkeypatch.setattr(cleanup, "_copy_backup", copy_garbling_copy_1)

    outcomes = apply_cleanup(planned, root=root, backup_dir=tmp_path / "backup")

    assert [o.status for o in outcomes] == ["skipped", "done"]
    assert outcomes[0].detail == "backup of a (1).md differs; nothing moved"
    assert all(p.exists() for p in paths)
    assert [a["action"] for a in outcomes[0].actions] == ["backup"]


@pytest.mark.parametrize(
    "edited",
    [0, 1, 2],
    ids=["the plain file", "another copy", "the kept copy"],
)
def test_copy_edited_after_its_backup_skips_its_group_before_any_move(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, edited: int
) -> None:
    """A copy that changes right after its backup, the kept copy included, moves nothing."""
    paths = _ladder(root, "a.md", _growing(3))
    _ladder(root, "b.md", _growing(2))
    planned = plan_cleanup(_check(root), skip_flagged=False)
    real_copy = cleanup._copy_backup

    def copy_then_edit_the_copy(src: Path, dst: Path) -> None:
        """Copy for real, then edit the file that was just backed up, like an editor or a client.

        Args:
            src: File to copy.
            dst: Where the copy goes.
        """
        real_copy(src, dst)
        if src == paths[edited]:
            src.write_text("edited after its backup", encoding="utf-8")

    monkeypatch.setattr(cleanup, "_copy_backup", copy_then_edit_the_copy)

    outcomes = apply_cleanup(planned, root=root, backup_dir=tmp_path / "backup")

    assert [o.status for o in outcomes] == ["skipped", "done"]
    assert outcomes[0].detail == f"{paths[edited].name} changed after its backup; nothing moved"
    assert all(p.exists() for p in paths)
    assert paths[edited].read_text(encoding="utf-8") == "edited after its backup"
    assert [a["action"] for a in outcomes[0].actions] == ["backup"] * 3


@pytest.mark.parametrize(
    "new_name", ["x (2).md", "X (3).md"], ids=["a newer copy", "a newer copy spelled in capitals"]
)
def test_copy_added_after_the_check_skips_its_group_before_any_move(
    root: Path, tmp_path: Path, new_name: str
) -> None:
    """A newer copy that a sync client adds after the check is not left behind by a "done"."""
    paths = _ladder(root, "x.md", ["1\n", "1\n2\n"])
    _ladder(root, "y.md", _growing(2))
    planned = plan_cleanup(_check(root), skip_flagged=True)
    newer = root / new_name
    newer.write_text("1\n2\n3\n", encoding="utf-8", newline="")

    outcomes = apply_cleanup(planned, root=root, backup_dir=tmp_path / "backup")

    assert [o.status for o in outcomes] == ["skipped", "done"]
    assert outcomes[0].detail == f"{new_name} appeared after the check; nothing moved"
    assert all(p.exists() for p in [*paths, newer])
    assert [a["action"] for a in outcomes[0].actions] == ["backup"] * 2


@pytest.mark.parametrize("when", ["backup", "move"])
@pytest.mark.parametrize("unrelated", ["xylograph.png", "Xylophone (1).md", "x (1) (2).txt"])
def test_unreadable_unrelated_name_does_not_interrupt_cleanup(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, when: str, unrelated: str
) -> None:
    """A shared prefix or suffix cannot make an unrelated entry part of rule 9.

    Args:
        root: Source folder with a clear group.
        tmp_path: Parent of the backup.
        monkeypatch: Denies metadata access after a real journal flush.
        when: After the backups or after moving the plain file.
        unrelated: An entry outside the group and any possible child group.
    """
    plain, kept = _ladder(root, "x.md", _growing(2))
    old, new = plain.read_bytes(), kept.read_bytes()
    other = root / unrelated
    other.write_bytes(b"untouched")
    planned = plan_cleanup(_check(root), skip_flagged=False)
    with monkeypatch.context() as patch:
        deny_path(patch, "lstat", other)
        assert _check(root).verdict is Status.GREEN
    _after_journal(monkeypatch, when, lambda: deny_path(monkeypatch, "lstat", other))
    backup = tmp_path / "backup"

    (outcome,) = apply_cleanup(planned, root=root, backup_dir=backup)

    assert outcome.status == "done"
    assert {p.name: p.read_bytes() for p in root.iterdir()} == {
        plain.name: new,
        unrelated: b"untouched",
    }
    assert (backup / "originals" / plain.name).read_bytes() == old
    assert (backup / "files" / plain.name).read_bytes() == old
    assert (backup / "files" / kept.name).read_bytes() == new
    assert [row["action"] for row in _journal(backup)] == ["backup", "backup", "move", "rename"]


@pytest.mark.parametrize("decision", ["trust-from", "keep-all"])
def test_rebuilding_a_reviewed_group_ignores_unrelated_names_with_the_same_suffix(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, decision: str
) -> None:
    """Rebuilding the ladder must also leave unrelated Markdown files alone.

    Args:
        root: Source folder.
        tmp_path: Parent of the backup and any trusted folder.
        monkeypatch: Denies access to the unrelated file's metadata.
        decision: How the group qualified for cleanup.
    """
    plain, kept = _ladder(root, "x.md", ["longer", "new"])
    other = root / "notes.md"
    other.write_bytes(b"untouched")
    if decision == "trust-from":
        trusted = tmp_path / "trusted"
        _ladder(trusted, "x.md", ["new"])
        report = check_folder(scan_folder(root), trust_from=trusted)
    else:
        review = Review(fingerprint(_check(root).groups[0].contents), keep_all=True)
        report = _check(root, {"x.md": review})
    planned = plan_cleanup(report, skip_flagged=False)
    deny_path(monkeypatch, "lstat", other)

    (outcome,) = apply_cleanup(planned, root=root, backup_dir=tmp_path / "backup")

    assert outcome.status == "done"
    assert other.read_bytes() == b"untouched"
    assert not kept.exists()
    if decision == "keep-all":
        assert plain.read_bytes() == b"longer"
        assert (root / "x - 1.md").read_bytes() == b"new"
    else:
        assert plain.read_bytes() == b"new"


@pytest.mark.parametrize(
    ("name", "related", "when"),
    [
        ("Budget (2019).md", "BUDGET.MD", "backup"),
        ("a (2).tar.gz", "A.TAR (1).GZ", "move"),
        ("a.tar.gz", "A (2).TAR.GZ", "move"),
        ("a.tar.gz", "A (2).TAR (1).GZ", "backup"),
        ("x.md", "X (1) (2).MD", "move"),
    ],
)
def test_unreadable_related_entry_skips_or_stops_before_the_kept_rename(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, related: str, when: str
) -> None:
    """Refuse an inaccessible parent, copy or child even if its plain file is missing.

    Args:
        root: Source folder with a clear group.
        tmp_path: Parent of the backup.
        monkeypatch: Adds an entry whose metadata cannot be read.
        name: The group's plain name.
        related: A name that could affect the ladder or nesting.
        when: After the backups or after moving the plain file.
    """
    plain, kept = _ladder(root, name, _growing(2))
    old, new = plain.read_bytes(), kept.read_bytes()
    planned = plan_cleanup(_check(root), skip_flagged=False)
    incoming = root / related
    deny_path(monkeypatch, "lstat", incoming)
    _after_journal(monkeypatch, when, lambda: incoming.write_bytes(b"incoming"))
    backup = tmp_path / "backup"

    (outcome,) = apply_cleanup(planned, root=root, backup_dir=backup)

    assert "PermissionError" in outcome.detail
    assert kept.read_bytes() == new
    assert incoming.read_bytes() == b"incoming"
    original = backup / "originals" / name
    if when == "backup":
        assert outcome.status == "skipped"
        assert plain.read_bytes() == old
        assert not original.exists()
    else:
        assert outcome.status == "stopped"
        assert original.read_bytes() == old
        assert not plain.exists()
    (record,) = _manifest(backup)["groups"]
    assert record["status"] == outcome.status
    assert record["actions"] == outcome.actions
    assert _journal(backup) == [{"group": name, **action} for action in outcome.actions]


@pytest.mark.parametrize(
    ("name", "arrivals"),
    [
        ("x.md", ["x (1) (1).md"]),
        ("x.md", ["X (2) (1).md", "x (2) (2).MD"]),
        ("..md", [". (2) (1).md", ". (2) (2).md"]),
        ("Budget (2019).md", ["budget.md"]),
        ("a (2).tar.gz", ["A.TAR (1).GZ"]),
        ("a.tar (2).gz", ["A (1).tar.gz"]),
        ("a.tar.gz", ["a.tar (1) (1).gz"]),
        ("a.tar.bz2", ["a (2) (1).tar.bz2", "a (2).tar (2).bz2"]),
        ("a.tar.xz", ["a (2) (1).tar.xz", "a (2) (2).tar.xz"]),
        ("a.tar.zst", ["a.tar (2) (1).zst", "a.tar (2) (2).zst"]),
    ],
)
def test_nesting_after_planning_skips_the_group_like_a_fresh_check(
    root: Path, tmp_path: Path, name: str, arrivals: list[str]
) -> None:
    """A new parent or child group fails rule 9 even without the intermediate file.

    Args:
        root: Source folder.
        tmp_path: Parent of the backup.
        name: Plain file of the initially clear group.
        arrivals: Files that form the other group after planning.
    """
    paths = _ladder(root, name, _growing(2))
    planned = plan_cleanup(_check(root), skip_flagged=False)
    for arrival in arrivals:
        (root / arrival).write_bytes(b"incoming")
    expected = {p.name: p.read_bytes() for p in root.iterdir()}
    fresh = _check(root)
    assert fresh.rule_counts()[9][Status.RED] == 2
    assert all(report.group.nested for report in fresh.groups)

    backup = tmp_path / "backup"
    (outcome,) = apply_cleanup(planned, root=root, backup_dir=backup)

    assert outcome.status == "skipped"
    assert "nested" in outcome.detail
    assert {p.name: p.read_bytes() for p in root.iterdir()} == expected
    assert [row["action"] for row in _journal(backup)] == ["backup"] * len(paths)
    assert not list((backup / "originals").iterdir())


@pytest.mark.skipif(sys.platform != "win32", reason="requires a Windows directory junction")
@pytest.mark.parametrize("decision", ["ordinary", "trust-from", "keep-all"])
def test_junction_named_like_a_nested_copy_is_pruned_throughout_cleanup(
    root: Path, tmp_path: Path, decision: str
) -> None:
    """A junction beside copy 1 cannot make a second group with it.

    Args:
        root: Source folder containing the real files and the junction.
        tmp_path: Parent of the junction target, backup and any trusted folder.
        decision: How the group qualified for cleanup.
    """
    contents = _growing(3) if decision == "ordinary" else ["longer", "one", "two"]
    plain, first, kept = _ladder(root, "x.md", contents)
    target = tmp_path / "outside"
    untouched = _ladder(target, "other.md", ["old", "new"])
    junction = root / "x (1) (1).md"
    make_folder_link(junction, target)
    assert junction.is_junction()

    scan = scan_folder(root)
    assert scan.files_scanned == 3
    assert scan.numbered_dirs == []
    (group,) = scan.groups
    assert not group.nested
    report = check_folder(scan)
    assert report.rule_counts()[9] == {Status.GREEN: 1}
    if decision == "trust-from":
        trusted = tmp_path / "trusted"
        _ladder(trusted, "x.md", [contents[2]])
        report = check_folder(scan, trust_from=trusted)
        assert report.groups[0].trusted_path == trusted / "x.md"
    elif decision == "keep-all":
        review = Review(fingerprint(report.groups[0].contents), keep_all=True)
        report = _check(root, {"x.md": review})
    else:
        assert report.verdict is Status.GREEN
    planned = plan_cleanup(report, skip_flagged=False)
    backup = tmp_path / "backup"

    (outcome,) = apply_cleanup(planned, root=root, backup_dir=backup)

    assert outcome.status == "done"
    assert junction.is_junction()
    assert [p.read_bytes() for p in untouched] == [b"old", b"new"]
    assert not first.exists()
    assert not kept.exists()
    if decision == "keep-all":
        assert plain.read_bytes() == b"longer"
        assert (root / "x - 1.md").read_bytes() == b"one"
        assert (root / "x - 2.md").read_bytes() == b"two"
    else:
        assert plain.read_bytes() == contents[2].encode()
        assert (backup / "originals" / first.name).read_bytes() == contents[1].encode()
        assert (backup / "originals" / plain.name).read_bytes() == contents[0].encode()


@pytest.mark.parametrize(
    ("name", "lone"),
    [
        ("x.md", "x (2) (1).md"),
        ("Budget (2019).md", "Budget (2019) (2) (1).md"),
        ("a.tar.gz", "a (1) (1).tar.gz"),
    ],
)
def test_lone_files_and_numbered_folders_do_not_create_nesting(
    root: Path, tmp_path: Path, name: str, lone: str
) -> None:
    """A missing intermediate file needs two copies, even with another archive spelling."""
    plain, kept = _ladder(root, name, _growing(2))
    expected = kept.read_bytes()
    planned = plan_cleanup(_check(root), skip_flagged=False)
    (root / lone).write_bytes(b"lone")
    (root / lone.replace("(1).", "(2).")).mkdir()
    assert _check(root).rule_counts()[9][Status.GREEN] == 1

    (outcome,) = apply_cleanup(planned, root=root, backup_dir=tmp_path / "backup")

    assert outcome.status == "done"
    assert plain.read_bytes() == expected
    assert (root / lone).read_bytes() == b"lone"


def test_giving_the_kept_copy_a_year_like_plain_name_does_not_create_nesting(
    root: Path, tmp_path: Path
) -> None:
    """The cleanup's own rename cannot turn a lone year into a late parent group."""
    name = "Budget (2019).md"
    plain, _, kept = _ladder(root, name, _growing(3))
    plain.unlink()
    expected = kept.read_bytes()
    lone = root / "Budget (2020).md"
    lone.write_bytes(b"lone")
    planned = plan_cleanup(_check(root, _accept(root, name)), skip_flagged=False)

    (outcome,) = apply_cleanup(planned, root=root, backup_dir=tmp_path / "backup")

    assert outcome.status == "done"
    assert plain.read_bytes() == expected
    assert lone.read_bytes() == b"lone"


def test_copy_added_during_the_backups_skips_its_group_before_any_move(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The folder is listed after the backups, so a copy that arrives meanwhile counts."""
    paths = _ladder(root, "x.md", _growing(3))
    _ladder(root, "y.md", _growing(2))
    planned = plan_cleanup(_check(root), skip_flagged=True)
    newer = root / "x (3).md"
    real_copy = cleanup._copy_backup

    def copy_then_add_a_copy(src: Path, dst: Path) -> None:
        """Copy for real; after the last backup, let a newer copy arrive.

        Args:
            src: File to copy.
            dst: Where the copy goes.
        """
        real_copy(src, dst)
        if src == paths[0]:  # the plain file is the last one backed up
            newer.write_text("a newer copy", encoding="utf-8")

    monkeypatch.setattr(cleanup, "_copy_backup", copy_then_add_a_copy)

    outcomes = apply_cleanup(planned, root=root, backup_dir=tmp_path / "backup")

    assert [o.status for o in outcomes] == ["skipped", "done"]
    assert outcomes[0].detail == "x (3).md appeared after the check; nothing moved"
    assert all(p.exists() for p in [*paths, newer])


@pytest.mark.parametrize("changed", ["x (1).md", "x (2).md"])
def test_a_change_during_the_backup_journal_flush_skips_the_group(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, changed: str
) -> None:
    """An edit to the kept copy or a new copy during the last flush must precede the recheck.

    Args:
        root: Source folder.
        tmp_path: Parent of the backup.
        monkeypatch: Wraps the real journal append.
        changed: Existing kept copy or new copy that the simulated sync client writes.
    """
    plain, kept = _ladder(root, "x.md", _growing(2))
    original = plain.read_bytes()
    planned = plan_cleanup(_check(root), skip_flagged=False)
    backup = tmp_path / "backup"
    _after_journal(monkeypatch, "backup", lambda: (root / changed).write_bytes(b"incoming"))
    (outcome,) = apply_cleanup(planned, root=root, backup_dir=backup)

    assert outcome.status == "skipped"
    assert changed in outcome.detail
    assert plain.read_bytes() == original
    assert kept.exists()
    assert (root / changed).read_bytes() == b"incoming"
    assert [row["action"] for row in _journal(backup)] == ["backup", "backup"]


@pytest.mark.parametrize("decision", ["ordinary", "keep-all"])
@pytest.mark.parametrize("change", ["missing", "changed"])
def test_damaged_snapshot_after_journal_flush_skips_only_its_group(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, decision: str, change: str
) -> None:
    """Keep the live group and the original backup records even if a snapshot is lost.

    Args:
        root: Source with a second group to clean.
        tmp_path: Parent of the backup.
        monkeypatch: Changes a snapshot after the real journal flush.
        decision: Move older originals or rename the copies in place.
        change: Remove the plain snapshot or edit the kept one without changing size or time.
    """
    plain, kept = _ladder(root, "x.md", _growing(2))
    before = {p: p.read_bytes() for p in (plain, kept)}
    _ladder(root, "y.md", _growing(2))
    report = _check(root)
    if decision == "keep-all":
        review = Review(fingerprint(report.groups[0].contents), keep_all=True)
        report = _check(root, {"x.md": review})
        assert report.groups[0].keep_all
    planned = plan_cleanup(report, skip_flagged=False)
    backup = tmp_path / "backup"
    snapshot = backup / "files" / (plain if change == "missing" else kept).name

    def damage() -> None:
        """Change only the snapshot, leaving the reviewed bytes in the source."""
        if change == "missing":
            snapshot.unlink()
        else:
            info = snapshot.stat()
            snapshot.write_bytes(b"!" * info.st_size)
            os.utime(snapshot, ns=(info.st_atime_ns, info.st_mtime_ns))
            assert snapshot.stat().st_mtime_ns == info.st_mtime_ns

    _after_journal(monkeypatch, "backup", damage)
    skipped, later = apply_cleanup(planned, root=root, backup_dir=backup)

    assert skipped.status == "skipped"
    assert f"backup of {snapshot.name}" in skipped.detail
    assert change in skipped.detail
    assert "nothing moved" in skipped.detail
    assert {p: p.read_bytes() for p in before} == before
    assert not (root / "x - 1.md").exists()
    assert not (backup / "originals" / plain.name).exists()
    assert later.status == "done"
    record = _manifest(backup)["groups"][0]
    assert (record["status"], record["detail"]) == ("skipped", skipped.detail)
    rows = [row for row in _journal(backup) if row["group"] == "x.md"]
    assert [row["action"] for row in rows] == ["backup", "backup"]
    assert rows == [{"group": "x.md", **a} for a in record["actions"]]
    assert {row["path"]: row["sha256"] for row in rows} == {str(p): _sha(p) for p in before}


@pytest.mark.parametrize("decision", ["ordinary", "keep-all"])
@pytest.mark.parametrize("grow", [False, True], ids=["unchanged", "growth"])
def test_snapshot_reads_after_journal_flush_precede_live_checks(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, decision: str, *, grow: bool
) -> None:
    """Read each valid snapshot once more and stop at the first extra byte.

    Args:
        root: Source folder.
        tmp_path: Parent of the backup.
        monkeypatch: Counts bytes returned by real snapshot reads after journaling.
        decision: Ordinary cleanup or reviewed separate names.
        grow: Extend the kept snapshot after opening it.
    """
    plain, kept = _ladder(root, "x.md", _growing(2))
    report = _check(root)
    if decision == "keep-all":
        review = Review(fingerprint(report.groups[0].contents), keep_all=True)
        report = _check(root, {"x.md": review})
    planned = plan_cleanup(report, skip_flagged=False)
    backup = tmp_path / "backup"
    expected = {p.name: p.stat().st_size for p in (plain, kept)}
    reads: dict[str, int] = {}
    real_open = fileops.open_regular_file

    def observe(path: Path) -> BinaryIO:
        """Count snapshot bytes and check that all reads precede live verification.

        Args:
            path: File opened after the journal flush.

        Returns:
            The real open file.
        """
        if path.parent == root:
            assert reads == expected
        handle = real_open(path)
        if path.parent != backup / "files":
            return handle
        if grow and path.name == kept.name:
            with path.open("ab") as writer:
                writer.write(b"more")
        read = handle.read

        def count(size: int = -1) -> bytes:
            """Count only bytes delivered to the verifier."""
            data = read(size)
            reads[path.name] = reads.get(path.name, 0) + len(data)
            return data

        monkeypatch.setattr(handle, "read", count)
        return handle

    _after_journal(
        monkeypatch, "backup", lambda: monkeypatch.setattr(fileops, "open_regular_file", observe)
    )
    (outcome,) = apply_cleanup(planned, root=root, backup_dir=backup)

    if grow:
        assert outcome.status == "skipped"
        assert reads[kept.name] == expected[kept.name] + 1
        assert plain.exists()
        assert kept.exists()
    else:
        assert outcome.status == "done"
        assert reads == expected
        assert not kept.exists()
        assert (root / "x - 1.md").exists() == (decision == "keep-all")


@pytest.mark.parametrize("decision", ["ordinary", "trust-from", "keep-all"])
def test_nesting_during_the_backup_journal_flush_skips_before_any_move(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, decision: str
) -> None:
    """Even a trusted match or a keep-all review cannot override late nesting.

    Args:
        root: Source folder.
        tmp_path: Parent of the backup and any trusted folder.
        monkeypatch: Adds the nested copy at the first journal flush.
        decision: How the group qualified for cleanup.
    """
    contents = _growing(2) if decision == "ordinary" else ["longer", "new"]
    plain, kept = _ladder(root, "x.md", contents)
    later = _ladder(root, "y.md", _growing(2))
    if decision == "trust-from":
        trusted = tmp_path / "trusted"
        _ladder(trusted, "x.md", ["new"])
        report = check_folder(scan_folder(root), trust_from=trusted)
        assert report.groups[0].trusted_path == trusted / "x.md"
    else:
        report = _check(root)
    if decision == "keep-all":
        review = Review(fingerprint(report.groups[0].contents), keep_all=True)
        report = _check(root, {"x.md": review})
        assert report.groups[0].keep_all
    planned = plan_cleanup(report, skip_flagged=False)
    nested = root / "x (1) (1).md"
    _after_journal(monkeypatch, "backup", lambda: nested.write_bytes(b"incoming"))
    backup = tmp_path / "backup"

    skipped, done = apply_cleanup(planned, root=root, backup_dir=backup)

    assert skipped.status == "skipped"
    assert [a["action"] for a in skipped.actions] == ["backup", "backup"]
    assert [p.read_bytes() for p in (plain, kept)] == [s.encode() for s in contents]
    assert nested.read_bytes() == b"incoming"
    assert done.status == "done"
    assert not later[1].exists()


@pytest.mark.parametrize("when", ["before backup", "journal flush", "last listing"])
def test_link_to_matching_group_skips_before_first_move(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, when: str
) -> None:
    """Identical files and times in another tree cannot authorize a move there.

    Args:
        root: Source containing the reviewed group.
        tmp_path: Also holds the second tree and the backup.
        monkeypatch: Redirects the folder during cleanup.
        when: Replace the group folder during the flush or an ancestor on either side.
    """
    folder = root / "notes"
    sub = Path(".") if when == "journal flush" else Path("sub")
    paths = _ladder(folder / sub, "a.md", _growing(2))
    expected = {p.name: p.read_bytes() for p in paths}
    _ladder(root / "z", "later.md", _growing(2))
    planned = plan_cleanup(_check(root), skip_flagged=False)
    backup = tmp_path / "backup"
    other = tmp_path / "other"
    _ladder(other / sub, "a.md", _growing(2))
    saved = tmp_path / "saved"

    def redirect() -> None:
        """Substitute a second tree with matching bytes and times."""
        folder.rename(saved)
        make_folder_link(folder, other)

    if when == "before backup":
        redirect()
    elif when == "last listing":
        before_first_call(monkeypatch, cleanup, "_other_group_files", redirect)
    else:
        _after_journal(monkeypatch, "backup", redirect)

    outcome, later = apply_cleanup(planned, root=root, backup_dir=backup)

    assert outcome.status == "skipped"
    assert "link" in outcome.detail
    assert later.status == "done"
    for tree in (saved, other):
        assert {p.name: p.read_bytes() for p in (tree / sub).iterdir()} == expected
    if when == "before backup":
        assert not outcome.actions
        assert not (backup / "files" / folder.name).exists()
    else:
        rows = [row for row in _journal(backup) if row["group"] == outcome.group]
        assert [row["action"] for row in rows] == ["backup", "backup"]


@pytest.mark.parametrize("tree", ["files", "originals"])
@pytest.mark.parametrize("when", ["before backup", "journal flush", "at file name"])
def test_link_in_recovery_tree_skips_before_first_move(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tree: str, when: str
) -> None:
    """A link in either recovery path must be caught before moving even the first copy.

    Args:
        root: Source with two older originals.
        tmp_path: Also holds the backup and the link target.
        monkeypatch: Substitutes the recovery path.
        tree: Snapshots or retained originals.
        when: Link an ancestor before or after backup, or take the plain file's recovery name.
    """
    paths = _ladder(root / "sub", "a.md", _growing(3))
    expected = {p: p.read_bytes() for p in paths}
    planned = plan_cleanup(_check(root), skip_flagged=False)
    backup, other = tmp_path / "backup", tmp_path / "other"
    other.mkdir()
    link = backup / tree
    if when == "at file name":
        link = link / "sub" / "a.md"

    def redirect() -> None:
        """Replace an existing recovery tree or take its name before creation."""
        if link.exists():
            link.rename(tmp_path / "saved")
        if when == "journal flush":
            (other / "sub").mkdir()
        make_folder_link(link, other)

    if when == "before backup":
        before_first_call(monkeypatch, cleanup, "_clean_group", redirect)
    else:
        _after_journal(monkeypatch, "backup", redirect)

    (outcome,) = apply_cleanup(planned, root=root, backup_dir=backup)

    assert outcome.status == "skipped"
    assert str(link) in outcome.detail
    assert {p: p.read_bytes() for p in paths} == expected
    target = other / "sub" if when == "journal flush" else other
    assert not list(target.iterdir())
    if when == "before backup":
        assert not outcome.actions
    else:
        assert [row["action"] for row in _journal(backup)] == ["backup"] * 3


@pytest.mark.parametrize("tree", ["source", "files", "originals"])
@pytest.mark.parametrize("when", ["move", "before rename", "rename"])
def test_link_after_source_change_stops_with_exact_records(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tree: str, when: str
) -> None:
    """A matching replacement after a move or rename must not pass verification.

    Args:
        root: Source containing the group and another that must remain untouched.
        tmp_path: Also holds the backup and both versions of the redirected tree.
        monkeypatch: Redirects the chosen tree after at least one move.
        tree: Source, snapshots or retained originals.
        when: After the first move, during the kept copy search or after the rename.
    """
    folder = root / "notes"
    contents = _growing(3)
    plain, first, kept = _ladder(folder, "a.md", contents)
    later = _ladder(root / "z", "later.md", _growing(2))
    planned = plan_cleanup(_check(root), skip_flagged=False)
    backup, saved, other = tmp_path / "backup", tmp_path / "saved", tmp_path / "other"
    link = folder if tree == "source" else backup / tree / folder.name

    def redirect() -> None:
        """Leave the same names, contents and times reachable via a link."""
        link.rename(saved)
        shutil.copytree(saved, other)
        make_folder_link(link, other)

    if when == "move":
        _after_journal(monkeypatch, "move", redirect)
    elif when == "before rename":
        before_first_call(monkeypatch, cleanup, "_find_by_hash", redirect)
    else:
        flush = fileops.fsync_folder

        def flush_then_redirect(path: Path) -> None:
            """Switch trees during the final directory flush."""
            flush(path)
            if path == folder and not kept.exists():
                redirect()

        monkeypatch.setattr(fileops, "fsync_folder", flush_then_redirect)
    (outcome,) = apply_cleanup(planned, root=root, backup_dir=backup)

    assert outcome.status == "stopped"
    assert str(link) in outcome.detail
    assert all(p.exists() for p in later)
    assert {p.name: p.read_bytes() for p in saved.iterdir()} == {
        p.name: p.read_bytes() for p in other.iterdir()
    }
    originals = backup / "originals" / folder.name
    assert (originals / first.name).read_bytes() == contents[1].encode()
    assert not first.exists()
    assert kept.exists() == (when != "rename")
    old_plain = plain if when == "move" else originals / plain.name
    assert old_plain.read_bytes() == contents[0].encode()
    assert (plain if when == "rename" else kept).read_bytes() == contents[2].encode()
    (record,) = _manifest(backup)["groups"]
    assert record["status"] == "stopped"
    assert record["actions"] == outcome.actions
    actions = ["backup"] * 3 + ["move"]
    if when != "move":
        actions.append("move")
    if when == "rename":
        actions.append("rename")
    assert [row["action"] for row in outcome.actions] == actions
    assert _journal(backup) == [{"group": "notes/a.md", **row} for row in outcome.actions]


@pytest.mark.parametrize("when", ["after backup", "after move"])
def test_redirected_backup_cannot_receive_records(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, when: str
) -> None:
    """Keep the plan and journal in the reserved folder even when recording must stop.

    Args:
        root: Source with a single group.
        tmp_path: Parent of the backup and replacement.
        monkeypatch: Redirects the backup during cleanup.
        when: After the initial journal flush or before recording the move.
    """
    plain, kept = _ladder(root, "a.md", _growing(2))
    planned = plan_cleanup(_check(root), skip_flagged=False)
    backup, saved, other = tmp_path / "backup", tmp_path / "saved", tmp_path / "other"
    other.mkdir()

    def redirect() -> None:
        """Replace the run folder before the next record write."""
        backup.rename(saved)
        make_folder_link(backup, other)

    if when == "after backup":
        _after_journal(monkeypatch, "backup", redirect)
    else:
        _after_moving(monkeypatch, plain, redirect)

    with pytest.raises(CleanupStoppedError, match="link") as stopped:
        apply_cleanup(planned, root=root, backup_dir=backup)

    (outcome,) = stopped.value.outcomes
    assert outcome.status == ("skipped" if when == "after backup" else "stopped")
    assert not list(other.iterdir())
    assert not _manifest(saved)["groups"]
    assert [row["action"] for row in _journal(saved)] == ["backup", "backup"]
    assert kept.exists()
    assert plain.exists() == (when == "after backup")
    if when == "after move":
        assert outcome.actions[-1]["action"] == "move"
        assert (saved / "originals" / plain.name).read_bytes() == (
            saved / "files" / plain.name
        ).read_bytes()


@pytest.mark.parametrize("when", ["before move", "after move"])
def test_directory_link_arriving_during_cleanup_counts_as_an_extra_name(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, when: str
) -> None:
    """A directory junction or symlink holds the name even when its target exists."""
    first, kept = _copies_without_plain_file(root, "x.md")
    planned = plan_cleanup(_check(root, _accept(root, "x.md")), skip_flagged=False)
    target = tmp_path / "other"
    target.mkdir()
    (target / "note").write_bytes(b"untouched")
    if when == "before move":
        link = root / "x.md"
        before_first_call(
            monkeypatch, cleanup, "_copy_backup", lambda: make_folder_link(link, target)
        )
    else:
        link = root / "x (3).md"
        _after_moving(monkeypatch, first, lambda: make_folder_link(link, target))

    (outcome,) = apply_cleanup(planned, root=root, backup_dir=tmp_path / "backup")

    assert outcome.status == ("skipped" if when == "before move" else "stopped")
    assert link.name in outcome.detail
    assert link.samefile(target)
    assert (target / "note").read_bytes() == b"untouched"
    if when == "before move":
        assert first.read_bytes() == b"x1"
        assert kept.read_bytes() == b"x22"


@pytest.mark.parametrize("when", ["before move", "after rename"])
def test_two_names_of_one_file_are_not_a_case_change(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, when: str
) -> None:
    """Case folding and file identity cannot hide two hard links in one listing."""
    plain, kept = _ladder(root, "ss.md", _growing(2))
    planned = plan_cleanup(_check(root), skip_flagged=False)
    alias = root / "ß.md"
    if alias.exists():
        pytest.skip("this volume treats the two spellings as one name")
    if when == "before move":
        alias.hardlink_to(plain)
    else:
        _after_moving(monkeypatch, kept, lambda: alias.hardlink_to(plain))

    (outcome,) = apply_cleanup(planned, root=root, backup_dir=tmp_path / "backup")

    assert outcome.status == ("skipped" if when == "before move" else "stopped")
    assert alias.name in outcome.detail
    assert alias.samefile(plain)
    assert kept.exists() == (when == "before move")


def test_folder_named_like_a_copy_does_not_count_as_a_new_file(root: Path, tmp_path: Path) -> None:
    """Only files count, as in the scan: a folder `x (2).md` neither skips nor stops the group."""
    _ladder(root, "x.md", _growing(2))
    planned = plan_cleanup(_check(root), skip_flagged=True)
    (root / "x (2).md").mkdir()

    (outcome,) = apply_cleanup(planned, root=root, backup_dir=tmp_path / "backup")

    assert outcome.status == "done"
    assert sorted(p.name for p in root.iterdir()) == ["x (2).md", "x.md"]


@pytest.mark.parametrize(
    ("plain", "kept_name", "given_name", "count"),
    [
        ("a.md", "A (2).md", "A.md", 3),
        ("x.md", "x (1).md", "X.md", 2),
    ],
    ids=["accepted group of mixed spellings", "clear group"],
)
def test_kept_copy_given_the_plain_name_in_other_capitals_is_not_a_new_file(
    root: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    plain: str,
    kept_name: str,
    given_name: str,
    count: int,
) -> None:
    """A client that gives the kept copy the plain name in other capitals leaves one file."""
    _skip_unless_names_ignore_case(tmp_path)
    paths = _ladder(root, plain, _growing(count))
    if kept_name != paths[-1].name:  # a different spelling of the same file name
        os.rename(paths[-1], root / kept_name)
    kept_sha = _sha(root / kept_name)
    # The spellings of the first group differ, which the acceptance covers; the second is clear.
    planned = plan_cleanup(_check(root, _accept(root, plain)), skip_flagged=False)
    _after_moving(
        monkeypatch, root / plain, lambda: os.rename(root / kept_name, root / given_name)
    )

    (outcome,) = apply_cleanup(planned, root=root, backup_dir=tmp_path / "backup")

    assert outcome.status == "done"
    assert [p.name for p in root.iterdir()] == [given_name]
    assert _sha(root / plain) == kept_sha
    assert outcome.actions[-1]["action"] == "renamed by sync client"


def test_copy_whose_capitals_changed_after_the_check_is_not_a_new_file(
    root: Path, tmp_path: Path
) -> None:
    """A client that changes only the capitals of a recorded copy's name leaves no new file."""
    _skip_unless_names_ignore_case(tmp_path)
    _plain, first = _ladder(root, "x.md", _growing(2))
    planned = plan_cleanup(_check(root), skip_flagged=True)
    os.rename(first, root / "X (1).md")

    (outcome,) = apply_cleanup(planned, root=root, backup_dir=tmp_path / "backup")

    assert outcome.status == "done"
    assert [p.name for p in root.iterdir()] == ["x.md"]


def test_file_that_differs_only_in_capitals_is_a_new_file_where_names_are_case_sensitive(
    root: Path, tmp_path: Path
) -> None:
    """Where `X.md` and `x.md` are two files, the new one counts, so the group is skipped."""
    if not _names_are_case_sensitive(tmp_path):
        pytest.skip("needs a file system that tells `X.md` from `x.md`, as Linux does")
    paths = _ladder(root, "x.md", _growing(2))
    planned = plan_cleanup(_check(root), skip_flagged=True)
    (root / "X.md").write_text("another file", encoding="utf-8")

    (outcome,) = apply_cleanup(planned, root=root, backup_dir=tmp_path / "backup")

    assert outcome.status == "skipped"
    assert outcome.detail == "X.md appeared after the check; nothing moved"
    assert all(p.exists() for p in paths)


@pytest.mark.parametrize(
    ("error", "status"),
    [(None, "done"), (PermissionError, "skipped")],
    ids=["a name that is gone is not counted", "a name that cannot be looked at skips the group"],
)
def test_name_that_cannot_be_looked_at_after_the_listing(
    root: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    error: type[OSError] | None,
    status: str,
) -> None:
    """Only "missing" means that a listed name is gone; another error is not read as "no file"."""
    paths = _ladder(root, "x.md", _growing(2))
    planned = plan_cleanup(_check(root), skip_flagged=True)
    _list_a_name_that_is_not_there(monkeypatch, root, "x (2).md", error)

    (outcome,) = apply_cleanup(planned, root=root, backup_dir=tmp_path / "backup")
    monkeypatch.undo()

    assert outcome.status == status
    if error is None:
        assert [p.name for p in root.iterdir()] == ["x.md"]
    else:
        assert "PermissionError" in outcome.detail
        assert all(p.exists() for p in paths)


@pytest.mark.parametrize("name", ["x (3).md", "x.md"])
def test_link_whose_target_is_gone_is_a_new_file_when_it_appears_during_the_backups(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    """A link named like the group counts as a file, though what it points to is missing.

    Otherwise it would pass the last look before the first move and the group would be cleaned
    and stopped at the rename, or left with the link beside the kept copy and reported as done.
    """
    copies = _copies_without_plain_file(root, "x.md")
    planned = plan_cleanup(_check(root, _accept(root, "x.md")), skip_flagged=False)
    real_copy2 = cleanup._copy_backup
    linked: list[bool] = []

    def copy_then_link(src: Path, dst: Path) -> None:
        """Back up for real, and let a link appear after the first backup.

        Args:
            src: The file to copy.
            dst: The backup.
        """
        real_copy2(src, dst)
        if not linked:
            linked.append(True)
            make_dangling_link(root / name, tmp_path)

    monkeypatch.setattr(cleanup, "_copy_backup", copy_then_link)

    (outcome,) = apply_cleanup(planned, root=root, backup_dir=tmp_path / "backup")

    assert linked
    assert outcome.status == "skipped"
    assert outcome.detail == f"{name} appeared after the check; nothing moved"
    assert [p.read_text(encoding="utf-8") for p in copies] == ["x1", "x22"]


@pytest.mark.parametrize(
    ("failing", "status", "remaining"),
    [
        ("before", "skipped", ["x (1).md", "x.md"]),
        ("after move", "stopped", ["x (1).md"]),
        ("after rename", "stopped", ["x.md"]),
    ],
    ids=["before the first move", "before the kept rename", "after the kept rename"],
)
def test_folder_that_cannot_be_listed_skips_or_stops_its_group(
    root: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failing: str,
    status: str,
    remaining: list[str],
) -> None:
    """A file-system error while the folder is listed is handled like any other problem."""
    plain, kept = _ladder(root, "x.md", _growing(2))
    planned = plan_cleanup(_check(root), skip_flagged=True)
    start_failing = _fail_listing_of(monkeypatch, root)
    if failing == "before":
        start_failing()
    else:
        _after_moving(monkeypatch, plain if failing == "after move" else kept, start_failing)

    (outcome,) = apply_cleanup(planned, root=root, backup_dir=tmp_path / "backup")
    monkeypatch.undo()  # `Path.iterdir` lists through `os.listdir` on Python 3.12

    assert outcome.status == status
    assert "PermissionError" in outcome.detail
    assert sorted(p.name for p in root.iterdir()) == remaining


@pytest.mark.parametrize("failure", [errno.EACCES, errno.EXDEV, errno.ENOSYS])
@pytest.mark.parametrize(
    ("failing", "statuses", "remaining"),
    [
        ("a (1).md", ["skipped", "done"], ["a (1).md", "a (2).md", "a.md"]),
        ("a.md", ["stopped"], ["a (2).md", "a.md"]),
    ],
    ids=["first move fails, so nothing is moved", "second move fails, so one is"],
)
def test_a_failing_move_stops_the_run_only_once_something_is_moved(
    root: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failing: str,
    failure: int,
    statuses: list[str],
    remaining: list[str],
) -> None:
    """Before its first move a group is only skipped; after it, the run stops."""
    _ladder(root, "a.md", _growing(3))
    _ladder(root, "b.md", _growing(2))
    planned = plan_cleanup(_check(root), skip_flagged=False)
    rename = cleanup.rename_without_replacing

    def fail_one_move(source: Path, target: Path) -> None:
        """Fail the selected move and run the others for real."""
        if source.name == failing:
            raise OSError(failure, os.strerror(failure), str(source))
        rename(source, target)

    monkeypatch.setattr(cleanup, "rename_without_replacing", fail_one_move)

    outcomes = apply_cleanup(planned, root=root, backup_dir=tmp_path / "backup")

    assert [o.status for o in outcomes] == statuses
    reason = "same filesystem" if failure == errno.EXDEV else os.strerror(failure)
    assert reason in outcomes[0].detail
    assert sorted(p.name for p in root.glob("a*.md")) == remaining
    assert not (tmp_path / "backup" / "originals" / failing).exists()
    if outcomes[0].status == "skipped":
        records = [row for row in _journal(tmp_path / "backup") if row["group"] == "a.md"]
        assert [row["action"] for row in records] == ["backup"] * 3
    assert [a["action"] for a in outcomes[0].actions].count("backup") == 3


@windows_only
def test_read_only_copy_skips_group_untouched(root: Path, tmp_path: Path) -> None:
    """On Windows, a read-only copy to move skips its group before anything changes."""
    locked = _ladder(root, "a.md", _growing(3))
    _ladder(root, "b.md", _growing(2))
    planned = plan_cleanup(_check(root), skip_flagged=False)
    os.chmod(locked[0], stat.S_IREAD)
    try:
        outcomes = apply_cleanup(planned, root=root, backup_dir=tmp_path / "backup")
    finally:
        os.chmod(locked[0], stat.S_IREAD | stat.S_IWRITE)

    assert [o.status for o in outcomes] == ["skipped", "done"]
    assert "read-only" in outcomes[0].detail
    assert all(p.exists() for p in locked)


@windows_only
def test_read_only_kept_copy_skips_group_untouched(root: Path, tmp_path: Path) -> None:
    """On Windows, the kept copy is checked too: a read-only one skips its group."""
    locked = _ladder(root, "a.md", _growing(3))
    _ladder(root, "b.md", _growing(2))
    planned = plan_cleanup(_check(root), skip_flagged=False)
    backup = tmp_path / "backup"
    os.chmod(locked[-1], stat.S_IREAD)
    try:
        outcomes = apply_cleanup(planned, root=root, backup_dir=backup)
    finally:
        os.chmod(locked[-1], stat.S_IREAD | stat.S_IWRITE)

    assert [o.status for o in outcomes] == ["skipped", "done"]
    assert "read-only" in outcomes[0].detail
    assert all(p.exists() for p in locked)
    assert not (backup / "files" / "a.md").exists()


@windows_only
@pytest.mark.parametrize("held", [0, -1], ids=["copy to move", "kept copy"])
def test_file_held_open_by_another_program_skips_group_untouched(
    root: Path, tmp_path: Path, held: int
) -> None:
    """On Windows, a file held open without delete sharing skips its group before any backup."""
    locked = _ladder(root, "a.md", _growing(3))
    _ladder(root, "b.md", _growing(2))
    planned = plan_cleanup(_check(root), skip_flagged=False)
    backup = tmp_path / "backup"

    with locked[held].open("rb"):  # Python's `open` does not share delete access
        outcomes = apply_cleanup(planned, root=root, backup_dir=backup)

    assert [o.status for o in outcomes] == ["skipped", "done"]
    assert "in use by another program" in outcomes[0].detail
    assert all(p.exists() for p in locked)
    assert not (backup / "files" / "a.md").exists()
    # Once the file is released, the same group is cleaned.
    retry = plan_cleanup(_check(root), skip_flagged=False)
    (again,) = apply_cleanup(retry, root=root, backup_dir=tmp_path / "backup2")
    assert again.status == "done"
    assert [p.name for p in root.glob("a*.md")] == ["a.md"]


@posix_permissions
def test_read_only_files_in_a_writable_folder_are_cleaned(root: Path, tmp_path: Path) -> None:
    """Moving and renaming need write permission on the folder, not on the files."""
    paths = _ladder(root, "a.md", _growing(3))
    kept_sha = _sha(paths[-1])
    planned = plan_cleanup(_check(root), skip_flagged=False)
    for path in paths:
        os.chmod(path, stat.S_IREAD)

    (outcome,) = apply_cleanup(planned, root=root, backup_dir=tmp_path / "backup")

    assert outcome.status == "done"
    assert [p.name for p in root.iterdir()] == ["a.md"]
    assert _sha(root / "a.md") == kept_sha


@posix_permissions
def test_read_only_folder_skips_its_group_before_any_backup(root: Path, tmp_path: Path) -> None:
    """A folder without write permission skips its group, writable files or not."""
    locked = _ladder(root / "locked", "a.md", _growing(2))
    _ladder(root / "open", "b.md", _growing(2))
    planned = plan_cleanup(_check(root), skip_flagged=False)
    backup = tmp_path / "backup"
    os.chmod(root / "locked", stat.S_IRUSR | stat.S_IXUSR)
    try:
        outcomes = apply_cleanup(planned, root=root, backup_dir=backup)
    finally:
        os.chmod(root / "locked", stat.S_IRWXU)

    assert [o.status for o in outcomes] == ["skipped", "done"]
    assert "not writable" in outcomes[0].detail
    assert all(p.exists() for p in locked)
    assert not (backup / "files" / "locked").exists()


def test_apply_accepts_kept_copy_renamed_by_sync_client(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If the sync client gives the kept copy the plain name itself, the hash confirms it."""
    plain, _first, kept = _ladder(root, "a.md", _growing(3))
    kept_sha = _sha(kept)
    planned = plan_cleanup(_check(root), skip_flagged=False)
    _after_moving(monkeypatch, plain, lambda: kept.rename(plain))

    (outcome,) = apply_cleanup(planned, root=root, backup_dir=tmp_path / "backup")

    assert outcome.status == "done"
    assert _sha(plain) == kept_sha
    assert outcome.actions[-1]["action"] == "renamed by sync client"


def test_rename_race_with_sync_client_counts_as_done(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If the sync client renames the kept copy while the tool renames it, the group is done."""
    plain, _first, kept = _ladder(root, "a.md", _growing(3))
    _ladder(root, "b.md", _growing(2))
    kept_sha = _sha(kept)
    planned = plan_cleanup(_check(root), skip_flagged=False)
    rename = cleanup.rename_without_replacing

    def client_wins_the_race(src: Path, dst: Path) -> None:
        """Let the client move the kept copy first, so the real rename fails."""
        if src == kept:
            src.rename(dst)
        rename(src, dst)

    monkeypatch.setattr(cleanup, "rename_without_replacing", client_wins_the_race)

    outcomes = apply_cleanup(planned, root=root, backup_dir=tmp_path / "backup")

    assert outcomes[0].status == "done"
    assert len(outcomes) == 2
    assert _sha(plain) == kept_sha


@pytest.mark.parametrize("expected", ["x (1).md", "x.md"])
def test_search_uses_known_names_before_parsing_other_numbers(
    root: Path, monkeypatch: pytest.MonkeyPatch, expected: str
) -> None:
    """Prefer the kept name, then the plain name, even if another number also matches."""
    plain, kept = _ladder(root, "x.md", ["same\n", "same\n"])
    (planned,) = plan_cleanup(_check(root), skip_flagged=False).selected
    digest = _sha(kept)
    (root / "x (2).md").write_bytes(kept.read_bytes())
    if expected == plain.name:
        kept.unlink()
    parse_numbers = Mock(wraps=cleanup._copy_names)
    monkeypatch.setattr(cleanup, "_copy_names", parse_numbers)

    assert cleanup._find_by_hash(planned, digest) == root / expected
    parse_numbers.assert_not_called()


def test_apply_finds_renumbered_kept_copy_by_hash(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If the sync client renumbers the kept copy into a freed slot, it is found by hash."""
    plain, first, kept = _ladder(root, "a.md", _growing(3))
    hashes = {p.name: _sha(p) for p in (plain, first, kept)}
    planned = plan_cleanup(_check(root), skip_flagged=False)
    _after_journal(monkeypatch, "move", lambda: kept.rename(first))
    backup = tmp_path / "backup"

    (outcome,) = apply_cleanup(planned, root=root, backup_dir=backup)

    assert outcome.status == "done"
    assert sorted(p.name for p in root.iterdir()) == ["a.md"]
    assert _sha(plain) == hashes[kept.name]
    assert {p.name: _sha(p) for p in (backup / "files").iterdir()} == hashes
    assert {p.name: _sha(p) for p in (backup / "originals").iterdir()} == {
        p.name: hashes[p.name] for p in (plain, first)
    }
    assert outcome.actions[-1] == {
        "action": "rename",
        "from": str(first),
        "to": str(plain),
        "sha256": hashes[kept.name],
    }
    assert _manifest(backup)["groups"][0]["actions"] == outcome.actions
    assert _journal(backup) == [{"group": "a.md", **a} for a in outcome.actions]


@pytest.mark.parametrize("error", [FileNotFoundError, PermissionError])
def test_search_skips_a_candidate_that_fails_while_it_is_read(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: type[OSError]
) -> None:
    """An `OSError` on one candidate means "not here"; the next candidate still holds the copy."""
    plain, _first, kept = _ladder(root, "a.md", _growing(3))
    kept_sha = _sha(kept)
    planned = plan_cleanup(_check(root), skip_flagged=False)
    real_open = fileops.open_regular_file

    def open_after_the_client_moved_the_file(path: Path) -> BinaryIO:
        """Move the kept copy during the search, then fail to open its old name.

        Args:
            path: Candidate the search is about to read.

        Returns:
            BinaryIO: The open file for any other candidate.

        Raises:
            OSError: When the kept copy's old path is opened.
        """
        if path == kept:
            kept.rename(plain)
            raise error(f"{path} is gone")
        return real_open(path)

    _after_moving(
        monkeypatch,
        plain,
        lambda: monkeypatch.setattr(
            fileops, "open_regular_file", open_after_the_client_moved_the_file
        ),
    )

    (outcome,) = apply_cleanup(planned, root=root, backup_dir=tmp_path / "backup")

    assert outcome.status == "done"
    assert sorted(p.name for p in root.iterdir()) == ["a.md"]
    assert _sha(plain) == kept_sha
    assert outcome.actions[-1]["action"] == "renamed by sync client"


def test_cleanup_stops_before_renaming_a_renumbered_copy_with_a_new_hard_link(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The actual source found by hash must still have only one name."""
    plain, kept = _ladder(root, "a.md", _growing(2))
    planned = plan_cleanup(_check(root), skip_flagged=False)
    renumbered = root / "a (3).md"
    alias = tmp_path / "outside"
    backup = tmp_path / "backup"

    def renumber_and_link() -> None:
        """Change the kept copy's names after the original moves."""
        kept.rename(renumbered)
        make_hard_link(alias, renumbered)

    _after_moving(monkeypatch, plain, renumber_and_link)
    (outcome,) = apply_cleanup(planned, root=root, backup_dir=backup)

    assert outcome.status == "stopped"
    assert "hard link" in outcome.detail
    assert not plain.exists()
    assert renumbered.samefile(alias)
    assert alias.read_bytes() == (backup / "files" / kept.name).read_bytes()
    assert [row["action"] for row in _journal(backup)] == ["backup", "backup", "move"]


def test_group_stops_when_no_candidate_holds_the_kept_copy(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The group stops with "no longer found" only when no candidate holds the kept copy."""
    plain, _first, kept = _ladder(root, "a.md", _growing(3))
    planned = plan_cleanup(_check(root), skip_flagged=False)
    _after_moving(monkeypatch, plain, lambda: os.remove(kept))

    (outcome,) = apply_cleanup(planned, root=root, backup_dir=tmp_path / "backup")

    assert outcome.status == "stopped"
    assert outcome.detail == "the kept copy is no longer found"


@pytest.mark.parametrize("new_name", ["x (1).md", "X (1).md"])
def test_kept_copy_renumbered_into_a_missing_slot_is_found(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, new_name: str
) -> None:
    """A ladder with a gap: the sync client moves (2) into the free slot (1) and is still found."""
    _plain, _first, kept = _ladder(root, "x.md", _growing(3))
    (root / "x (1).md").unlink()
    kept_sha = _sha(kept)
    planned = plan_cleanup(_check(root, _accept(root, "x.md")), skip_flagged=False)
    _after_moving(monkeypatch, root / "x.md", lambda: os.rename(kept, root / new_name))

    (outcome,) = apply_cleanup(planned, root=root, backup_dir=tmp_path / "backup")

    assert outcome.status == "done"
    assert [p.name for p in root.iterdir()] == ["x.md"]
    assert _sha(root / "x.md") == kept_sha
    assert outcome.actions[-1]["action"] == "rename"
    assert outcome.actions[-1]["from"] == str(root / new_name)


def test_search_never_renames_another_file(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Other copy numbers with other content, and other groups' files, are never renamed."""
    _ladder(root, "x.md", _growing(3, "x"))
    (root / "x (1).md").unlink()
    planned = plan_cleanup(_check(root, _accept(root, "x.md")), skip_flagged=False)
    kept_content = (root / "x (2).md").read_text(encoding="utf-8")

    def lose_the_kept_copy_and_add_strangers() -> None:
        """Remove the kept copy; leave a copy with other content and another group's file."""
        os.remove(root / "x (2).md")
        (root / "x (7).md").write_text("some other file", encoding="utf-8")
        (root / "y (1).md").write_text(kept_content, encoding="utf-8")

    _after_moving(monkeypatch, root / "x.md", lose_the_kept_copy_and_add_strangers)

    (outcome,) = apply_cleanup(planned, root=root, backup_dir=tmp_path / "backup")

    assert outcome.status == "stopped"
    assert outcome.detail == "the kept copy is no longer found"
    assert sorted(p.name for p in root.iterdir()) == ["x (7).md", "y (1).md"]
    assert (root / "x (7).md").read_text(encoding="utf-8") == "some other file"


def test_search_checks_the_kept_copys_own_name_before_other_numbers(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With the same content under two names, the kept copy's own name is the one renamed.

    The other name arrived during the cleanup, so it ends the group as stopped.
    """
    _plain, _first, kept = _ladder(root, "x.md", _growing(3))
    (root / "x (1).md").unlink()
    planned = plan_cleanup(_check(root, _accept(root, "x.md")), skip_flagged=False)
    kept_content = kept.read_text(encoding="utf-8")

    def add_another_file_with_the_same_content() -> None:
        """Let a sync client leave a copy of the kept content in the free slot."""
        (root / "x (1).md").write_text(kept_content, encoding="utf-8", newline="")

    _after_moving(monkeypatch, root / "x.md", add_another_file_with_the_same_content)

    (outcome,) = apply_cleanup(planned, root=root, backup_dir=tmp_path / "backup")

    assert outcome.status == "stopped"
    assert "x (1).md" in outcome.detail
    assert sorted(p.name for p in root.iterdir()) == ["x (1).md", "x.md"]
    assert (root / "x.md").read_text(encoding="utf-8") == kept_content


def test_apply_stops_when_a_path_now_holds_another_file(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A file that no longer matches the check right before its move stops the run."""
    plain, first, kept = _ladder(root, "a.md", _growing(3))
    _ladder(root, "b.md", _growing(2))
    kept_sha = _sha(kept)
    planned = plan_cleanup(_check(root), skip_flagged=False)
    _after_moving(
        monkeypatch, first, lambda: plain.write_text("some other file now", encoding="utf-8")
    )

    outcomes = apply_cleanup(planned, root=root, backup_dir=tmp_path / "backup")

    assert [o.status for o in outcomes] == ["stopped"]
    assert plain.read_text(encoding="utf-8") == "some other file now"
    assert _sha(kept) == kept_sha
    assert (root / "b (1).md").exists()
    manifest = json.loads((tmp_path / "backup" / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["groups"][0]["status"] == "stopped"


def test_change_after_group_check_before_first_move_skips_group(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A change during the last folder listing is still caught before the first move."""
    plain, kept = _ladder(root, "a.md", _growing(2))
    _ladder(root, "b.md", _growing(2))
    planned = plan_cleanup(_check(root), skip_flagged=False)
    before_first_call(
        monkeypatch, cleanup, "_other_group_files", lambda: plain.write_bytes(b"edited")
    )

    outcomes = apply_cleanup(planned, root=root, backup_dir=tmp_path / "backup")

    assert [o.status for o in outcomes] == ["skipped", "done"]
    assert "changed before its move" in outcomes[0].detail
    assert plain.read_bytes() == b"edited"
    assert kept.exists()
    assert not (tmp_path / "backup" / "originals" / plain.name).exists()


@pytest.mark.parametrize("change", ["edit", "replacement"])
def test_changed_original_survives_beside_snapshot_and_stops_before_another_move(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    """Change the bytes in the last gap, preserving size and time to exercise the hash.

    Args:
        root: Source with a three-file group and a later group.
        tmp_path: Also holds the backup and a possible replacement.
        monkeypatch: Lets the writer act immediately before the real move.
        change: Edit the file in place or replace the directory entry.
    """
    plain, first, kept = _ladder(root, "a.md", _growing(3))
    later = _ladder(root, "b.md", _growing(2))
    untouched = {p: p.read_bytes() for p in [plain, kept, *later]}
    planned = plan_cleanup(_check(root), skip_flagged=False)
    backup = tmp_path / "backup"
    snapshot = backup / "files" / first.name
    original = backup / "originals" / first.name
    old = first.read_bytes()
    new = b"!" * len(old)
    mtime = first.stat().st_mtime_ns

    def write_late() -> None:
        """Install the edit after cleanup has finished checking the source."""
        if change == "replacement":
            replacement = tmp_path / "replacement"
            replacement.write_bytes(new)
            replacement.replace(first)
        else:
            first.write_bytes(new)
        os.utime(first, ns=(mtime, mtime))

    before_first_call(monkeypatch, cleanup, "rename_without_replacing", write_late)

    (outcome,) = apply_cleanup(planned, root=root, backup_dir=backup)

    assert outcome.status == "stopped"
    assert str(original) in outcome.detail
    assert str(snapshot) in outcome.detail
    assert not first.exists()
    assert original.read_bytes() == new
    assert snapshot.read_bytes() == old
    assert {p: p.read_bytes() for p in untouched} == untouched
    actions = _manifest(backup)["groups"][0]["actions"]
    assert [action["action"] for action in actions] == ["backup"] * 3 + ["move"]
    assert actions[-1] == {"action": "move", "from": str(first), "to": str(original)}
    assert _journal(backup) == [{"group": "a.md", **action} for action in actions]


def test_writes_through_an_open_handle_survive_even_after_success(
    root: Path, tmp_path: Path
) -> None:
    """A writer that can share a rename still has a named file after verification."""
    plain, kept = _ladder(root, "a.md", _growing(2))
    old, newest = plain.read_bytes(), kept.read_bytes()
    planned = plan_cleanup(_check(root), skip_flagged=False)
    backup = tmp_path / "backup"
    if sys.platform == "win32":
        # Python's normal open on Windows prevents renames. Share read, write and delete.
        handle = _winapi.CreateFile(
            str(plain), _winapi.GENERIC_WRITE, 7, 0, _winapi.OPEN_EXISTING, 0, 0
        )
        descriptor = msvcrt.open_osfhandle(handle, os.O_WRONLY | os.O_BINARY)
    else:
        descriptor = os.open(plain, os.O_WRONLY)

    with os.fdopen(descriptor, "wb") as writer:
        (outcome,) = apply_cleanup(planned, root=root, backup_dir=backup)
        writer.seek(0, os.SEEK_END)
        writer.write(b"more")

    assert outcome.status == "done"
    assert plain.read_bytes() == newest
    assert (backup / "files" / plain.name).read_bytes() == old
    assert (backup / "originals" / plain.name).read_bytes() == old + b"more"


@pytest.mark.parametrize("entry", ["link", "folder", "fifo"])
def test_special_entry_swapped_in_at_move_is_retained_and_stops_the_run(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, entry: str
) -> None:
    """A moved link to matching bytes, a directory or a pipe cannot pass verification."""
    plain, first, kept = _ladder(root, "a.md", _growing(3))
    planned = plan_cleanup(_check(root), skip_flagged=False)
    backup = tmp_path / "backup"
    saved = tmp_path / "saved"
    original = backup / "originals" / first.name

    def swap_entry() -> None:
        """Substitute the selected entry for a regular file before its real move."""
        first.rename(saved)
        if entry == "link":
            try:
                first.symlink_to(saved)
            except OSError as error:
                pytest.skip(f"cannot create a symlink here: {error}")
        elif entry == "folder":
            first.mkdir()
        elif sys.platform != "win32":
            os.mkfifo(first)
        else:
            pytest.skip("requires a POSIX FIFO")

    before_first_call(monkeypatch, cleanup, "rename_without_replacing", swap_entry)
    (outcome,) = apply_cleanup(planned, root=root, backup_dir=backup)

    assert outcome.status == "stopped"
    assert not stat.S_ISREG(original.lstat().st_mode)
    assert (backup / "files" / first.name).read_bytes() == saved.read_bytes()
    assert plain.exists()
    assert kept.exists()
    assert _journal(backup)[-1]["to"] == str(original)


@pytest.mark.parametrize("collision", ["first", "second"])
def test_occupied_original_name_never_overwrites_or_discards_either_file(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, collision: str
) -> None:
    """Let another writer claim a destination immediately before the native move."""
    plain, first, kept = _ladder(root, "a.md", _growing(3))
    planned = plan_cleanup(_check(root), skip_flagged=False)
    backup = tmp_path / "backup"
    source = first if collision == "first" else plain
    old = source.read_bytes()
    occupied = backup / "originals" / source.name
    before_first_call(
        monkeypatch, cleanup, "rename_without_replacing", lambda: occupied.write_bytes(b"other")
    )

    (outcome,) = apply_cleanup(planned, root=root, backup_dir=backup)

    assert outcome.status == ("skipped" if collision == "first" else "stopped")
    assert occupied.read_bytes() == b"other"
    assert source.read_bytes() == old
    assert kept.exists()
    assert first.exists() == (collision == "first")
    assert (backup / "files" / source.name).read_bytes() == old
    assert all(row.get("to") != str(occupied) for row in _journal(backup))


def test_reappearing_source_stops_before_the_next_move(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A new file under the vacated name survives alongside the original."""
    plain, first, kept = _ladder(root, "a.md", _growing(3))
    old = first.read_bytes()
    planned = plan_cleanup(_check(root), skip_flagged=False)
    backup = tmp_path / "backup"
    _after_moving(monkeypatch, first, lambda: first.write_bytes(b"incoming"))

    (outcome,) = apply_cleanup(planned, root=root, backup_dir=backup)

    assert outcome.status == "stopped"
    assert first.read_bytes() == b"incoming"
    assert (backup / "originals" / first.name).read_bytes() == old
    assert plain.exists()
    assert kept.exists()


def test_swap_before_move_never_loses_the_kept_copy(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Even if a client swaps names between the check and the move, a backup keeps (max)."""
    plain, _first, kept = _ladder(root, "a.md", _growing(3))
    kept_sha = _sha(kept)
    planned = plan_cleanup(_check(root), skip_flagged=False)
    rename = cleanup.rename_without_replacing

    def swap_then_move(source: Path, target: Path) -> None:
        """Swap the plain file and the kept copy just before the plain file moves."""
        if source == plain:
            swap = plain.with_name("swap.tmp")
            plain.rename(swap)
            kept.rename(plain)
            swap.rename(kept)
        rename(source, target)

    monkeypatch.setattr(cleanup, "rename_without_replacing", swap_then_move)

    (outcome,) = apply_cleanup(planned, root=root, backup_dir=tmp_path / "backup")

    assert outcome.status == "stopped"
    assert _sha(tmp_path / "backup" / "files" / kept.name) == kept_sha
    assert _sha(tmp_path / "backup" / "originals" / plain.name) == kept_sha


def test_interrupt_records_partial_group_in_manifest(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ctrl+C in the middle of a group still leaves that group's actions in the manifest."""
    plain, _, _ = _ladder(root, "a.md", _growing(3))
    planned = plan_cleanup(_check(root), skip_flagged=False)
    rename = cleanup.rename_without_replacing

    def interrupt_before_plain(source: Path, target: Path) -> None:
        """Interrupt the second move after the first was recorded."""
        if source == plain:
            raise KeyboardInterrupt
        rename(source, target)

    monkeypatch.setattr(cleanup, "rename_without_replacing", interrupt_before_plain)

    with pytest.raises(KeyboardInterrupt):
        apply_cleanup(planned, root=root, backup_dir=tmp_path / "backup")

    manifest = json.loads((tmp_path / "backup" / "manifest.json").read_text(encoding="utf-8"))
    (group,) = manifest["groups"]
    assert group["status"] == "stopped"
    assert "interrupted" in group["detail"]
    assert [a["action"] for a in group["actions"]] == ["backup", "backup", "backup", "move"]


def test_first_manifest_holds_the_plan_with_hashes(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Before a group is touched, the manifest lists every copy, what goes and what stays."""
    plain, first, kept = _ladder(root / "sub", "a.md", _growing(3))
    b_plain, b_kept = _ladder(root, "b.md", _growing(2))
    planned = plan_cleanup(_check(root), skip_flagged=False)
    backup = tmp_path / "backup"
    expected_copies = [
        (number, str(path), path.stat().st_size, path.stat().st_mtime_ns, _sha(path))
        for number, path in enumerate([plain, first, kept])
    ]
    seen: list[dict[str, Any]] = []
    before_first_call(monkeypatch, cleanup, "_copy_backup", lambda: seen.append(_manifest(backup)))

    apply_cleanup(planned, root=root, backup_dir=backup)

    (first_manifest,) = seen
    assert first_manifest["groups"] == []
    plan = {entry["group"]: entry for entry in first_manifest["plan"]}
    assert sorted(plan) == ["b.md", "sub/a.md"]
    entry = plan["sub/a.md"]
    assert [
        (c["number"], c["path"], c["size"], c["mtime_ns"], c["sha256"]) for c in entry["copies"]
    ] == expected_copies
    assert entry["move"] == [
        {"from": str(p), "to": str(backup / "originals" / "sub" / p.name)} for p in (first, plain)
    ]
    assert [c["backup"] for c in entry["copies"]] == [
        str(backup / "files" / "sub" / p.name) for p in (plain, first, kept)
    ]
    assert entry["keep"] == str(kept)
    assert entry["target"] == str(plain)
    assert plan["b.md"]["move"] == [
        {"from": str(b_plain), "to": str(backup / "originals" / b_plain.name)}
    ]
    assert plan["b.md"]["keep"] == str(b_kept)
    assert plan["b.md"]["target"] == str(b_plain)


def test_final_manifest_keeps_its_keys_and_adds_the_plan(root: Path, tmp_path: Path) -> None:
    """Code that reads `groups` and its actions keeps working: the plan is one more key."""
    _ladder(root, "a.md", _growing(3))
    planned = plan_cleanup(_check(root), skip_flagged=False)
    backup = tmp_path / "backup"

    apply_cleanup(planned, root=root, backup_dir=backup)

    manifest = _manifest(backup)
    assert set(manifest) == {"tool", "root", "backup_dir", "started", "plan", "groups"}
    (group,) = manifest["groups"]
    assert set(group) == {"group", "status", "detail", "actions"}
    assert [entry["group"] for entry in manifest["plan"]] == ["a.md"]


def test_manifest_writes_are_bounded_by_the_final_size(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Writing the whole plan per group used to make total bytes grow quadratically.

    Args:
        root: Several groups, including a change after the check.
        tmp_path: Parent of the real backup folder.
        monkeypatch: Measure published manifest sizes without relying on elapsed time.
    """
    names = [f"note-{i:02}.md" for i in range(12)]
    for name in names:
        _ladder(root, name, _growing(2))
    planned = plan_cleanup(_check(root), skip_flagged=False)
    (root / names[5]).write_text("edited after check", encoding="utf-8")
    backup = tmp_path / "backup"
    written = 0
    write = cleanup._write_manifest

    def measure(reservation: cleanup._Reservation, manifest: dict[str, object]) -> None:
        """Count the bytes of each installed version of the manifest.

        Args:
            reservation: The run's backup folder and previous manifest.
            manifest: The snapshot being published.
        """
        nonlocal written
        write(reservation, manifest)
        written += (backup / "manifest.json").stat().st_size

    monkeypatch.setattr(cleanup, "_write_manifest", measure)
    outcomes = apply_cleanup(planned, root=root, backup_dir=backup)

    final = _manifest(backup)
    assert not (backup / "manifest.json.tmp").exists()
    assert 0 < written <= 3 * (backup / "manifest.json").stat().st_size
    assert [entry["group"] for entry in final["plan"]] == names
    assert [group["group"] for group in final["groups"]] == names
    expected = ["done"] * 5 + ["skipped"] + ["done"] * 6
    assert [group["status"] for group in final["groups"]] == expected
    assert [group["actions"] for group in final["groups"]] == [o.actions for o in outcomes]
    assert _journal(backup) == [{"group": o.group, **a} for o in outcomes for a in o.actions]


@pytest.mark.parametrize(
    "change",
    ["folder", "folder with records", "manifest", "missing", "same bytes", "edit", "extra link"],
)
def test_lost_reservation_between_groups_stops_before_more_backups(
    root: Path, tmp_path: Path, change: str
) -> None:
    """Keep earlier records and live files intact even if both records follow the new folder.

    Args:
        root: Three groups, only the first of which should change.
        tmp_path: Parent of the backup and any displaced files.
        change: How the folder or manifest changes after the first outcome is published.
    """
    for name in ("a.md", "b.md", "c.md"):
        _ladder(root, name, _growing(2))
    planned = plan_cleanup(_check(root), skip_flagged=False)
    backup, saved = tmp_path / "backup", tmp_path / "saved"
    manifest = backup / "manifest.json"
    journal = backup / "journal.jsonl"
    expected: dict[Path, bytes | None] = {}

    def tree() -> dict[Path, bytes | None]:
        """Include every live file, recovery record, unrelated entry and empty folder."""
        return {p: p.read_bytes() if p.is_file() else None for p in tmp_path.rglob("*")}

    def replace_after_first(outcome: cleanup.GroupOutcome) -> None:
        """Change the selected entry and capture everything cleanup must leave alone.

        Args:
            outcome: Group whose progress cleanup just reported.
        """
        nonlocal expected
        if outcome.group != "a.md":
            return
        if change in {"folder", "folder with records"}:
            backup.rename(saved)
            backup.mkdir()
            if change == "folder with records":
                (saved / manifest.name).rename(manifest)
                (saved / journal.name).rename(journal)
            else:
                manifest.write_bytes(b"other writer")
        elif change == "extra link":
            saved.hardlink_to(manifest)
        elif change == "edit":
            manifest.write_bytes(b"other writer")
        else:
            manifest.rename(saved)
            if change == "same bytes":
                shutil.copy2(saved, manifest)
            elif change == "manifest":
                manifest.write_bytes(b"other writer")
        expected = tree()

    with pytest.raises(CleanupStoppedError) as stopped:
        apply_cleanup(planned, root=root, backup_dir=backup, on_group=replace_after_first)

    first, second = stopped.value.outcomes
    assert (first.status, second.status) == ("done", "skipped")
    assert not second.actions
    assert tree() == expected
    message = str(stopped.value)
    assert str(backup) in message
    assert "unverified" in message
    assert "manifest.json holds" not in message
    assert "journal.jsonl lists" not in message


def test_hard_link_between_groups_preserves_sentinel_and_first_manifest(
    root: Path, tmp_path: Path
) -> None:
    """The last update must leave another file and the published snapshot intact.

    Args:
        root: Source with two groups that both finish before the failed update.
        tmp_path: Parent of the backup and an unrelated file.
    """
    for name in ("a.md", "b.md"):
        _ladder(root, name, _growing(2))
    planned = plan_cleanup(_check(root), skip_flagged=False)
    backup = tmp_path / "backup"
    manifest = backup / "manifest.json"
    temporary = backup / "manifest.json.tmp"
    sentinel = tmp_path / "unrelated"
    sentinel.write_bytes(b"unrelated data")
    link = tmp_path / "link"
    try:
        link.hardlink_to(sentinel)
    except OSError as error:
        pytest.skip(f"cannot create a hard link here: {error}")
    published = b""

    def occupy_after_first_group(outcome: cleanup.GroupOutcome) -> None:
        """Take the temporary name once the first outcome is on disk."""
        nonlocal published
        if outcome.group == "a.md":
            published = manifest.read_bytes()
            link.rename(temporary)

    with pytest.raises(CleanupStoppedError, match="earlier snapshot") as stopped:
        apply_cleanup(planned, root=root, backup_dir=backup, on_group=occupy_after_first_group)

    assert sentinel.read_bytes() == b"unrelated data"
    assert temporary.samefile(sentinel)
    assert manifest.read_bytes() == published
    assert [entry["group"] for entry in _manifest(backup)["plan"]] == ["a.md", "b.md"]
    assert [group["group"] for group in _manifest(backup)["groups"]] == ["a.md"]
    outcomes = stopped.value.outcomes
    assert [outcome.status for outcome in outcomes] == ["done", "done"]
    assert _journal(backup) == [{"group": o.group, **a} for o in outcomes for a in o.actions]
    assert "journal.jsonl" in str(stopped.value)


def test_interrupted_progress_saves_completed_groups(root: Path, tmp_path: Path) -> None:
    """Ctrl+C between groups saves the last completed group without starting the next one."""
    for name in ("a.md", "b.md", "c.md"):
        _ladder(root, name, _growing(2))
    planned = plan_cleanup(_check(root), skip_flagged=False)
    backup = tmp_path / "backup"

    def interrupt(outcome: cleanup.GroupOutcome) -> None:
        """Interrupt the progress callback after the second group.

        Args:
            outcome: The group just completed.

        Raises:
            KeyboardInterrupt: After b.md.
        """
        if outcome.group == "b.md":
            raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        apply_cleanup(planned, root=root, backup_dir=backup, on_group=interrupt)

    assert [g["group"] for g in _manifest(backup)["groups"]] == ["a.md", "b.md"]
    assert (root / "c (1).md").exists()


def test_stopping_early_saves_every_group_so_far(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stop between the first and last groups publishes all outcomes, including the stop."""
    for name in ("a.md", "b.md", "c.md", "d.md"):
        _ladder(root, name, _growing(2))
    planned = plan_cleanup(_check(root), skip_flagged=False)
    backup = tmp_path / "backup"
    plain = root / "c.md"
    _after_moving(monkeypatch, plain, lambda: plain.write_text("arrived", encoding="utf-8"))

    outcomes = apply_cleanup(planned, root=root, backup_dir=backup)

    assert [o.status for o in outcomes] == ["done", "done", "stopped"]
    groups = _manifest(backup)["groups"]
    assert [g["status"] for g in groups] == ["done", "done", "stopped"]
    assert groups[-1]["actions"] == outcomes[-1].actions
    assert (root / "d (1).md").exists()


@pytest.mark.parametrize("failure", ["manifest", "journal", "both"])
def test_record_failure_after_several_groups_reports_what_survived(
    root: Path, tmp_path: Path, failure: str
) -> None:
    """A failed final snapshot can leave several groups only in the journal.

    Args:
        root: Three groups, plus a fourth that a journal failure must leave untouched.
        tmp_path: Parent of the real backup folder.
        failure: Block the final manifest, the third group's journal, or both.
    """
    for name in ("a.md", "b.md", "c.md", "d.md"):
        _ladder(root, name, _growing(2))
    planned = plan_cleanup(_check(root), skip_flagged=False)
    backup = tmp_path / "backup"
    journal = backup / "journal.jsonl"

    def block_writes(outcome: cleanup.GroupOutcome) -> None:
        """Put directories in the way after the second group.

        Args:
            outcome: Group whose progress is being reported.
        """
        if outcome.group == "b.md":
            if failure in {"manifest", "both"}:
                (backup / "manifest.json.tmp").mkdir()
            if failure in {"journal", "both"}:
                journal.rename(backup / "saved.jsonl")
                journal.mkdir()

    with pytest.raises(CleanupStoppedError) as stopped:
        apply_cleanup(planned, root=root, backup_dir=backup, on_group=block_writes)

    groups = _manifest(backup)["groups"]
    if failure == "journal":
        assert [g["status"] for g in groups] == ["done", "done", "skipped"]
        assert "this group included" in str(stopped.value)
    else:
        assert [g["group"] for g in groups] == ["a.md"]
        assert "earlier snapshot" in str(stopped.value)
    if failure == "manifest":
        assert [o.status for o in stopped.value.outcomes] == ["done"] * 4
        assert _journal(backup) == [
            {"group": o.group, **a} for o in stopped.value.outcomes for a in o.actions
        ]
    else:
        assert "journal.jsonl may be missing" in str(stopped.value)
        assert (root / "c (1).md").exists()
        assert not (backup / "files" / "d.md").exists()


@pytest.mark.parametrize("decision", ["ordinary", "trust-from", "keep-all"])
def test_progress_includes_the_rename_when_both_records_fail(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, decision: str
) -> None:
    """The callback and exception still report the rename missing from both records.

    Args:
        root: Source folder.
        tmp_path: Parent of the backup and any trusted folder.
        monkeypatch: Blocks both records after a real rename.
        decision: How the group qualified for cleanup.
    """
    contents = _growing(2) if decision == "ordinary" else ["longer", "new"]
    plain, kept = _ladder(root, "a.md", contents)
    target = root / "a - 1.md" if decision == "keep-all" else plain
    if decision == "trust-from":
        trusted = tmp_path / "trusted"
        _ladder(trusted, "a.md", ["new"])
        report = check_folder(scan_folder(root), trust_from=trusted)
        assert report.groups[0].trusted_path == trusted / "a.md"
    else:
        report = _check(root)
    if decision == "keep-all":
        review = Review(fingerprint(report.groups[0].contents), keep_all=True)
        report = _check(root, {"a.md": review})
    planned = plan_cleanup(report, skip_flagged=False)
    backup = tmp_path / "backup"
    progress: list[cleanup.GroupOutcome] = []

    def block_records() -> None:
        """Preserve the journal so far and prevent the manifest update."""
        (backup / "journal.jsonl").rename(backup / "saved.jsonl")
        (backup / "manifest.json.tmp").mkdir()

    _after_moving(monkeypatch, kept, block_records)
    with pytest.raises(CleanupStoppedError, match="earlier snapshot") as stopped:
        apply_cleanup(planned, root=root, backup_dir=backup, on_group=progress.append)

    assert "journal.jsonl may be missing" in str(stopped.value)
    assert progress == stopped.value.outcomes
    (outcome,) = progress
    assert (outcome.group, outcome.status) == ("a.md", "stopped")
    assert target.read_bytes() == contents[1].encode()
    assert outcome.actions[-1] == {
        "action": "rename",
        "from": str(kept),
        "to": str(target),
        "sha256": _sha(target),
    }
    assert _manifest(backup)["groups"] == []
    saved = (backup / "saved.jsonl").read_bytes().splitlines()
    assert [json.loads(row) for row in saved] == [
        {"group": "a.md", **action} for action in outcome.actions[:-1]
    ]


def test_failed_manifest_after_a_skip_points_to_earlier_backups(
    root: Path, tmp_path: Path
) -> None:
    """The last group made no backups, but recovery still needs the first group's files."""
    for name in ("a.md", "b.md"):
        _ladder(root, name, _growing(2))
    planned = plan_cleanup(_check(root), skip_flagged=False)
    backup = tmp_path / "backup"
    (root / "b.md").write_bytes(b"edited after check")

    def block_final_save(outcome: cleanup.GroupOutcome) -> None:
        """Block the final manifest after the first group has been saved."""
        if outcome.group == "a.md":
            (backup / "manifest.json.tmp").mkdir()

    with pytest.raises(CleanupStoppedError, match="manifest") as stopped:
        apply_cleanup(planned, root=root, backup_dir=backup, on_group=block_final_save)

    first, last = stopped.value.outcomes
    assert (first.status, last.status) == ("done", "skipped")
    assert (backup / "files" / "a.md").is_file()
    assert not last.actions
    assert "files/ for snapshots" in str(stopped.value)
    assert "Verify each snapshot against the plan's SHA-256" in str(stopped.value)
    assert "Cleanup skipped this group before moving any file" in str(stopped.value)


@pytest.mark.parametrize(
    "change", ["missing", "replacement", "recreated", "hard link", "extra link", "symlink"]
)
def test_changed_journal_between_groups_stops_before_another_move(
    root: Path, tmp_path: Path, change: str
) -> None:
    """Only the journal created for the first group may receive the next group's records.

    Args:
        root: Three groups, only the first of which should change.
        tmp_path: Parent of the backup and an unrelated file.
        change: What happens to the journal after cleanup reports the first group.
    """
    _ladder(root, "a.md", _growing(2))
    later = [p for name in ("b.md", "c.md") for p in _ladder(root, name, _growing(2))]
    planned = plan_cleanup(_check(root), skip_flagged=False)
    backup = tmp_path / "backup"
    journal = backup / "journal.jsonl"
    saved = backup / "saved.jsonl"
    other = tmp_path / "other"
    other.write_bytes(b"unrelated")
    original = b""

    def change_journal(outcome: cleanup.GroupOutcome) -> None:
        """Preserve the first group's records and change the published entry.

        Args:
            outcome: Group whose progress cleanup just reported.
        """
        nonlocal original
        if outcome.group != "a.md":
            return
        original = journal.read_bytes()
        if change == "extra link":
            saved.hardlink_to(journal)
            return
        if change == "recreated":
            saved.write_bytes(original)
            journal.unlink()
        else:
            journal.rename(saved)
        if change in {"replacement", "recreated"}:
            journal.write_bytes(original)
        elif change == "hard link":
            journal.hardlink_to(other)
        elif change == "symlink":
            try:
                journal.symlink_to(saved)
            except OSError as error:
                pytest.skip(f"cannot create a file symlink here: {error}")

    with pytest.raises(CleanupStoppedError, match="journal") as stopped:
        apply_cleanup(planned, root=root, backup_dir=backup, on_group=change_journal)

    assert [o.status for o in stopped.value.outcomes] == ["done", "skipped"]
    assert [g["status"] for g in _manifest(backup)["groups"]] == ["done", "skipped"]
    assert "manifest.json holds the plan and what was done" in str(stopped.value)
    assert "unverified" not in str(stopped.value)
    assert all(p.exists() for p in later)
    assert not (backup / "files" / "c.md").exists()
    assert saved.read_bytes() == original
    assert other.read_bytes() == b"unrelated"
    if change == "missing":
        assert not journal.exists()
    elif change in {"replacement", "recreated"}:
        assert journal.read_bytes() == original


@pytest.mark.parametrize("change", ["link on creation", "different file opened", "lost at open"])
def test_journal_changes_during_open_leave_both_files_untouched(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    """Check the newly opened descriptor and published name before writing any bytes.

    Args:
        root: Source for one real move if creating the journal succeeds.
        tmp_path: Parent of the backup and an unrelated file.
        monkeypatch: Simulates the race at the operating system open.
        change: A new link at creation, a transient substitution or a missing append target.
    """
    plain, kept = _ladder(root, "a.md", _growing(2))
    planned = plan_cleanup(_check(root), skip_flagged=False)
    backup = tmp_path / "backup"
    journal = backup / "journal.jsonl"
    other = tmp_path / "other"
    other.write_bytes(b"untouched")
    real_open = os.open

    def race_open(path: Path, flags: int, mode: int = 0o777) -> int:
        """Change the target at open time while leaving other opens alone.

        Args:
            path: Name being opened.
            flags: Requested open flags.
            mode: Permissions for a new file.

        Returns:
            A real descriptor, possibly for a file that briefly occupied the name.

        Raises:
            OSError: If the operating system refuses the open.
        """
        if path != journal:
            return real_open(path, flags, mode)
        if change == "link on creation":
            descriptor = real_open(path, flags, mode)
            (tmp_path / "alias").hardlink_to(journal)
            return descriptor
        if journal.exists():
            if change == "different file opened":
                return real_open(other, flags, mode)
            journal.rename(backup / "saved.jsonl")
        return real_open(path, flags, mode)

    monkeypatch.setattr(os, "open", race_open)
    with pytest.raises(CleanupStoppedError, match="journal") as stopped:
        apply_cleanup(planned, root=root, backup_dir=backup)

    (outcome,) = stopped.value.outcomes
    assert other.read_bytes() == b"untouched"
    assert kept.exists()
    if change == "link on creation":
        assert outcome.status == "skipped"
        assert plain.exists()
        assert journal.read_bytes() == b""
    else:
        assert outcome.status == "stopped"
        assert (backup / "originals" / plain.name).exists()
        assert journal.exists() == (change == "different file opened")


@pytest.mark.parametrize("after", ["backup", "move"])
def test_lost_journal_after_flush_prevents_the_next_change(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, after: str
) -> None:
    """A missing journal must stop even a move or rename whose preceding flush succeeded."""
    plain, kept = _ladder(root, "a.md", _growing(2))
    planned = plan_cleanup(_check(root), skip_flagged=False)
    backup = tmp_path / "backup"
    journal = backup / "journal.jsonl"
    _after_journal(monkeypatch, after, journal.unlink)

    with pytest.raises(CleanupStoppedError, match="journal") as stopped:
        apply_cleanup(planned, root=root, backup_dir=backup)

    (outcome,) = stopped.value.outcomes
    assert outcome.status == ("skipped" if after == "backup" else "stopped")
    assert (backup / "originals" / plain.name).exists() == (after == "move")
    assert plain.exists() == (after == "backup")
    assert kept.exists()
    assert not journal.exists()


@pytest.mark.parametrize("event", ["interrupt after move", "link during final flush"])
def test_failure_flushing_the_journal_preserves_the_manifest_action(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, event: str
) -> None:
    """Keep the last completed action and the reason for stopping in the manifest.

    The plain file stays in the backup. An interruption leaves the kept copy
    under its numbered name. A link during the final flush leaves the rename
    to the plain name in effect.

    Args:
        root: Scanned folder containing one group.
        tmp_path: Parent of the backup folder and the extra journal link.
        monkeypatch: Inject the event just after the real journal sync.
        event: Interrupt after moving the plain file, or hard-link the journal
            after renaming the kept copy to the plain name.
    """
    plain, kept = _ladder(root, "a.md", _growing(2))
    planned = plan_cleanup(_check(root), skip_flagged=False)
    backup = tmp_path / "backup"
    moved = backup / "originals" / plain.name
    journal = backup / "journal.jsonl"
    flush = os.fsync

    def disrupt_flush(descriptor: int) -> None:
        """Interrupt after the move or add a link during the last journal flush.

        Args:
            descriptor: The file to flush for real.

        Raises:
            KeyboardInterrupt: When simulating Ctrl+C after the move.
        """
        flush(descriptor)
        if moved.exists() and os.path.samestat(os.fstat(descriptor), journal.stat()):
            if event == "interrupt after move":
                raise KeyboardInterrupt
            if not kept.exists():
                (tmp_path / "linked").hardlink_to(journal)

    monkeypatch.setattr(os, "fsync", disrupt_flush)
    interrupted = event == "interrupt after move"
    with pytest.raises(KeyboardInterrupt if interrupted else CleanupStoppedError):
        apply_cleanup(planned, root=root, backup_dir=backup)

    (group,) = _manifest(backup)["groups"]
    assert group["status"] == "stopped"
    assert ("interrupted" if interrupted else "journal") in group["detail"]
    assert group["actions"][-1]["to"] == str(moved if interrupted else plain)
    assert moved.exists()
    assert kept.exists() == interrupted


def test_journal_holds_the_verified_backups_before_the_first_move(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each backup is on record, with its hash and path, before the group's first move."""
    plain, first, kept = _ladder(root, "a.md", _growing(3))
    originals = {path: _sha(path) for path in (plain, first, kept)}
    planned = plan_cleanup(_check(root), skip_flagged=False)
    backup = tmp_path / "backup"
    seen: list[list[dict[str, Any]]] = []
    before_first_call(
        monkeypatch, cleanup, "rename_without_replacing", lambda: seen.append(_journal(backup))
    )

    apply_cleanup(planned, root=root, backup_dir=backup)

    (before,) = seen
    assert {record["group"] for record in before} == {"a.md"}
    assert {record["action"] for record in before} == {"backup"}
    assert {record["path"]: record["backup"] for record in before} == {
        str(path): str(backup / "files" / path.name) for path in originals
    }
    for record in before:
        assert record["sha256"] == originals[Path(record["path"])]
        assert _sha(Path(record["backup"])) == record["sha256"]


def test_journal_records_every_action_of_a_group_in_order(root: Path, tmp_path: Path) -> None:
    """Backups, each move and the rename all reach the journal, as they reach the manifest."""
    _ladder(root, "a.md", _growing(3))
    _ladder(root, "b.md", _growing(2))
    planned = plan_cleanup(_check(root), skip_flagged=False)
    backup = tmp_path / "backup"

    outcomes = apply_cleanup(planned, root=root, backup_dir=backup)

    assert [outcome.status for outcome in outcomes] == ["done", "done"]
    journal = _journal(backup)
    assert [record["action"] for record in journal if record["group"] == "a.md"] == [
        "backup",
        "backup",
        "backup",
        "move",
        "move",
        "rename",
    ]
    assert journal == [
        {"group": group["group"], **action}
        for group in _manifest(backup)["groups"]
        for action in group["actions"]
    ]


def test_journal_reader_keeps_unicode_separators_inside_a_record(tmp_path: Path) -> None:
    """A literal Unicode separator in JSON is part of the name."""
    (tmp_path / "journal.jsonl").write_text('{"path":"x\u2028.md"}\n', encoding="utf-8")
    assert _journal(tmp_path) == [{"path": "x\u2028.md"}]


@pytest.mark.parametrize("name", ["x\u2028.md", "x\udcc8.md"], ids=["separator", "surrogate"])
def test_cleanup_records_round_trip_filesystem_names(
    root: Path, tmp_path: Path, name: str
) -> None:
    """Both records identify the exact names and hashes of the files that were backed up."""
    try:
        paths = _ladder(root, name, _growing(2))
    except (UnicodeError, OSError) as error:
        pytest.skip(f"this file system cannot store the test name: {error}")
    if name not in os.listdir(root):
        pytest.skip("this volume translates the test name")
    originals = {str(path): _sha(path) for path in paths}
    planned = plan_cleanup(_check(root), skip_flagged=False)
    backup = tmp_path / "backup"

    (outcome,) = apply_cleanup(planned, root=root, backup_dir=backup)

    assert outcome.status == "done"
    manifest = _manifest(backup)
    assert {copy["path"] for copy in manifest["plan"][0]["copies"]} == set(originals)
    journal = _journal(backup)
    assert journal == [{"group": name, **action} for action in manifest["groups"][0]["actions"]]
    assert [row["action"] for row in journal] == ["backup", "backup", "move", "rename"]
    for row in journal[:2]:
        assert _sha(Path(row["backup"])) == row["sha256"] == originals[row["path"]]


@pytest.mark.parametrize("earlier", [0, 2], ids=["first group", "after two groups"])
def test_run_that_dies_right_after_a_move_leaves_its_backup_on_record(
    root: Path, tmp_path: Path, earlier: int
) -> None:
    """After a hard exit, nothing but the files and the records is left, and they are enough.

    The child process moves a file for real and ends at once with `os._exit`, as a
    killed process or a power loss would, so no handler runs and no manifest is rewritten.

    Args:
        root: Source where moving copy 1 of a.md triggers the abrupt exit.
        tmp_path: Holds the records inspected by the parent process.
        earlier: Completed groups before the interrupted one.
    """
    for i in range(earlier):
        _ladder(root, f"{i}.md", _growing(2))
    plain, first, kept = _ladder(root, "a.md", _growing(3))
    originals = {path: _sha(path) for path in (plain, first, kept)}
    backup = tmp_path / "backup"
    script = textwrap.dedent(
        """
        import os
        import sys
        from pathlib import Path

        from numbered_copies import cleanup
        from numbered_copies.cleanup import apply_cleanup, plan_cleanup
        from numbered_copies.copies import scan_folder
        from numbered_copies.rules import check_folder

        root, backup, trigger = map(Path, sys.argv[1:])
        planned = plan_cleanup(check_folder(scan_folder(root), accepted={}), skip_flagged=False)
        real_rename = cleanup.rename_without_replacing

        def move_then_die(source, target):
            '''Exit between a real move and the first chance to record it.'''
            if source == trigger:
                source.write_bytes(b"late edit")
            real_rename(source, target)
            if source == trigger:
                os._exit(7)

        cleanup.rename_without_replacing = move_then_die
        apply_cleanup(planned, root=root, backup_dir=backup)
        """
    )

    result = subprocess.run(
        [sys.executable, "-c", script, str(root), str(backup), str(first)],
        check=False,
        capture_output=True,
        timeout=120,
    )

    assert result.returncode == 7, result.stderr
    assert not first.exists()
    journal = _journal(backup)
    rows = [record for record in journal if record["group"] == "a.md"]
    assert [row["action"] for row in rows] == ["backup"] * 3
    snapshot = next(row for row in rows if row["path"] == str(first))
    assert _sha(Path(snapshot["backup"])) == snapshot["sha256"] == originals[first]
    move = _manifest(backup)["plan"][earlier]["move"][0]
    assert move["from"] == snapshot["path"]
    assert Path(move["to"]).read_bytes() == b"late edit"
    assert _sha(plain) == originals[plain]
    assert _sha(kept) == originals[kept]
    for i in range(earlier):
        rows = [r for r in journal if r["group"] == f"{i}.md"]
        assert [r["action"] for r in rows] == ["backup", "backup", "move", "rename"]
        for row in rows[:2]:
            assert _sha(Path(row["backup"])) == row["sha256"]


def test_backups_and_the_journal_are_flushed_to_disk_before_the_first_move(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`os.fsync` reached every backup file and the journal before the group's first move."""
    _ladder(root, "a.md", _growing(3))
    planned = plan_cleanup(_check(root), skip_flagged=False)
    backup = tmp_path / "backup"
    flushed: set[tuple[int, int]] = set()
    real_fsync = os.fsync

    def fsync_and_note(descriptor: int) -> None:
        """Note which file the descriptor is, then flush it for real.

        Args:
            descriptor: The open file to flush.
        """
        status = os.fstat(descriptor)
        flushed.add((status.st_dev, status.st_ino))
        real_fsync(descriptor)

    def flushed_files() -> list[bool]:
        """Say for each backup file and for the journal whether it was flushed by now.

        Returns:
            list[bool]: One answer per file.
        """
        files = [*(backup / "files").iterdir(), backup / "journal.jsonl"]
        return [(os.stat(path).st_dev, os.stat(path).st_ino) in flushed for path in files]

    monkeypatch.setattr(os, "fsync", fsync_and_note)
    seen: list[list[bool]] = []
    before_first_call(
        monkeypatch, cleanup, "rename_without_replacing", lambda: seen.append(flushed_files())
    )

    apply_cleanup(planned, root=root, backup_dir=backup)

    assert seen == [[True] * 4]


def test_backup_parents_are_flushed_before_the_first_move(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """All folders containing new entries must be flushed, up to the first existing parent."""
    _ladder(root / "sub", "a.md", _growing(2))
    planned = plan_cleanup(_check(root), skip_flagged=False)
    backup = tmp_path / "one" / "two" / "backup"
    flushed: list[Path] = []
    before: list[Path] = []
    monkeypatch.setattr(fileops, "fsync_folder", flushed.append)
    before_first_call(
        monkeypatch, cleanup, "rename_without_replacing", lambda: before.extend(flushed)
    )

    (outcome,) = apply_cleanup(planned, root=root, backup_dir=backup)

    assert outcome.status == "done"
    assert {
        tmp_path,
        backup.parent.parent,
        backup.parent,
        backup,
        backup / "files",
        backup / "files" / "sub",
        backup / "originals",
        backup / "originals" / "sub",
    } <= set(before)


@pytest.mark.parametrize("error", [errno.EIO, errno.EINVAL, errno.ENOTSUP])
def test_folder_flush_ignores_only_unsupported_operations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: int
) -> None:
    """A disk failure propagates even on a volume that refuses directory flushes differently."""

    def fail(_path: Path, _flags: int) -> int:
        """Simulate a volume that refuses to open the directory for flushing."""
        raise OSError(error, os.strerror(error))

    with monkeypatch.context() as posix:
        posix.setattr(os, "open", fail)
        posix.setattr(os, "name", "posix")
        if error == errno.EIO:
            with pytest.raises(OSError, match=os.strerror(error)):
                fileops.fsync_folder(tmp_path)
        else:
            fileops.fsync_folder(tmp_path)


@pytest.mark.parametrize("stage", ["parent", "backups", "journal"])
def test_directory_io_error_preserves_the_originals(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stage: str
) -> None:
    """Failures before startup, during a backup and at journal time have distinct outcomes.

    Args:
        root: Folder whose files must remain unchanged.
        tmp_path: Parent that must record the new backup folder.
        monkeypatch: Injects a disk error at the selected stage.
        stage: Which new directory entry cannot be flushed.
    """
    paths = _ladder(root, "a.md", _growing(2))
    originals = [path.read_bytes() for path in paths]
    planned = plan_cleanup(_check(root), skip_flagged=False)
    backup = tmp_path / "backup"

    def fail_flush(path: Path) -> None:
        """Fail on the parent, backup data folder or journal as requested."""
        if (
            (stage == "parent" and path == tmp_path)
            or (stage == "backups" and path == backup / "files")
            or (stage == "journal" and (backup / "journal.jsonl").exists())
        ):
            raise OSError(errno.EIO, "disk error")

    monkeypatch.setattr(fileops, "fsync_folder", fail_flush)
    if stage == "backups":
        (outcome,) = apply_cleanup(planned, root=root, backup_dir=backup)
        assert outcome.status == "skipped"
        assert "disk error" in outcome.detail
    else:
        failure = CleanupRefusedError if stage == "parent" else CleanupStoppedError
        with pytest.raises(failure, match="disk error"):
            apply_cleanup(planned, root=root, backup_dir=backup)
    assert [path.read_bytes() for path in paths] == originals


@pytest.mark.parametrize("tree", ["source", "originals"])
def test_failed_folder_flush_after_a_move_stops_before_the_next_one(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tree: str
) -> None:
    """The journal must include the real move even when its directory flush fails."""
    plain, first, kept = _ladder(root, "a.md", _growing(3))
    planned = plan_cleanup(_check(root), skip_flagged=False)
    backup = tmp_path / "backup"
    original = backup / "originals" / first.name
    folder = root if tree == "source" else original.parent
    flush = fileops.fsync_folder

    def fail_after_move(path: Path) -> None:
        """Simulate a disk error only after the retained original exists."""
        if path == folder and original.exists():
            raise OSError(errno.EIO, "disk error")
        flush(path)

    monkeypatch.setattr(fileops, "fsync_folder", fail_after_move)

    (outcome,) = apply_cleanup(planned, root=root, backup_dir=backup)

    assert outcome.status == "stopped"
    assert "disk error" in outcome.detail
    assert _journal(backup)[-1]["to"] == str(original)
    assert original.read_bytes() == (backup / "files" / first.name).read_bytes()
    assert plain.exists()
    assert kept.exists()


def test_flushing_never_changes_a_backup_that_ends_in_a_ctrl_z_byte(
    root: Path, tmp_path: Path
) -> None:
    """A backup keeps every byte it was verified with, including a final 0x1A.

    A file opened in text mode on Windows loses a trailing Ctrl+Z, so a flush that opened the
    backup that way would cut it short after its hash was verified.
    """
    paths = _ladder(root, "a.md", [text + "\x1a" for text in _growing(3)])
    originals = {path: _sha(path) for path in paths}
    planned = plan_cleanup(_check(root), skip_flagged=False)

    (outcome,) = apply_cleanup(planned, root=root, backup_dir=tmp_path / "backup")

    assert outcome.status == "done"
    backups = [action for action in outcome.actions if action["action"] == "backup"]
    assert len(backups) == 3
    for action in backups:
        backup = Path(str(action["backup"]))
        assert backup.read_bytes().endswith(b"\x1a")
        assert _sha(backup) == action["sha256"] == originals[Path(str(action["path"]))]


def test_a_backup_that_the_flush_damages_skips_its_group_before_any_move(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The backups are verified after they are flushed, so a flush cannot change one unnoticed."""
    paths = _ladder(root, "a.md", _growing(3))
    planned = plan_cleanup(_check(root), skip_flagged=False)
    backup = tmp_path / "backup"
    snapshot = backup / "files" / "a.md"
    real_flush = os.fsync

    def flush_and_cut_short(descriptor: int) -> None:
        """Flush for real, then truncate only the plain file's snapshot.

        Args:
            descriptor: The open file or directory being flushed.
        """
        real_flush(descriptor)
        if snapshot.exists() and os.path.samestat(snapshot.stat(), os.fstat(descriptor)):
            os.ftruncate(descriptor, 0)

    monkeypatch.setattr(os, "fsync", flush_and_cut_short)

    (outcome,) = apply_cleanup(planned, root=root, backup_dir=backup)

    assert outcome.status == "skipped"
    assert "differs; nothing moved" in outcome.detail
    assert all(path.exists() for path in paths)


def test_swapped_temporary_manifest_cannot_replace_the_plan_after_a_move(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Keep the plan and the partial outcome if another file takes the name after close.

    Args:
        root: Source where the plain file reappears after its move.
        tmp_path: Parent of the backup.
        monkeypatch: Switches files during the folder recheck before publication.
    """
    plain, kept = _ladder(root, "a.md", _growing(2))
    _ladder(root, "b.md", _growing(2))
    planned = plan_cleanup(_check(root), skip_flagged=False)
    backup = tmp_path / "backup"
    temporary = backup / "manifest.json.tmp"
    original = backup / "originals" / plain.name
    check = fileops.check_folders

    def swap_after_write(folder: Path, **options: bool) -> None:
        """Replace the closed temporary file while the backup folder still checks out."""
        check(folder, **options)
        if folder == backup and original.exists() and temporary.exists():
            monkeypatch.setattr(fileops, "check_folders", check)
            temporary.rename(backup / "unpublished")
            temporary.write_bytes(b"other writer")

    monkeypatch.setattr(fileops, "check_folders", swap_after_write)
    _after_moving(monkeypatch, plain, lambda: plain.write_bytes(b"arrived"))

    with pytest.raises(CleanupStoppedError, match="earlier snapshot") as stopped:
        apply_cleanup(planned, root=root, backup_dir=backup)

    (outcome,) = stopped.value.outcomes
    assert outcome.status == "stopped"
    assert temporary.read_bytes() == b"other writer"
    assert _manifest(backup)["groups"] == []
    assert _journal(backup)[-1]["to"] == str(original)
    assert kept.exists()
    assert not (backup / "files" / "b.md").exists()


def test_a_manifest_that_cannot_be_written_after_a_move_ends_the_run(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The run ends with the group's outcome and a message that names the backup folder."""
    _ladder(root, "a.md", _growing(3))
    b_paths = _ladder(root, "b.md", _growing(2))
    planned = plan_cleanup(_check(root), skip_flagged=False)
    backup = tmp_path / "backup"
    # A folder in the place of the temporary file makes the next write fail on every platform.
    _after_moving(monkeypatch, root / "a (1).md", (backup / "manifest.json.tmp").mkdir)

    with pytest.raises(CleanupStoppedError, match="manifest") as stopped:
        apply_cleanup(planned, root=root, backup_dir=backup)

    assert str(backup) in str(stopped.value)
    # The journal is the complete record here, and the message says so.
    assert "journal.jsonl lists the backups, moves and renames" in str(stopped.value)
    (outcome,) = stopped.value.outcomes
    assert (outcome.group, outcome.status) == ("a.md", "done")
    assert all(path.exists() for path in b_paths)
    assert not (backup / "files" / "b.md").exists()
    assert [record["action"] for record in _journal(backup)][-3:] == ["move", "move", "rename"]


@pytest.mark.parametrize("backups_made", [False, True], ids=["no backup yet", "backups made"])
def test_failed_manifest_after_a_skip_does_not_imply_a_move(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, backups_made: bool
) -> None:
    """A skipped group can have journal records for its backups.

    Args:
        root: Source with a later group that must stay untouched.
        tmp_path: Parent of the backup.
        monkeypatch: Simulates the failure before the group's first move.
        backups_made: Edit the last file after copying it, or fail before making any backup.
    """
    paths = _ladder(root, "a.md", _growing(3))
    b_paths = _ladder(root, "b.md", _growing(2))
    planned = plan_cleanup(_check(root), skip_flagged=False)
    backup = tmp_path / "backup"
    temporary = backup / "manifest.json.tmp"
    real_copy = cleanup._copy_backup

    def copy_and_break_the_manifest(src: Path, dst: Path) -> None:
        """Make the group's end fail to write the manifest, after the group is skipped.

        Without backups the first backup fails. With backups the plain file, copied last, is
        edited right after its backup, so the look after the backups skips the group.

        Args:
            src: File to copy.
            dst: Where the copy goes.

        Raises:
            PermissionError: For the first backup when no backup is to be made.
        """
        if not backups_made:
            temporary.write_bytes(b"other writer")
            raise PermissionError(13, "Permission denied", str(src))
        real_copy(src, dst)
        if src == paths[0]:
            src.write_text("edited after its backup", encoding="utf-8")
            temporary.write_bytes(b"other writer")

    monkeypatch.setattr(cleanup, "_copy_backup", copy_and_break_the_manifest)

    with pytest.raises(CleanupStoppedError, match="manifest") as stopped:
        apply_cleanup(planned, root=root, backup_dir=backup)

    message = str(stopped.value)
    assert temporary.read_bytes() == b"other writer"
    assert _manifest(backup)["groups"] == []
    (outcome,) = stopped.value.outcomes
    assert (outcome.group, outcome.status) == ("a.md", "skipped")
    if backups_made:
        assert [row["action"] for row in _journal(backup)] == ["backup"] * 3
    else:
        assert not (backup / "journal.jsonl").exists()
    assert "this one included" not in message
    assert "Cleanup skipped this group before moving any file" in message
    assert ("files/ for snapshots" in message) is backups_made
    assert all(path.exists() for path in [*paths, *b_paths])


@pytest.mark.parametrize("entry", ["folder", "file", "hard link"])
def test_occupied_journal_skips_the_first_group_and_ends_the_run(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, entry: str
) -> None:
    """Nothing is moved when the backups cannot be put on record, and no other group is tried."""
    a_paths = _ladder(root, "a.md", _growing(3))
    b_paths = _ladder(root, "b.md", _growing(2))
    planned = plan_cleanup(_check(root), skip_flagged=False)
    backup = tmp_path / "backup"
    backup.mkdir()
    journal = backup / "journal.jsonl"
    other = tmp_path / "other"
    other.write_bytes(b"untouched")
    if entry == "folder":
        _after_backup_check(monkeypatch, journal.mkdir)
    elif entry == "file":
        _after_backup_check(monkeypatch, lambda: journal.write_bytes(b"untouched"))
    else:
        _after_backup_check(monkeypatch, lambda: journal.hardlink_to(other))

    with pytest.raises(CleanupStoppedError, match="journal") as stopped:
        apply_cleanup(planned, root=root, backup_dir=backup)

    assert str(backup) in str(stopped.value)
    # The journal is the record that failed, so the message points to the manifest instead.
    assert "manifest.json holds the plan and what was done, this group included" in str(
        stopped.value
    )
    assert "journal.jsonl may be missing" in str(stopped.value)
    (outcome,) = stopped.value.outcomes
    assert (outcome.group, outcome.status) == ("a.md", "skipped")
    assert [action["action"] for action in outcome.actions] == ["backup"] * 3
    if entry != "folder":
        assert journal.read_bytes() == other.read_bytes() == b"untouched"
    assert all(path.exists() for path in [*a_paths, *b_paths])
    assert not (backup / "files" / "b.md").exists()
    assert [g["status"] for g in _manifest(backup)["groups"]] == ["skipped"]


@pytest.mark.parametrize("entry", ["folder", "file", "missing"])
def test_changed_journal_after_a_move_stops_the_run_before_the_next_one(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, entry: str
) -> None:
    """A move that cannot be put on record is the last change of the run."""
    plain, first, kept = _ladder(root, "a.md", _growing(3))
    b_paths = _ladder(root, "b.md", _growing(2))
    planned = plan_cleanup(_check(root), skip_flagged=False)
    backup = tmp_path / "backup"
    journal = backup / "journal.jsonl"

    def break_the_journal() -> None:
        """Move aside the verified backup records before cleanup records the move."""
        journal.rename(backup / "saved.jsonl")
        if entry == "folder":
            journal.mkdir()
        elif entry == "file":
            journal.write_bytes(b"untouched")

    _after_moving(monkeypatch, first, break_the_journal)

    with pytest.raises(CleanupStoppedError, match="journal") as stopped:
        apply_cleanup(planned, root=root, backup_dir=backup)

    assert str(backup) in str(stopped.value)
    assert "journal.jsonl may be missing" in str(stopped.value)
    (outcome,) = stopped.value.outcomes
    assert (outcome.group, outcome.status) == ("a.md", "stopped")
    assert len((backup / "saved.jsonl").read_bytes().splitlines()) == 3
    if entry == "file":
        assert journal.read_bytes() == b"untouched"
    elif entry == "missing":
        assert not journal.exists()
    assert not first.exists()
    assert (backup / "originals" / first.name).read_bytes() == (
        backup / "files" / first.name
    ).read_bytes()
    assert _manifest(backup)["groups"][0]["actions"][-1]["to"] == str(
        backup / "originals" / first.name
    )
    assert plain.exists()
    assert kept.exists()
    assert all(path.exists() for path in b_paths)
    assert [g["status"] for g in _manifest(backup)["groups"]] == ["stopped"]


def test_an_interrupt_is_not_hidden_by_a_manifest_that_cannot_be_written(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ctrl+C still ends the run as Ctrl+C when the manifest cannot be rewritten, with a note."""
    _, first, _ = _ladder(root, "a.md", _growing(3))
    planned = plan_cleanup(_check(root), skip_flagged=False)
    backup = tmp_path / "backup"
    temporary = backup / "manifest.json.tmp"

    def break_the_manifest_then_interrupt() -> None:
        """Make the next manifest write fail, then interrupt like Ctrl+C.

        Raises:
            KeyboardInterrupt: Always.
        """
        temporary.write_bytes(b"other writer")
        raise KeyboardInterrupt

    _after_moving(monkeypatch, first, break_the_manifest_then_interrupt)

    with pytest.raises(KeyboardInterrupt) as interrupted:
        apply_cleanup(planned, root=root, backup_dir=backup)

    (note,) = interrupted.value.__notes__
    assert "manifest.json could not be rewritten" in note
    assert "journal.jsonl" in note
    assert str(backup) in note
    assert temporary.read_bytes() == b"other writer"
    assert _manifest(backup)["groups"] == []
    assert (backup / "originals" / first.name).exists()
    assert {record["action"] for record in _journal(backup)} == {"backup"}


def test_missing_plain_file_group_renames_kept_copy(root: Path, tmp_path: Path) -> None:
    """An accepted group without a plain file moves the lower copies and renames (max)."""
    first, _kept = _copies_without_plain_file(root, "x.md")
    report = _check(root, accepted=_accept(root, "x.md"))
    planned = plan_cleanup(report, skip_flagged=False)
    backup = tmp_path / "backup"

    (outcome,) = apply_cleanup(planned, root=root, backup_dir=backup)

    assert outcome.status == "done"
    assert sorted(p.name for p in root.iterdir()) == ["x.md"]
    assert (root / "x.md").read_text(encoding="utf-8") == "x22"
    assert (backup / "originals" / first.name).read_bytes() == b"x1"


@pytest.mark.parametrize(
    ("holder", "kind"), [("folder", "a folder"), ("link to a folder", "a link")]
)
def test_plain_name_held_by_a_folder_or_link_skips_its_group_before_any_backup(
    root: Path, tmp_path: Path, holder: str, kind: str
) -> None:
    """The kept copy cannot take a plain name that a folder or link holds: nothing is touched."""
    copies = _copies_without_plain_file(root, "x.md")
    _ladder(root, "y.md", _growing(2))
    if holder == "folder":
        (root / "x.md").mkdir()
    else:
        (tmp_path / "elsewhere").mkdir()
        make_folder_link(root / "x.md", tmp_path / "elsewhere")
    planned = plan_cleanup(_check(root, _accept(root, "x.md")), skip_flagged=False)
    backup = tmp_path / "backup"

    outcomes = apply_cleanup(planned, root=root, backup_dir=backup)

    assert [o.status for o in outcomes] == ["skipped", "done"]
    assert outcomes[0].detail == f"the plain name x.md is taken by {kind}; untouched"
    assert outcomes[0].actions == []
    assert [p.read_text(encoding="utf-8") for p in copies] == ["x1", "x22"]
    assert not (backup / "files" / "x (1).md").exists()


@pytest.mark.parametrize(
    ("holder", "kind"), [("file", "another file"), ("dangling link", "a link")]
)
def test_plain_name_taken_after_the_check_skips_its_group_before_any_backup(
    root: Path, tmp_path: Path, holder: str, kind: str
) -> None:
    """A file or link that appears after the check holds the name, a dangling link included."""
    copies = _copies_without_plain_file(root, "x.md")
    planned = plan_cleanup(_check(root, _accept(root, "x.md")), skip_flagged=False)
    if holder == "file":
        (root / "x.md").write_text("a file that came after the check", encoding="utf-8")
    else:
        make_dangling_link(root / "x.md", tmp_path)

    (outcome,) = apply_cleanup(planned, root=root, backup_dir=tmp_path / "backup")

    assert outcome.status == "skipped"
    assert outcome.detail == f"the plain name x.md is taken by {kind}; untouched"
    assert [p.read_text(encoding="utf-8") for p in copies] == ["x1", "x22"]
    assert not (tmp_path / "backup" / "files").exists()


def test_plain_name_that_cannot_be_looked_at_skips_its_group_before_any_backup(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An error other than "missing" while the plain name is looked at is not read as "free"."""
    copies = _copies_without_plain_file(root, "x.md")
    _ladder(root, "y.md", _growing(2))
    planned = plan_cleanup(_check(root, _accept(root, "x.md")), skip_flagged=False)
    deny_path(monkeypatch, "stat", root / "x.md")

    outcomes = apply_cleanup(planned, root=root, backup_dir=tmp_path / "backup")

    assert [o.status for o in outcomes] == ["skipped", "done"]
    assert "PermissionError" in outcomes[0].detail
    assert outcomes[0].actions == []
    assert [p.read_text(encoding="utf-8") for p in copies] == ["x1", "x22"]
    assert not (tmp_path / "backup" / "files" / "x (1).md").exists()


@pytest.mark.parametrize(
    "holder", ["NTFS short name", "file", "folder", "dangling link", "denied", "invalid parent"]
)
def test_unlisted_plain_name_rechecked_after_backup_journal_flush(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, holder: str
) -> None:
    """Direct lookup must still show a free name before either copy moves.

    Args:
        root: Source folder with copies 1 and 2.
        tmp_path: Parent of the backup.
        monkeypatch: Changes the lookup after the real backup journal flush.
        holder: A real short name, a simulated alias or a failed lookup.
    """
    plain = root / "LONGFO~1.MD"
    copies = _copies_without_plain_file(root, plain.name)
    planned = plan_cleanup(_check(root, _accept(root, plain.name)), skip_flagged=False)
    backup = tmp_path / "backup"
    long_name = root / "Long Folder.md"
    real_stat = Path.stat

    def lookup(path: Path, *, follow_symlinks: bool = True) -> os.stat_result:
        """Simulate a failed path lookup or an alias absent from the listing.

        Args:
            path: Name being checked.
            follow_symlinks: Whether to follow the final link.

        Returns:
            os.stat_result: Metadata for the alias target or the original path.

        Raises:
            NotADirectoryError: When the parent cannot be traversed.
        """
        if path == plain and holder == "invalid parent":
            raise NotADirectoryError(errno.ENOTDIR, "Not a directory", str(path))
        return real_stat(long_name if path == plain else path, follow_symlinks=follow_symlinks)

    def claim_name() -> None:
        """Make the plain name unavailable while leaving its spelling unlisted."""
        if holder == "denied":
            deny_path(monkeypatch, "stat", plain)
            return
        if holder == "NTFS short name":
            long_name.mkdir()
            if not plain.exists() or not plain.samefile(long_name):
                pytest.skip("this volume did not assign the expected NTFS short name")
            return
        if holder == "file":
            long_name.write_bytes(b"incoming")
        elif holder == "folder":
            long_name.mkdir()
        elif holder == "dangling link":
            make_dangling_link(long_name, tmp_path)
        monkeypatch.setattr(Path, "stat", lookup)

    _after_journal(monkeypatch, "backup", claim_name)
    (outcome,) = apply_cleanup(planned, root=root, backup_dir=backup)

    assert outcome.status == "skipped"
    assert plain.name in outcome.detail
    assert [path.read_bytes() for path in copies] == [b"x1", b"x22"]
    assert [row["action"] for row in _journal(backup)] == ["backup", "backup"]


@pytest.mark.parametrize("holder", ["folder", "dangling link"])
def test_plain_name_taken_during_the_run_still_stops_the_group_at_the_rename(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, holder: str
) -> None:
    """A name that is free at the start but taken after the moves is caught at the rename.

    A link whose target is missing takes the name as much as a folder does.
    """
    first, kept = _copies_without_plain_file(root, "x.md")
    planned = plan_cleanup(_check(root, _accept(root, "x.md")), skip_flagged=False)
    if holder == "folder":
        _after_moving(monkeypatch, first, (root / "x.md").mkdir)
    else:
        _after_moving(monkeypatch, first, lambda: make_dangling_link(root / "x.md", tmp_path))

    (outcome,) = apply_cleanup(planned, root=root, backup_dir=tmp_path / "backup")

    assert outcome.status == "stopped"
    assert outcome.detail == "another file took the plain name"
    assert kept.read_text(encoding="utf-8") == "x22"
    assert not first.exists()


def test_plain_name_that_cannot_be_looked_at_before_the_rename_stops_the_group(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """After the first move an error other than "missing" at the last look is not "free"."""
    first, kept = _copies_without_plain_file(root, "x.md")
    planned = plan_cleanup(_check(root, _accept(root, "x.md")), skip_flagged=False)
    _after_moving(monkeypatch, first, lambda: deny_path(monkeypatch, "stat", root / "x.md"))

    (outcome,) = apply_cleanup(planned, root=root, backup_dir=tmp_path / "backup")
    monkeypatch.undo()

    assert outcome.status == "stopped"
    assert "PermissionError" in outcome.detail
    assert kept.read_text(encoding="utf-8") == "x22"
    assert not (root / "x.md").exists()


@pytest.mark.parametrize("missing_plain", [False, True])
def test_file_that_takes_the_plain_name_right_before_the_rename_is_not_replaced(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, missing_plain: bool
) -> None:
    """A file written to the plain name after the last look survives, and the group stops.

    Args:
        root: Source folder.
        tmp_path: Parent of the backup.
        monkeypatch: Injects a file just before the exclusive rename.
        missing_plain: Whether the plain name was already free at scan time.
    """
    plain, _first, kept = _ladder(root, "x.md", _growing(3))
    if missing_plain:
        plain.unlink()
    accepted = _accept(root, plain.name) if missing_plain else None
    planned = plan_cleanup(_check(root, accepted), skip_flagged=False)
    real_rename = cleanup.rename_without_replacing

    def file_arrives_then_rename(source: Path, target: Path) -> None:
        """Let a "sync client" write the plain name, then do the real rename.

        Args:
            source: The file to rename.
            target: The new name.
        """
        if source == kept:
            target.write_text("a file that came in the meantime", encoding="utf-8")
        real_rename(source, target)

    monkeypatch.setattr(cleanup, "rename_without_replacing", file_arrives_then_rename)

    (outcome,) = apply_cleanup(planned, root=root, backup_dir=tmp_path / "backup")

    assert outcome.status == "stopped"
    assert outcome.detail == "another file took the plain name"
    assert (root / "x.md").read_text(encoding="utf-8") == "a file that came in the meantime"
    assert kept.read_text(encoding="utf-8") == _growing(3)[2]
    assert "rename" not in [a["action"] for a in outcome.actions]


@pytest.fixture
def native_rename_available(tmp_path: Path) -> bool:
    """Probe the host independently of the flags and dispatch in the cleanup.

    Args:
        tmp_path: Same volume as the subsequent rename test.

    Returns:
        bool: Whether an atomic no-replace rename works on this volume.
    """
    if sys.platform == "win32":
        return True
    source, target = tmp_path / "probe-source", tmp_path / "probe-target"
    source.touch()
    old, new = os.fsencode(source), os.fsencode(target)
    try:
        libc = ctypes.CDLL(None)
        if sys.platform == "linux":
            return int(libc.renameat2(-100, old, -100, new, 1)) == 0
        if sys.platform == "darwin":
            return int(libc.renamex_np(old, new, 4)) == 0
    except (AttributeError, OSError):
        return False
    return False


def test_rename_without_replacing_moves_a_file_to_a_free_name(
    tmp_path: Path, *, native_rename_available: bool
) -> None:
    """A free target receives the kept bytes only where the system can rename safely."""
    source, target = tmp_path / "x (1).md", tmp_path / "x.md"
    source.write_text("kept", encoding="utf-8")

    if not native_rename_available:
        pytest.skip("moving to a free name requires a native no-replace rename")
    cleanup.rename_without_replacing(source, target)

    assert not source.exists()
    assert target.read_text(encoding="utf-8") == "kept"


@pytest.mark.parametrize("holder", ["file", "dangling link"])
def test_rename_without_replacing_refuses_a_name_that_is_taken(
    tmp_path: Path, holder: str, *, native_rename_available: bool
) -> None:
    """A file, or a link whose target is missing, is never replaced; the source stays."""
    source, target = tmp_path / "x (1).md", tmp_path / "x.md"
    source.write_text("kept", encoding="utf-8")
    if holder == "file":
        target.write_text("already there", encoding="utf-8")
    else:
        make_dangling_link(target, tmp_path)

    expected = FileExistsError if native_rename_available else OSError
    with pytest.raises(expected):
        cleanup.rename_without_replacing(source, target)

    assert source.read_text(encoding="utf-8") == "kept"
    if holder == "file":
        assert target.read_text(encoding="utf-8") == "already there"
    else:
        assert os.path.lexists(target)
        assert not target.exists()


@pytest.mark.parametrize(
    ("platform", "function", "flag"),
    [("linux", "renameat2", 1), ("darwin", "renamex_np", 4)],
    ids=["linux", "macos"],
)
@pytest.mark.parametrize("taken", [False, True], ids=["free name", "taken name"])
def test_rename_asks_the_system_not_to_replace_on_linux_and_macos(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    platform: str,
    function: str,
    flag: int,
    *,
    taken: bool,
) -> None:
    """The platform's no-replace call is made with its flag, and its refusal is `FileExistsError`.

    The stand-in replaces an existing file, as `os.rename` does on those systems, unless the call
    carries the flag that forbids it (`RENAME_NOREPLACE` is 1 and `RENAME_EXCL` is 4).
    """
    source, target = tmp_path / "x (1).md", tmp_path / "x.md"
    source.write_text("kept", encoding="utf-8")
    if taken:
        target.write_text("already there", encoding="utf-8")
    _stand_in_c_library(monkeypatch, platform, function, no_replace_flag=flag)

    if taken:
        with pytest.raises(FileExistsError):
            cleanup.rename_without_replacing(source, target)
    else:
        cleanup.rename_without_replacing(source, target)

    assert source.exists() == taken
    assert target.read_text(encoding="utf-8") == ("already there" if taken else "kept")


@pytest.mark.parametrize(
    ("platform", "function", "error", "loadable"),
    [
        ("linux", "renameat2", errno.EINVAL, True),
        ("linux", "renameat2", errno.ENOSYS, True),
        ("linux", "renameat2", errno.EIO, True),
        ("linux", None, 0, True),
        ("darwin", "renamex_np", errno.ENOTSUP, True),
        ("darwin", None, 0, False),
    ],
)
@pytest.mark.parametrize("arrival", [False, True], ids=["free name", "file arrives"])
def test_failed_exclusive_rename_leaves_the_kept_copy_numbered_and_stops(
    root: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    platform: str,
    function: str | None,
    error: int,
    *,
    loadable: bool,
    arrival: bool,
) -> None:
    """A failed exclusive rename must never lead to a link and unlink or a replacing rename.

    Args:
        root: Source with a second group that must stay untouched.
        tmp_path: Parent of the backup.
        monkeypatch: Replaces the C library and simulates a concurrent arrival.
        platform: Platform whose rename is exercised.
        function: Available symbol, if any.
        error: Error from the native call.
        loadable: Whether the process can load its C library.
        arrival: A file takes the plain name after the last check.
    """
    plain, kept = _ladder(root, "a.md", _growing(2))
    later = _ladder(root, "b.md", _growing(2))
    planned = plan_cleanup(_check(root), skip_flagged=False)
    backup = tmp_path / "backup"
    rename = cleanup.rename_without_replacing

    def fail_kept_rename(source: Path, target: Path) -> None:
        """Move the older file for real, then fail the native kept-copy rename."""
        if source != kept:
            rename(source, target)
            return
        with monkeypatch.context() as native:
            _stand_in_c_library(native, platform, function, error=error, loadable=loadable)
            if arrival:
                before_first_call(native, ctypes, "CDLL", lambda: plain.write_bytes(b"incoming"))
            # Even on Windows, model a POSIX rename that would replace the new plain file.
            native.setattr(os, "rename", os.replace)
            rename(source, target)

    monkeypatch.setattr(cleanup, "rename_without_replacing", fail_kept_rename)

    (outcome,) = apply_cleanup(planned, root=root, backup_dir=backup)

    assert outcome.status == "stopped"
    assert kept.read_text(encoding="utf-8") == _growing(2)[1]
    if arrival:
        assert plain.read_bytes() == b"incoming"
        assert "another file took the plain name" in outcome.detail
    else:
        assert not plain.exists()
        assert "renaming failed" in outcome.detail
    assert all(path.exists() for path in later)
    assert [action["action"] for action in _journal(backup)] == ["backup", "backup", "move"]
    assert (backup / "files" / plain.name).read_text(encoding="utf-8") == _growing(2)[0]


@pytest.mark.parametrize(
    ("count", "when"),
    [(3, "move"), (2, "move"), (2, "rename")],
    ids=["before next move", "before kept rename", "after kept rename"],
)
def test_nesting_after_a_move_stops_with_recovery_records(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, count: int, when: str
) -> None:
    """Keep the original group in the nesting check as its names leave the folder.

    Args:
        root: Source with the affected group and a later group.
        tmp_path: Parent of the backup.
        monkeypatch: Adds the nested copy after a journal flush.
        count: Number of files in the original group, including the plain file.
        when: Whether nesting appears after the first move or the final rename.
    """
    paths = _ladder(root, "x.md", _growing(count))
    later = _ladder(root, "y.md", _growing(2))
    before = {p: p.read_bytes() for p in [*paths, *later]}
    planned = plan_cleanup(_check(root), skip_flagged=False)
    backup = tmp_path / "backup"
    nested = root / "x (1) (1).md"
    _after_journal(monkeypatch, when, lambda: nested.write_bytes(b"incoming"))

    outcomes = apply_cleanup(planned, root=root, backup_dir=backup)

    assert [o.status for o in outcomes] == ["stopped"]
    outcome = outcomes[0]
    assert "nested" in outcome.detail
    assert nested.read_bytes() == b"incoming"
    moved = paths[-2]
    original = backup / "originals" / moved.name
    assert original.read_bytes() == before[moved]
    for path in paths:
        assert (backup / "files" / path.name).read_bytes() == before[path]
    if when == "rename":
        assert paths[0].read_bytes() == before[paths[-1]]
        assert not paths[-1].exists()
    else:
        assert not moved.exists()
        assert all(p.read_bytes() == before[p] for p in paths if p != moved)
    assert all(p.read_bytes() == before[p] for p in later)
    (record,) = _manifest(backup)["groups"]
    assert record["status"] == "stopped"
    assert record["actions"] == outcome.actions
    assert outcome.actions[count] == {"action": "move", "from": str(moved), "to": str(original)}
    assert [a["action"] for a in outcome.actions[count + 1 :]] == (
        ["rename"] if when == "rename" else []
    )
    assert _journal(backup) == [{"group": "x.md", **a} for a in outcome.actions]


@pytest.mark.parametrize("other", ["Café", "CAFE\u0301"])
def test_keep_all_reserves_alternate_spellings_of_the_destination(root: Path, other: str) -> None:
    """A lone copy can claim the proposed name even when the name itself is free."""
    plain = "Cafe\u0301.MD"
    (root / plain).write_bytes(b"original")
    (root / "Cafe\u0301 (1).MD").write_bytes(b"new")
    (root / "Cafe - 1 (2).MD").touch()
    review = Review(fingerprint(_check(root).groups[0].contents), keep_all=True)

    (planned,) = plan_cleanup(_check(root, {plain: review}), skip_flagged=False).selected
    assert [target.name for _, target in planned.rename] == ["Cafe\u0301 - 1.MD"]

    (root / f"{other} - 1 (2).MD").touch()
    with pytest.raises(CleanupRefusedError, match="conflicting numbered file"):
        plan_cleanup(_check(root, {plain: review}), skip_flagged=False)


def test_nesting_after_a_keep_all_rename_stops_before_the_next_one(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A new group with a missing intermediate name also invalidates a partial keep-all."""
    plain, first, last = _ladder(root, "x.md", ["longer", "one", "two"])
    review = Review(fingerprint(_check(root).groups[0].contents), keep_all=True)
    planned = plan_cleanup(_check(root, {"x.md": review}), skip_flagged=False)
    backup = tmp_path / "backup"

    def add_nested_group() -> None:
        """Create a group without adding a direct copy of the reviewed plain file."""
        (root / "x (3) (1).md").write_bytes(b"one")
        (root / "x (3) (2).md").hardlink_to(root / "x (3) (1).md")

    _after_journal(monkeypatch, "rename", add_nested_group)
    (outcome,) = apply_cleanup(planned, root=root, backup_dir=backup)

    assert outcome.status == "stopped"
    assert plain.read_bytes() == b"longer"
    assert not first.exists()
    assert (root / "x - 1.md").read_bytes() == b"one"
    assert last.read_bytes() == b"two"
    assert [row["action"] for row in _journal(backup)] == ["backup"] * 3 + ["rename"]


def test_copy_added_during_the_moves_stops_the_run(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A copy that arrives once a move is done ends its group as stopped, and the run too."""
    _plain, first, kept = _ladder(root, "x.md", _growing(3))
    _ladder(root, "y.md", _growing(2))
    planned = plan_cleanup(_check(root), skip_flagged=True)
    newer = root / "x (3).md"
    _after_moving(monkeypatch, first, lambda: newer.write_text("a newer copy", encoding="utf-8"))

    outcomes = apply_cleanup(planned, root=root, backup_dir=tmp_path / "backup")

    assert [o.status for o in outcomes] == ["stopped"]
    assert outcomes[0].detail == "x (3).md appeared during the cleanup"
    assert sorted(p.name for p in root.glob("x*.md")) == ["x (3).md", "x.md"]
    assert (root / "x.md").read_text(encoding="utf-8") == _growing(3)[2]
    assert newer.read_text(encoding="utf-8") == "a newer copy"
    assert not kept.exists()
    assert (root / "y (1).md").exists()  # the run stopped before the next group


@pytest.mark.parametrize(
    ("plain", "first", "kept"),
    [
        ("a.md", "a (1).md", "A (2).md"),
        ("Notes.md", "notes (1).md", "notes (2).md"),
    ],
)
def test_accepted_group_with_differing_spellings_is_cleaned(
    root: Path, tmp_path: Path, plain: str, first: str, kept: str
) -> None:
    """The kept copy ends up under the plain file's spelling, and every copy is backed up."""
    contents = _growing(3)
    for name, content, seconds in zip((plain, first, kept), contents, (0, 10, 20), strict=True):
        path = root / name
        path.write_text(content, encoding="utf-8", newline="")
        os.utime(path, ns=(T0 + seconds * 10**9, T0 + seconds * 10**9))
    report = _check(root, accepted=_accept(root, plain))
    planned = plan_cleanup(report, skip_flagged=False)
    backup = tmp_path / "backup"

    (outcome,) = apply_cleanup(planned, root=root, backup_dir=backup)

    assert outcome.status == "done"
    assert [p.name for p in root.iterdir()] == [plain]
    assert (root / plain).read_text(encoding="utf-8") == contents[2]
    assert sorted(p.name for p in (backup / "files").glob("*.md")) == sorted([plain, first, kept])


def test_compound_extension_group_keeps_the_highest_copy_under_the_plain_name(
    root: Path, tmp_path: Path
) -> None:
    """Copies in either spelling of a compound extension are cleaned into `archive.tar.gz`."""
    names = ["archive.tar.gz", "archive (1).tar.gz", "archive.tar (2).gz"]
    for number, name in enumerate(names):
        path = root / name
        path.write_bytes(b"line\n" * (number + 1))
        os.utime(path, ns=(T0 + number * 10**10, T0 + number * 10**10))
    planned = plan_cleanup(_check(root), skip_flagged=False)

    (outcome,) = apply_cleanup(planned, root=root, backup_dir=tmp_path / "backup")

    assert outcome.status == "done"
    assert [p.name for p in root.iterdir()] == ["archive.tar.gz"]
    assert (root / "archive.tar.gz").read_bytes() == b"line\n" * 3


def test_files_sharing_a_copy_number_are_never_cleaned(root: Path) -> None:
    """A group with two files for one copy number is flagged, so no plan includes it."""
    for name in ["archive.tar.gz", "archive (1).tar.gz", "archive.tar (1).gz"]:
        (root / name).write_bytes(b"same")

    plan = plan_cleanup(_check(root), skip_flagged=True)

    assert plan.selected == []
    assert [g.group.plain_name for g in plan.flagged] == ["archive.tar.gz"]


def _after_journal(
    monkeypatch: pytest.MonkeyPatch, kind: str, action: Callable[[], object]
) -> None:
    """Run an action after the first real journal flush of a given kind.

    Args:
        monkeypatch: Wraps cleanup's journal append.
        kind: Backup, move or rename.
        action: Change to the filesystem after that flush.
    """
    append = cleanup._append_journal

    def append_then_act(
        journal: cleanup._Journal, group: str, actions: list[dict[str, object]]
    ) -> None:
        """Record all the actions before changing any paths."""
        append(journal, group, actions)
        if actions[0]["action"] == kind:
            monkeypatch.setattr(cleanup, "_append_journal", append)
            action()

    monkeypatch.setattr(cleanup, "_append_journal", append_then_act)


def _after_moving(
    monkeypatch: pytest.MonkeyPatch, path: Path, action: Callable[[], object]
) -> None:
    """Run a sync client's reaction immediately after a real move or rename.

    Args:
        monkeypatch: Fixture for the test.
        path: The source name to react to.
        action: What the client does once the file has moved.
    """
    rename = cleanup.rename_without_replacing

    def move_then_react(source: Path, target: Path) -> None:
        """Move for real, then react when the selected source name is free."""
        rename(source, target)
        if source == path:
            action()

    monkeypatch.setattr(cleanup, "rename_without_replacing", move_then_react)


def _manifest(backup: Path) -> dict[str, Any]:
    """Read the manifest of a backup folder."""
    manifest: dict[str, Any] = json.loads((backup / "manifest.json").read_text(encoding="utf-8"))
    return manifest


def _journal(backup: Path) -> list[dict[str, Any]]:
    """Read the journal of a backup folder: one record per line."""
    with (backup / "journal.jsonl").open(encoding="utf-8", newline="\n") as journal:
        return [json.loads(line) for line in journal]


def _fail_listing_of(monkeypatch: pytest.MonkeyPatch, folder: Path) -> Callable[[], None]:
    """Make `os.listdir` fail for one folder, as missing rights would, once the test says so.

    Args:
        monkeypatch: Fixture that replaces `os.listdir` for the test.
        folder: The only folder the replacement fails for; any other works as before.

    Returns:
        Callable[[], None]: Call it to make the listing of `folder` fail from then on.
    """
    real_listdir = os.listdir
    failing: list[bool] = []

    def listdir_unless_denied(path: str | os.PathLike[str] = ".") -> list[str]:
        """List a folder for real, unless the test made the listing of `folder` fail.

        Args:
            path: The folder to list.

        Returns:
            list[str]: The names in it.

        Raises:
            PermissionError: For `folder`, once the test has made it fail.
        """
        if failing and Path(path) == folder:
            raise PermissionError(13, "Permission denied", str(path))
        return real_listdir(path)

    monkeypatch.setattr(os, "listdir", listdir_unless_denied)
    return lambda: failing.append(True)


def _list_a_name_that_is_not_there(
    monkeypatch: pytest.MonkeyPatch, folder: Path, name: str, error: type[OSError] | None
) -> None:
    """Make `os.listdir` list `name` for one folder, as if the file had vanished since.

    Args:
        monkeypatch: Fixture that replaces `os.listdir` and `os.stat` for the test.
        folder: The folder whose listing gets the extra name.
        name: The name that is listed and not there.
        error: What looking at `name` fails with instead of "missing", or None to leave it
            missing.
    """
    real_listdir, real_stat = os.listdir, os.stat

    def listdir_with_the_name(path: str | os.PathLike[str] = ".") -> list[str]:
        """List a folder for real, and add `name` for `folder`.

        Args:
            path: The folder to list.

        Returns:
            list[str]: The names in it.
        """
        names = real_listdir(path)
        return [*names, name] if Path(path) == folder else names

    def stat_unless_denied(path: str | os.PathLike[str], **kwargs: Any) -> os.stat_result:
        """Stat for real, except that `name` fails with `error`.

        Args:
            path: The path to stat.
            **kwargs: Passed on to `os.stat`.

        Returns:
            os.stat_result: What `os.stat` returns.

        Raises:
            OSError: For `name`, with the kind of error given.
        """
        if error is not None and Path(path) == folder / name:
            raise error(13, "Permission denied", str(path))
        return real_stat(path, **kwargs)

    monkeypatch.setattr(os, "listdir", listdir_with_the_name)
    monkeypatch.setattr(os, "stat", stat_unless_denied)


def _names_are_case_sensitive(folder: Path) -> bool:
    """Say whether a file system tells `probe` from `PROBE`, as Linux does and Windows does not.

    Args:
        folder: An existing folder on the file system to test; the probe file is removed again.

    Returns:
        bool: True when two names that differ only in capitals are two files.
    """
    probe = folder / "case-probe"
    probe.write_text("", encoding="utf-8")
    try:
        return not (folder / "CASE-PROBE").exists()
    finally:
        probe.unlink()


def _skip_unless_names_ignore_case(folder: Path) -> None:
    """Skip the test where `X.md` and `x.md` are two files, as on Linux.

    Args:
        folder: An existing folder on the file system to test.
    """
    if _names_are_case_sensitive(folder):
        pytest.skip("needs a file system that ignores case in names, such as NTFS or APFS")


def _after_backup_check(monkeypatch: pytest.MonkeyPatch, action: Callable[[], object]) -> None:
    """Run `action` once, right after `apply_cleanup` has checked the backup folder.

    That is the gap in which a second run can pass the same check and take the folder.

    Args:
        monkeypatch: Fixture that wraps `check_backup_dir` for the test.
        action: What the second run does in the gap.
    """
    ran: list[bool] = []

    def check_then_react(root: Path, backup_dir: Path) -> None:
        """Check the backup folder for real, then let the second run act, the first time only.

        Args:
            root: The scanned folder.
            backup_dir: The backup folder.
        """
        check_backup_dir(root, backup_dir)
        if not ran:
            ran.append(True)
            action()

    monkeypatch.setattr(cleanup, "check_backup_dir", check_then_react)


def _copies_without_plain_file(folder: Path, name: str) -> list[Path]:
    """Create copies 1 and 2 of `name` with growing content, and no plain file.

    Args:
        folder: Folder to create the files in.
        name: Plain file name such as ``"x.md"``, whose plain file is not created.

    Returns:
        list[Path]: The two copies, copy 1 first; their content is ``"x1"`` and ``"x22"``.
    """
    plain, *copies = _ladder(folder, name, ["unused", "x1", "x22"])
    plain.unlink()
    return copies


def _stand_in_c_library(
    monkeypatch: pytest.MonkeyPatch,
    platform: str,
    function: str | None,
    *,
    no_replace_flag: int = 0,
    error: int = 0,
    loadable: bool = True,
) -> None:
    """Make `rename_without_replacing` run as on Linux or macOS, with a stand-in C library.

    Args:
        monkeypatch: Fixture that replaces `sys.platform` and the `ctypes` functions for the test.
        platform: ``"linux"`` or ``"darwin"``, whichever the test runs as.
        function: Name of the library's no-replace rename, ``"renameat2"`` or ``"renamex_np"``, or
            None for a C library that lacks it.
        no_replace_flag: The flag that makes the stand-in refuse to replace a file, as the
            kernel does. Without it, the stand-in replaces an existing file, as `os.rename`
            does on those systems.
        error: When given, the stand-in does nothing and fails with this error number, as a kernel
            or file system that does not support the call does.
        loadable: False for a process whose C library cannot be loaded, which makes `ctypes.CDLL`
            raise `OSError`.
    """
    last_error = [0]

    def rename_as_the_kernel_does(*args: Any) -> int:
        """Rename like the system call: the old and new path are the two `bytes` arguments.

        Args:
            *args: The call's arguments, with the flags last.

        Returns:
            int: 0 when renamed, -1 when it failed with `last_error`.
        """
        old, new = (os.fsdecode(arg) for arg in args if isinstance(arg, bytes))
        if error:
            last_error[0] = error
            return -1
        if args[-1] & no_replace_flag and os.path.lexists(new):
            last_error[0] = errno.EEXIST
            return -1
        os.replace(old, new)
        return 0

    library = types.SimpleNamespace(**({function: rename_as_the_kernel_does} if function else {}))

    def load_the_library(*_args: object, **_kwargs: object) -> types.SimpleNamespace:
        """Load the stand-in library, or fail as a process that cannot be `dlopen`ed does.

        Returns:
            types.SimpleNamespace: The library.

        Raises:
            OSError: When the test says the library cannot be loaded.
        """
        if not loadable:
            raise OSError("cannot dlopen the process")
        return library

    monkeypatch.setattr(sys, "platform", platform)
    monkeypatch.setattr(ctypes, "CDLL", load_the_library)
    monkeypatch.setattr(ctypes, "get_errno", lambda: last_error[0])


def _growing(count: int, prefix: str = "line") -> list[str]:
    """Return `count` contents where each one adds a line to the previous one.

    Args:
        count: Number of contents (plain file plus copies).
        prefix: Text that starts every line, to tell groups apart.

    Returns:
        list[str]: Contents for the plain file and copies 1..count-1, a clear group.
    """
    return ["".join(f"{prefix} {i}\n" for i in range(n + 1)) for n in range(count)]


def _check(root: Path, accepted: Mapping[str, Review] | None = None) -> FolderReport:
    """Scan and check `root`.

    Args:
        root: Folder to check.
        accepted: Review decisions by relative group path.

    Returns:
        FolderReport: The report.
    """
    return check_folder(scan_folder(root), accepted=accepted or {})


def _accept(root: Path, relative: str) -> dict[str, Review]:
    """Review one group as it is now and return the acceptance for it.

    Args:
        root: The scanned folder.
        relative: The group's relative path.

    Returns:
        dict[str, Review]: The ordinary acceptance for the group.
    """
    report = _check(root)
    group = next(g for g in report.groups if g.group.relative_to(root) == relative)
    return {relative: Review(fingerprint(group.contents))}


def _sha(path: Path) -> str:
    """Return the SHA-256 of a file."""
    return hashlib.sha256(path.read_bytes()).hexdigest()
