"""Exercise review-trash with synthetic exports and disposable local notes."""

import hashlib
import io
import json
import os
import sys
from pathlib import Path

import pytest

from numbered_copies import cleanup, review_trash, trash_exports
from tests import manifests
from tests.helpers import before_first_call, deny_path, make_folder_link, run_cli, tree_contents

_LOCAL = "local_is_deleted_thus_also_delete_remote"
_REMOTE = "remote_is_deleted_thus_also_delete_local"
_PULL = "remote_is_created_then_pull"
_FILE_PULLS = (
    _PULL,
    "remote_is_modified_then_pull",
    "conflict_created_then_keep_remote",
    "conflict_modified_then_keep_remote",
)
_NOTE = "Notes/a.md"
_COPY = "Notes/a (1).md"
_DIGEST = hashlib.sha256(b"reviewed").hexdigest()
_ROW = {"id": "unique", "name": "a.md", "trashed": True, "path": _NOTE, "sha256Checksum": _DIGEST}


@pytest.fixture
def trees(tmp_path: Path) -> tuple[Path, Path, Path]:
    """Make disjoint trees with the same basename in another folder."""
    vault, mirror = tmp_path / "vault", tmp_path / "mirror"
    vault.mkdir()
    mirror.mkdir()
    (mirror / "a.md").write_bytes(b"unrelated")
    return vault, mirror, tmp_path / "backup"


@pytest.mark.parametrize("side", ["mirror", "vault"])
def test_review_and_quarantine_one_return(
    trees: tuple[Path, Path, Path], side: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """A later pull and plain-name plan can explain survivors on either side."""
    vault, mirror, backup = trees
    _write(mirror / _COPY)
    _write(vault / _NOTE)
    plans = _plans(backup.parent, _plan(_PULL, 2), _plan(_LOCAL, 1))
    path = f"mirror/{_COPY}" if side == "mirror" else f"vault/{_NOTE}"
    source = backup.parent / path
    other = vault / _NOTE if side == "mirror" else mirror / _COPY
    args = ("--sync-plans", plans, "--quarantine", path, "--sha256", _DIGEST)
    assert _run(trees, *args, "--yes", "--backup-dir", backup) == 0
    out = capsys.readouterr().out
    assert "possible return" in out
    assert "Dry run" in out
    assert out.index("local missing, planned remote removal") < out.index("later planned pull")
    assert path in out
    assert _DIGEST in out
    assert source.exists()
    assert not backup.exists()
    assert _apply(trees, *args) == 0
    assert not source.exists()
    assert other.read_bytes() == b"reviewed"
    manifest = json.loads((backup / "manifest.json").read_bytes())
    assert manifest["from"] == manifest["source"] == str(source)
    assert manifest["sha256"] == _DIGEST
    assert Path(manifest["to"]).is_relative_to(backup / "originals")
    assert Path(manifest["backup"]).is_relative_to(backup / "files")
    assert (
        Path(manifest["to"]).read_bytes() == Path(manifest["backup"]).read_bytes() == b"reviewed"
    )


def test_whole_group_is_reported_but_only_one_copy_moves(
    trees: tuple[Path, Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    """Reviewing a single survivor neither cleans the group nor touches another folder."""
    _, mirror, backup = trees
    _write(mirror / _COPY)
    _write(mirror / _NOTE, b"plain")
    _write(mirror / "Notes/a (2).md", b"latest")
    args = ("--sync-plans", _plans(backup.parent, _plan(_LOCAL)), "--sha256", _DIGEST)
    assert _apply(trees, *args, "--quarantine", "mirror/a.md") == 2
    assert _apply(trees, *args, "--quarantine", f"mirror/{_COPY}") == 0
    out = capsys.readouterr().out
    assert "mirror/Notes/a (2).md" in out
    assert hashlib.sha256(b"latest").hexdigest() in out
    assert (mirror / _NOTE).read_bytes() == b"plain"
    assert (mirror / "Notes/a (2).md").read_bytes() == b"latest"
    assert (mirror / "a.md").read_bytes() == b"unrelated"


def test_possible_loss_names_and_restores_only_the_missing_copy(
    trees: tuple[Path, Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    """Keep the live plain file on both sides when restoring copy 1 from local trash."""
    vault, mirror, backup = trees
    _write(vault / _NOTE, b"plain")
    _write(mirror / _NOTE, b"plain")
    trash = vault / ".trash" / _COPY
    _write(trash)
    before = tree_contents(vault, mirror)
    plans = _plans(backup.parent, _plan(_REMOTE, path=_COPY))
    args = ("--sync-plans", plans, "--sha256", _DIGEST)

    assert _run(trees, *args, "--restore", _COPY) == 0
    out = capsys.readouterr().out
    assert f"possible loss  no exact live vault note  {_COPY}" in out.splitlines()
    assert f"vault/{_NOTE}  sha256" in out
    assert f"Restore vault/{_COPY} from {trash}" in out
    assert tree_contents(vault, mirror) == before
    assert not backup.exists()

    assert _apply(trees, *args, "--restore", _NOTE) == 2
    assert tree_contents(vault, mirror) == before
    assert not backup.exists()

    assert _apply(trees, *args, "--restore", _COPY) == 0
    assert tree_contents(vault, mirror) == {**before, vault / _COPY: b"reviewed"}
    assert (backup / "files" / _COPY).read_bytes() == b"reviewed"


def test_possible_loss_lists_only_absent_vault_paths_in_sorted_order(
    trees: tuple[Path, Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    """Combine mapped and planned losses without treating a missing name as a source."""
    vault, mirror, backup = trees
    plain = "Notes/[red]a.md"
    first, second = "Notes/[red]a (10).md", "Notes/[red]a (2).md"
    _write(vault / plain)
    _write(mirror / first)
    before = tree_contents(vault, mirror)
    plans = _plans(backup.parent, _plan(_REMOTE, path=second), _plan(_REMOTE, 2, path=plain))
    drive = backup.parent / "trash.json"
    row = {**_ROW, "path": first, "name": Path(first).name}
    drive.write_text(json.dumps({"files": [row]}))
    args = ("--sync-plans", plans, "--drive-trash", drive)

    assert _apply(trees, *args, "--restore", first, "--sha256", _DIGEST) == 2
    lines = capsys.readouterr().out.splitlines()
    assert [line for line in lines if line.startswith("possible loss")] == [
        f"possible loss  no exact live vault note  {first}, {second}"
    ]
    assert tree_contents(vault, mirror) == before
    assert not backup.exists()


def test_planned_local_removal_and_later_pull_preserve_local_trash(
    trees: tuple[Path, Path, Path],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A planned re-download proves neither a local removal nor a subsequent recovery."""
    vault, mirror, backup = trees
    trash = vault / ".trash" / _NOTE
    _write(trash)
    _write(mirror / _NOTE)
    plans = _plans(backup.parent, _plan(_PULL, 2), _plan(_REMOTE))
    args = ("--sync-plans", plans, "--sha256", _DIGEST)
    assert _apply(trees, *args, "--quarantine", f"mirror/{_NOTE}") == 2
    assert _run(trees, *args, "--restore", _NOTE) == 0
    out = capsys.readouterr().out
    assert f"possible loss  no exact live vault note  {_NOTE}" in out.splitlines()
    for text in (
        "planned local removal",
        "later planned pull",
        f"vault/.trash/{_NOTE}",
    ):
        assert text in out
    assert not backup.exists()
    assert not (vault / "Notes").exists()
    events = manifests.observe_writes(monkeypatch, backup)
    assert _apply(trees, *args, "--restore", _NOTE) == 0
    snapshot, staged = backup / "files" / _NOTE, backup / "staged" / _NOTE
    expected = {
        "action": "restore",
        "source": str(trash),
        "sha256": _DIGEST,
        "backup": str(snapshot),
        "create": [str(vault / "Notes")],
        "from": str(staged),
        "to": str(vault / _NOTE),
        "evidence": {str(plans): hashlib.sha256(plans.read_bytes()).hexdigest()},
    }
    contents = (backup / "manifest.json").read_bytes()
    assert json.loads(contents.decode("utf-8")) == expected
    assert events == [contents, backup, snapshot, staged]
    assert snapshot.read_bytes() == trash.read_bytes() == b"reviewed"
    assert (vault / _NOTE).read_bytes() == (mirror / _NOTE).read_bytes() == b"reviewed"
    assert _run(trees, *args, "--restore", _NOTE) == 2


def test_sync_plans_separate_live_notes_from_dry_labels_in_time_order() -> None:
    """Keep the original dry labels and sort each list by time, then by spelling."""
    text = _export(
        _plan(_PULL, 3, trigger="auto"),
        _plan(_LOCAL, 2, path="odd\nname.png", trigger="dry"),
        _plan(_REMOTE, 2),
        _plan(_PULL, 2, path=".trash/a.md", trigger="dry"),
        _plan(_LOCAL, 2, path=_COPY),
        _plan(_LOCAL, 1, trigger="dry"),
    )
    plans = trash_exports.sync_plans(text)
    assert plans.active == [
        trash_exports.Plan(1700000000002, _COPY, "manual", _LOCAL),
        trash_exports.Plan(1700000000002, _NOTE, "manual", _REMOTE),
        trash_exports.Plan(1700000000003, _NOTE, "auto", _PULL),
    ]
    assert plans.dry == [
        trash_exports.Plan(1700000000001, _NOTE, "dry", _LOCAL),
        trash_exports.Plan(1700000000002, ".trash/a.md", "dry", _PULL),
        trash_exports.Plan(1700000000002, "odd\nname.png", "dry", _LOCAL),
    ]


@pytest.mark.parametrize("pull", _FILE_PULLS)
@pytest.mark.parametrize(
    ("deletion", "finding"), [(_LOCAL, "possible return"), (_REMOTE, "possible loss")]
)
def test_file_pull_timing_for_the_exact_note(
    trees: tuple[Path, Path, Path],
    pull: str,
    deletion: str,
    finding: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Keep earlier, numbered and dry pulls separate from the later proposal."""
    vault, mirror, backup = trees
    _write(mirror / _NOTE)
    plans = _plans(
        backup.parent,
        _plan(pull, 4, trigger="dry"),
        _plan(pull, 3),
        _plan(pull, 3, path=_COPY),
        _plan(deletion, 2),
        _plan("conflict_modified_then_keep_local", 2),
        _plan("folder_existed_remote_then_also_create_local", 2, path="Other/"),
        _plan(pull, 1),
    )
    assert _run(trees, "--sync-plans", plans) == 0
    out = capsys.readouterr().out
    assert "Plans prove neither execution nor intent" in out
    assert finding in out
    assert "Other/" not in out
    assert f"1700000000001 manual  {_NOTE}  planned pull" in out
    assert f"1700000000003 manual  {_NOTE}  later planned pull" in out
    assert f"manual  {_COPY}  planned pull" in out
    assert f"dry  {_NOTE}  planned pull (ignored)" in out
    assert not (vault / _NOTE).exists()

    _plans(backup.parent, _plan(deletion, trigger="dry"), _plan(pull, 2))
    assert _run(trees, "--sync-plans", plans) == 0
    out = capsys.readouterr().out
    assert finding not in out
    assert "later planned pull" not in out


@pytest.mark.parametrize("pull", _FILE_PULLS)
@pytest.mark.parametrize(
    ("deletion", "option", "name"),
    [(_LOCAL, "--quarantine", f"mirror/{_NOTE}"), (_REMOTE, "--restore", _NOTE)],
)
def test_simultaneous_file_pull_blocks_recovery_unless_dry(
    trees: tuple[Path, Path, Path],
    pull: str,
    deletion: str,
    option: str,
    name: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Block recovery when active plans propose a pull and deletion at the same time.

    Dry pulls add only ignored lines to the preview and allow recovery. A
    simultaneous active pull for the same note must leave both trees unchanged
    and create no backup.

    Args:
        trees: Vault, mirror and proposed backup folder.
        pull: File pull decision used in both dry and active plans.
        deletion: Plan decision reporting a local or remote deletion.
        option: Quarantine the mirror note for a local deletion or restore the
            missing vault note for a remote deletion.
        name: Mirror-prefixed quarantine path or vault-relative restore path.
        capsys: Capture the preview, ignored pulls and conflicting decisions.
    """
    vault, mirror, backup = trees
    _write(mirror / _NOTE)
    _write(vault / ".trash" / _NOTE)

    before = tree_contents(vault, mirror)
    plans = _plans(backup.parent, _plan(deletion))
    args = ("--sync-plans", plans, option, name, "--sha256", _DIGEST)
    assert _run(trees, *args) == 0
    baseline = capsys.readouterr().out.splitlines()

    notes = (_NOTE, "Other.md", ".obsidian/ignored.md", ".trash/ignored.md")
    paths = (*notes, "Screen\u202fshot.png", "odd\nname.md")
    dry = [_plan(pull, path=path, trigger="dry") for path in paths]
    _plans(backup.parent, _plan(deletion), *dry)
    assert _run(trees, *args) == 0
    out = capsys.readouterr().out
    for path in notes:
        assert f"dry  {path}  planned pull (ignored)" in out
    assert r"Screen\u202fshot.png" in out
    assert r"odd\nname.md" in out
    assert [line for line in out.splitlines() if not line.endswith("(ignored)")] == baseline
    assert tree_contents(vault, mirror) == before
    assert not backup.exists()

    _plans(backup.parent, _plan(deletion), *dry, _plan(pull))
    assert _apply(trees, *args) == 2
    out = capsys.readouterr().out
    assert "different decisions at the same time" in out
    assert "later planned pull" not in out
    assert tree_contents(vault, mirror) == before
    assert not backup.exists()

    _plans(backup.parent, _plan(deletion), *dry)
    assert _apply(trees, *args) == 0
    assert f"dry  {_NOTE}  planned pull (ignored)" in capsys.readouterr().out


def test_active_plans_validate_names_before_skipping_attachments(
    trees: tuple[Path, Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    """Unsafe basenames and protected notes in active plans block even an unrelated restore."""
    vault, mirror, backup = trees
    _write(vault / ".trash" / _NOTE)
    before = tree_contents(vault, mirror)
    plans = _plans(backup.parent, _plan(_REMOTE), _plan(_PULL, path="Screen shot.png"))
    args = ("--sync-plans", plans, "--restore", _NOTE, "--sha256", _DIGEST)
    assert _run(trees, *args) == 0
    assert "Screen shot.png" not in capsys.readouterr().out
    assert tree_contents(vault, mirror) == before

    for path, error in (
        (".obsidian/ignored.md", "Expected a live note path"),
        (".trash/ignored.md", "Expected a live note path"),
        ("_debug_remotely_save/ignored.md", "Expected a live note path"),
        ("Screen\u202fshot.png", "Unsafe name"),
    ):
        _plans(backup.parent, _plan(_REMOTE), _plan(_PULL, path=path))
        assert _apply(trees, *args) == 2
        assert error in capsys.readouterr().out
        assert tree_contents(vault, mirror) == before
        assert not backup.exists()


@pytest.mark.parametrize("invalid", [{"key": "other.md"}, {"decision": ""}, {"change": False}])
def test_malformed_dry_entry_still_blocks_review(
    trees: tuple[Path, Path, Path], invalid: dict[str, object]
) -> None:
    """A dry trigger never excuses a malformed proposal in the export."""
    vault, mirror, backup = trees
    _write(mirror / _NOTE)
    before = tree_contents(vault, mirror)
    dry = _plan(_PULL, trigger="dry")
    dry["photo.png"] = {"key": "photo.png", "decision": _PULL, "change": True, **invalid}
    plans = _plans(backup.parent, _plan(_LOCAL), dry)
    args = ("--sync-plans", plans, "--quarantine", f"mirror/{_NOTE}", "--sha256", _DIGEST)
    assert _apply(trees, *args) == 2
    assert tree_contents(vault, mirror) == before
    assert not backup.exists()


@pytest.mark.parametrize("decision", [_LOCAL, _REMOTE, *_FILE_PULLS])
@pytest.mark.parametrize("trigger", ["manual", "dry"])
@pytest.mark.parametrize(
    "change", [{"change": True}, {"change": False}, {}], ids=["true", "false", "absent"]
)
def test_file_decisions_on_folder_keys_are_invalid(
    decision: str, trigger: str, change: dict[str, bool]
) -> None:
    """A trailing slash contradicts a file decision regardless of the change flag."""
    plan = _plan(_LOCAL, trigger=trigger)
    key = f"{_NOTE}/"
    plan[key] = {"key": key, "decision": decision, **change}
    with pytest.raises(ValueError, match="folder key"):
        trash_exports.sync_plans(_export(plan))


@pytest.mark.parametrize(
    "entry",
    [
        None,
        {"key": "notes/", "decision": "folder_to_skip"},
        {"key": "Notes/"},
        {"key": "Notes/", "decision": ""},
        {"key": "Notes/", "decision": True},
    ],
)
def test_folder_entries_need_a_matching_key_and_decision(entry: object) -> None:
    """Even ignored folders must be well-formed entries in a dry plan."""
    plan = _plan(_PULL, trigger="dry")
    plan["Notes/"] = entry
    with pytest.raises(ValueError, match="Invalid sync plan"):
        trash_exports.sync_plans(_export(plan))


@pytest.mark.parametrize("trigger", ["manual", "dry"])
def test_folder_actions_and_unknown_decisions_are_ignored(trigger: str) -> None:
    """Folder changes, skips and the no-op without change supply no file evidence."""
    plan = _plan("unknown", path="Other/", trigger=trigger)
    for key, decision, change in (
        ("New/", "folder_to_be_created", True),
        ("Old/", "folder_to_be_deleted_on_local", True),
        ("Skipped/", "folder_to_skip", False),
    ):
        plan[key] = {"key": key, "decision": decision, "change": change}
    plans = trash_exports.sync_plans(_export(plan))
    assert plans.active == plans.dry == []


@pytest.mark.parametrize(
    ("deletion", "option", "name"),
    [(_LOCAL, "--quarantine", f"mirror/{_NOTE}"), (_REMOTE, "--restore", _NOTE)],
)
@pytest.mark.parametrize(("decision", "trigger"), [(_PULL, "manual"), (_LOCAL, "dry")])
def test_file_decision_on_folder_key_blocks_recovery_before_confirmation(
    trees: tuple[Path, Path, Path],
    deletion: str,
    option: str,
    name: str,
    decision: str,
    trigger: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Refuse the entire export when a folder key carries a file decision.

    Refusal precedes confirmation, leaves both trees unchanged and creates no backup.

    Args:
        trees: The vault, mirror and proposed backup folder.
        deletion: The valid plan's local deletion for quarantine or remote deletion for restore.
        option: The requested quarantine or restore action.
        name: The selected mirror path for quarantine or vault-relative path for restore.
        decision: The file pull or deletion incorrectly attached to a folder key.
        trigger: Whether the invalid proposal came from a manual run or a dry run.
        capsys: Captures the refusal and any unexpected confirmation prompt.
    """
    vault, mirror, backup = trees
    _write(mirror / _NOTE)
    _write(vault / ".trash" / _NOTE)
    before = tree_contents(vault, mirror)
    invalid = _plan(decision, path=f"{_NOTE}/", trigger=trigger)
    plans = _plans(backup.parent, _plan(deletion), invalid)
    args = ("--sync-plans", plans, option, name, "--sha256", _DIGEST)
    assert _run(trees, *args, "--apply", "--backup-dir", backup) == 2
    out = capsys.readouterr().out
    assert "folder key" in out
    assert f"{_NOTE}/" in out
    assert "Apply this one decision?" not in out
    assert tree_contents(vault, mirror) == before
    assert not backup.exists()


def test_local_evidence_without_history_is_uncertain(
    trees: tuple[Path, Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    """List plain and lone files separately and never turn a trash match into approval."""
    vault, mirror, backup = trees
    _write(vault / ".trash" / _NOTE)
    _write(mirror / ".trash/hidden.md")
    _write(mirror / _COPY)
    _write(vault / "nested/.trash/hidden.md")
    _write(vault / ".obsidian/plugins/hidden.md")
    _write(vault / "_debug_remotely_save/hidden.md")
    _write(vault / "identical.md")
    _write(mirror / "identical.md")
    _write(vault / "single.MD")
    _write(vault / "photo.jpg")
    assert _run(trees) == 0
    out = capsys.readouterr().out
    for text in ("uncertain", "vault/single.MD", "mirror/a.md", f"mirror/{_COPY}", _DIGEST):
        assert text in out
    for text in ("possible return", "possible loss", "hidden.md", "photo.jpg", "identical.md"):
        assert text not in out
    empty = backup.parent / "empty.md"
    empty.write_bytes(b"No sync plans history found")
    assert (
        _apply(
            trees, "--sync-plans", empty, "--quarantine", f"mirror/{_COPY}", "--sha256", _DIGEST
        )
        == 2
    )
    assert not backup.exists()
    assert _apply(trees, "--restore", _NOTE, "--sha256", _DIGEST) == 0


@pytest.mark.parametrize(
    ("note", "planned", "exit_code"),
    [
        ("Holiday (999).md", "Holiday.md", 0),
        ("Holiday (1000).md", "Holiday.md", 2),
        ("Holiday (1000).md", "Holiday (1000).md", 0),
    ],
)
def test_quarantine_preview_at_copy_number_cutoff(
    trees: tuple[Path, Path, Path],
    note: str,
    planned: str,
    exit_code: int,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A plain-name plan covers copy 999, while 1000 requires its exact name."""
    vault, mirror, backup = trees
    _write(vault / "a.md", b"unrelated")
    _write(mirror / note)
    plans = _plans(backup.parent, _plan(_LOCAL, path=planned))
    evidence = plans.read_bytes()
    before = tree_contents(vault, mirror)

    args = ("--sync-plans", plans, "--quarantine", f"mirror/{note}", "--sha256", _DIGEST)
    assert _run(trees, *args, "--backup-dir", backup) == exit_code
    if exit_code == 0:
        expected = f"Quarantine mirror/{note} in originals/{note}"
    else:
        expected = (
            "Refused: Quarantine needs an exact live path and a non-dry plan "
            "where the local note was missing."
        )
    lines = capsys.readouterr().out.splitlines()
    assert [line for line in lines if line.startswith(("Quarantine ", "Refused:"))] == [expected]
    assert tree_contents(vault, mirror) == before
    assert plans.read_bytes() == evidence
    assert not backup.exists()


def test_earlier_pull_and_wrong_number_cannot_explain_a_return(
    trees: tuple[Path, Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    """Keep the plan export, unrelated years and nested numbered names out of a decision."""
    vault, mirror, backup = trees
    plans = _plans(vault, _plan(_LOCAL, 2), _plan(_PULL))
    _write(mirror / "Notes/a (2001).md")
    args = ("--sync-plans", plans, "--sha256", _DIGEST)
    assert _apply(trees, *args, "--quarantine", "mirror/Notes/a (2001).md") == 2
    out = capsys.readouterr().out
    assert "planned pull" in out
    assert "later planned pull" not in out
    assert "vault/plans.md" not in out
    _write(mirror / _COPY)
    _write(mirror / "Notes/a (1) (2).md")
    assert _apply(trees, *args, "--quarantine", f"mirror/{_COPY}") == 2
    assert "conflicting evidence" in capsys.readouterr().out
    assert not backup.exists()


def test_local_missing_plan_blocks_restoring_an_intentionally_removed_candidate(
    trees: tuple[Path, Path, Path],
) -> None:
    """A matching hash and local trash file do not resolve opposite review evidence."""
    vault, _, backup = trees
    _write(vault / ".trash" / _NOTE)
    plans = _plans(backup.parent, _plan(_LOCAL))
    args = ("--restore", _NOTE, "--sha256", _DIGEST, "--sync-plans", plans)
    assert _apply(trees, *args) == 2
    assert not (vault / _NOTE).exists()
    assert not backup.exists()


@pytest.mark.parametrize("action", ["--quarantine", "--restore"])
@pytest.mark.parametrize(
    ("path", "conflict"),
    [
        ("Notes/A (1).md", "ambiguous path spellings"),
        ("Notes/a (1) (2).md", "nested numbered names"),
        (_COPY, "different decisions at the same time"),
    ],
)
def test_only_active_plans_can_block_a_reviewed_action(
    trees: tuple[Path, Path, Path],
    action: str,
    path: str,
    conflict: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A dry pull adds a report line, while the same active pull prevents the move."""
    vault, mirror, backup = trees
    if action == "--quarantine":
        source, selection = mirror / _COPY, f"mirror/{_COPY}"
        plan = _plan(_LOCAL, path=_COPY)
    else:
        source, selection = vault / ".trash" / _COPY, _COPY
        plan = _plan(_REMOTE, path=_COPY)
    _write(source)
    before = tree_contents(vault, mirror)
    plans = _plans(backup.parent, plan)
    args = ("--sync-plans", plans, action, selection, "--sha256", _DIGEST)
    assert _run(trees, *args) == 0
    baseline = capsys.readouterr().out.splitlines()

    _plans(backup.parent, plan, _plan(_PULL, path=path, trigger="dry"))
    assert _run(trees, *args) == 0
    lines = capsys.readouterr().out.splitlines()
    assert any("dry" in line and path in line and "(ignored)" in line for line in lines)
    assert [line for line in lines if not line.endswith("(ignored)")] == baseline

    _plans(backup.parent, plan, _plan(_PULL, path=path))
    assert _apply(trees, *args) == 2
    out = capsys.readouterr().out
    assert f"conflicting evidence  {conflict}" in out
    assert "possible loss" not in out
    assert tree_contents(vault, mirror) == before
    assert not backup.exists()


def test_dry_deletions_do_not_explain_live_notes_or_later_pulls(
    trees: tuple[Path, Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    """A dry deletion leaves an identical pair hidden and a lone note unexplained."""
    vault, mirror, backup = trees
    _write(vault / _NOTE)
    _write(mirror / _NOTE)
    plans = _plans(
        backup.parent,
        _plan(_LOCAL, trigger="dry"),
        _plan(_LOCAL, path="a.md", trigger="dry"),
        _plan(_LOCAL, path="pull.md", trigger="dry"),
        _plan(_PULL, 2, path="pull.md"),
    )
    assert _run(trees, "--sync-plans", plans) == 0
    out = capsys.readouterr().out
    assert out.count("(ignored)") == 3
    assert f"vault/{_NOTE}" not in out
    assert "only observed in mirror  a.md" in out
    assert "planned pull" in out
    assert "later planned pull" not in out


def test_download_needs_one_exact_annotated_row_and_checksum(
    trees: tuple[Path, Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    """IDs, names, times and opaque parent IDs cannot establish a vault path."""
    vault, _, backup = trees
    drive = backup.parent / "trash.json"
    download = backup.parent / "download.md"
    _write(download)
    row = {
        "id": "unmapped",
        "name": "a.md",
        "trashed": True,
        "parents": ["Notes"],
        "trashedTime": "2026-01-03T11:00:00Z",
    }
    args = ("--drive-trash", drive, "--restore", _NOTE, "--sha256", _DIGEST)
    for files in (
        [row],
        [_ROW, {**_ROW, "id": "other"}],
        [{**_ROW, "sha256Checksum": "1" * 64}],
        [{**row, "path": _NOTE}],
    ):
        drive.write_text(json.dumps({"files": files}))
        assert _apply(trees, *args, "--download", download) == 2
    out = capsys.readouterr().out
    for text in (
        "unmapped",
        "2026-01-03T11:00:00Z",
        "trashedTime unknown",
        "conflicting evidence",
    ):
        assert text in out
    drive.write_text(json.dumps({"files": [_ROW, row]}))
    assert _apply(trees, *args) == 2
    assert not backup.exists()
    assert _apply(trees, *args, "--download", download) == 0
    assert (vault / _NOTE).read_bytes() == download.read_bytes() == b"reviewed"


@pytest.mark.parametrize(
    "change",
    [
        "dry",
        "wrong service",
        "truncated",
        "timestamp",
        "mismatched key",
        "no change",
        "duplicate",
        "opposite",
        "same time",
        "unrelated",
        "other folder",
        "traversal",
        "case",
    ],
)
def test_untrusted_or_conflicting_plans_cannot_authorize_quarantine(
    trees: tuple[Path, Path, Path], change: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """A matching name alone never makes a plan usable."""
    _, mirror, backup = trees
    _write(mirror / _COPY)
    plan = _plan(_LOCAL)
    plans = _plans(backup.parent, plan)
    text = plans.read_text()
    if change in {"opposite", "same time"}:
        _plans(backup.parent, plan, _plan(_REMOTE, 2) if change == "opposite" else _plan(_PULL))
    elif change == "truncated":
        plans.write_text(text + "\n```json\n{")
    else:
        old, new = {
            "dry": ("manual", "dry"),
            "wrong service": ("googledrive", "s3"),
            "timestamp": ("1700000000001", "true"),
            "mismatched key": (f'"key": "{_NOTE}"', '"key": "other.md"'),
            "no change": ('"change": true', '"change": false'),
            "duplicate": ('"change": true', '"change": false, "change": true'),
            "unrelated": (_LOCAL, "local_is_modified_then_push"),
            "other folder": (_NOTE, "Other/a.md"),
            "traversal": (_NOTE, "Notes/../Notes/a.md"),
            "case": (_NOTE, "notes/a.md"),
        }[change]
        assert old in text
        plans.write_text(text.replace(old, new))
    assert (
        _apply(
            trees, "--sync-plans", plans, "--quarantine", f"mirror/{_COPY}", "--sha256", _DIGEST
        )
        == 2
    )
    assert not backup.exists()
    assert (mirror / _COPY).exists()
    out = capsys.readouterr().out
    if change in {"opposite", "same time", "case"}:
        assert "conflicting evidence" in out
    if change == "dry":
        assert "dry" in out
        assert "possible return" not in out


@pytest.mark.parametrize(
    "bad",
    [
        {"incompleteSearch": True},
        {"nextPageToken": "more"},
        {"files": [{**_ROW, "trashed": False}]},
        {"files": [{**_ROW, "path": "../a.md"}]},
        {"files": [{**_ROW, "name": "other.md"}]},
        {"files": [_ROW, _ROW]},
        {"files": [{**_ROW, "sha256Checksum": "0" * 64}]},
    ],
)
def test_bad_drive_evidence_blocks_even_local_restore(
    trees: tuple[Path, Path, Path], bad: dict[str, object]
) -> None:
    """Incomplete, malformed or contradictory optional evidence cannot be ignored."""
    vault, _, backup = trees
    _write(vault / ".trash" / _NOTE)
    drive = backup.parent / "trash.json"
    drive.write_text(json.dumps({"files": [_ROW], **bad}))
    assert _apply(trees, "--drive-trash", drive, "--restore", _NOTE, "--sha256", _DIGEST) == 2
    assert not backup.exists()
    assert not (vault / _NOTE).exists()


def test_explicit_decision_hash_backup_and_confirmation_required(
    trees: tuple[Path, Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """No missing, stale, broad or cancelled decision changes a file."""
    vault, mirror, backup = trees
    _write(vault / ".trash" / _NOTE)
    args = ("--restore", _NOTE, "--sha256", _DIGEST)
    monkeypatch.setattr(sys, "stdin", io.StringIO(""))
    assert _run(trees, *args, "--apply", "--backup-dir", backup) == 1
    assert _run(trees, *args, "--apply", "--yes") == 2
    assert _apply(trees) == 2
    assert _apply(trees, "--restore", _NOTE) == 2
    assert _apply(trees, *args, "--quarantine", "mirror/a.md") == 2
    for digest in (_DIGEST[:12], "0" * 64):
        assert _apply(trees, "--restore", _NOTE, "--sha256", digest) == 2
    for path in (vault / "copy", mirror / "copy", backup.parent, backup / ".." / "other"):
        assert _run(trees, *args, "--apply", "--yes", "--backup-dir", path) == 2
    assert not backup.exists()
    assert not (vault / "Notes").exists()


@pytest.mark.parametrize(
    "path",
    [
        "notes/a.md",
        "Notes/./a.md",
        "Notes//a.md",
        "../Notes/a.md",
        "/Notes/a.md",
        "C:Notes/a.md",
        "Notes\\a.md",
        "Notes/a.md.",
        "Notes/a.md:stream",
        ".trash/Notes/a.md",
    ],
)
def test_selection_is_literal(trees: tuple[Path, Path, Path], path: str) -> None:
    """Never canonicalize an unobserved name into a reviewed file."""
    vault, _, backup = trees
    _write(vault / ".trash" / _NOTE)
    assert _apply(trees, "--restore", path, "--sha256", _DIGEST) == 2
    assert not backup.exists()
    assert not (vault / _NOTE).exists()


@pytest.mark.parametrize(
    ("name", "short"),
    [(".trash", "TRASH~1"), (".obsidian", "OBSIDI~1"), ("_debug_remotely_save", "_DEBUG~1")],
)
def test_short_parent_name_cannot_make_protected_notes_live(
    trees: tuple[Path, Path, Path], name: str, short: str
) -> None:
    """A real NTFS short parent name must not let quarantine reach excluded notes."""
    vault, mirror, backup = trees
    note = vault / name / "nested" / _NOTE
    _write(note)
    alias = vault / short / "nested"
    if not alias.exists() or not alias.samefile(note.parents[1]):
        pytest.skip("No NTFS short name on this volume")
    plans = _plans(backup.parent, _plan(_LOCAL))
    args = ("--sync-plans", plans, "--quarantine", f"vault/{_NOTE}", "--sha256", _DIGEST)
    assert _apply((alias, mirror, backup), *args) == 2
    assert note.read_bytes() == b"reviewed"
    assert not backup.exists()


def test_plan_under_a_short_parent_name_cannot_quarantine_itself(
    trees: tuple[Path, Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    """A plan remains evidence when the vault listing spells its parent differently."""
    vault, _, backup = trees
    folder = vault / "Long Folder"
    folder.mkdir()
    alias = vault / "LONGFO~1"
    if not alias.exists() or not alias.samefile(folder):
        pytest.skip("No NTFS short name on this volume")
    name = "Long Folder/plans.md"
    plan = _plan(_LOCAL)
    plan[name] = {"key": name, "decision": _LOCAL, "change": True}
    plans = _plans(folder, plan)
    digest = hashlib.sha256(plans.read_bytes()).hexdigest()
    args = (
        "--sync-plans",
        alias / plans.name,
        "--quarantine",
        f"vault/{name}",
        "--sha256",
        digest,
    )
    assert _apply(trees, *args) == 2
    assert f"vault/{name}" not in capsys.readouterr().out
    assert plans.exists()
    assert not backup.exists()


def test_markdown_exports_are_excluded_from_live_notes(
    trees: tuple[Path, Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    """Read the explicit debug export and omit both evidence files from live matches."""
    vault, _, _ = trees
    debug = vault / "_debug_remotely_save"
    debug.mkdir()
    plans = _plans(debug, _plan(_LOCAL))
    drive = vault / _NOTE
    _write(drive, b'{"files":[]}')
    assert _run(trees, "--sync-plans", plans, "--drive-trash", drive) == 0
    out = capsys.readouterr().out
    assert "planned remote removal" in out
    assert f"vault/{_NOTE}" not in out
    assert "possible return" not in out


@pytest.mark.parametrize(
    ("planned", "expected"),
    [("Notes/Café.MD", 2), ("Notes/CAFE\u0301.MD", 2), ("Notes/Cafe.MD", 0)],
)
def test_restore_checks_spelling_conflicts_and_preserves_the_trash_path(
    trees: tuple[Path, Path, Path], planned: str, expected: int, capsys: pytest.CaptureFixture[str]
) -> None:
    """Alternate plan spellings block a restore while an unrelated note leaves it eligible."""
    vault, _, backup = trees
    note = "Notes/Cafe\u0301.MD"
    trash = vault / ".trash" / note
    _write(trash)
    plans = _plans(backup.parent, _plan(_REMOTE, path=planned))

    assert _run(trees, "--sync-plans", plans, "--restore", note, "--sha256", _DIGEST) == expected
    out = capsys.readouterr().out
    assert f"vault/.trash/{note}  sha256 {_DIGEST}" in out
    assert f"{planned}  remote missing" in out
    if expected == 2:
        assert "conflicting evidence  ambiguous path spellings" in out
    else:
        assert f"Restore vault/{note} from {trash}" in out


@pytest.mark.parametrize("arrival", ["Cafe\u0301.md", "CAFE\u0301.md", "Café.md"])
def test_restore_rechecks_the_target_after_review(
    trees: tuple[Path, Path, Path], arrival: str
) -> None:
    """An exact or equivalent name appearing after review blocks restore selection."""
    vault, mirror, backup = trees
    note = "Cafe\u0301.md"
    _write(vault / "Cafe.md")
    _write(vault / ".trash" / note)
    plans = _plans(backup.parent, _plan(_REMOTE, path=note))
    result = review_trash.review(review_trash.Inputs(vault, mirror, plans, None, None))
    assert note in result.restore

    _write(vault / arrival, b"arrival")
    with pytest.raises(FileExistsError, match="Expected a free path"):
        review_trash.select(result, None, note, _DIGEST, backup)


def test_refuse_occupied_or_aliased_vault_name(
    trees: tuple[Path, Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A missing listing entry does not imply a free path, even for an intermediate folder."""
    vault, _, backup = trees
    _write(vault / ".trash" / _NOTE)
    other = vault / "another.txt"
    other.write_bytes(b"untouched")
    lstat = Path.lstat

    def alias(path: Path) -> os.stat_result:
        """Simulate an unlisted short name on direct lookup."""
        return lstat(other if path == vault / _NOTE else path)

    args = ("--restore", _NOTE, "--sha256", _DIGEST)
    (vault / "notes").mkdir()
    assert _apply(trees, *args) == 2
    (vault / "notes").rmdir()
    (vault / "Notes").mkdir()
    with monkeypatch.context() as patch:
        patch.setattr(Path, "lstat", alias)
        assert _apply(trees, *args) == 2
    (vault / _NOTE).mkdir()
    assert _apply(trees, *args) == 2
    assert other.read_bytes() == b"untouched"
    assert not backup.exists()


def test_incomplete_listing_or_unsafe_entry_never_means_missing(
    trees: tuple[Path, Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Any incomplete tree blocks reporting a loss and acting on another file."""
    vault, mirror, backup = trees
    _write(vault / ".trash" / _NOTE)
    args = (
        "--restore",
        _NOTE,
        "--sha256",
        _DIGEST,
        "--sync-plans",
        _plans(backup.parent, _plan(_REMOTE)),
    )
    for folder in (vault, mirror, vault / ".trash"):
        with monkeypatch.context() as patch:
            deny_path(patch, "iterdir", folder)
            assert _apply(trees, *args) == 2
    assert "possible loss" not in capsys.readouterr().out
    (mirror / "alias.md").hardlink_to(vault / ".trash" / _NOTE)
    assert _apply(trees, *args) == 2
    (mirror / "alias.md").unlink()
    make_folder_link(vault / "Notes", mirror)
    assert _apply(trees, *args) == 2
    assert not backup.exists()
    assert (mirror / "a.md").read_bytes() == b"unrelated"


@pytest.mark.parametrize("failure", manifests.FAILURES)
def test_manifest_failure_stops_restore(
    trees: tuple[Path, Path, Path], monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    """Keep local trash intact and leave the missing destination absent."""
    vault, _, backup = trees
    _write(vault / ".trash" / _NOTE)
    plans = _plans(backup.parent, _plan(_REMOTE))
    args = ("--restore", _NOTE, "--sha256", _DIGEST, "--sync-plans", plans)
    manifests.check_failure(trees, monkeypatch, failure, lambda: _apply(trees, *args))


@pytest.mark.parametrize("change", ["source", "plan", "manifest", "snapshot", "staged", "arrival"])
def test_verify_recovery_and_recheck_after_preparation(
    trees: tuple[Path, Path, Path], change: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Catch changes even after a successful copy or an earlier read of the evidence."""
    vault, _, backup = trees
    (vault / "Notes").mkdir()
    trash = vault / ".trash" / _NOTE
    _write(trash)
    plans = _plans(backup.parent, _plan(_REMOTE))
    copy = cleanup.copy_verified

    def change_after_copy(source: Path, saved: Path, sha256: str | None) -> bool:
        """Change one input after both copies passed their initial verification."""
        verified = copy(source, saved, sha256)
        if saved.is_relative_to(backup / "staged"):
            path = {
                "source": trash,
                "plan": plans,
                "manifest": backup / "manifest.json",
                "snapshot": backup / "files" / _NOTE,
                "staged": saved,
                "arrival": vault / _NOTE,
            }[change]
            path.write_bytes(b"changed")
        return verified

    monkeypatch.setattr(cleanup, "copy_verified", change_after_copy)
    assert _apply(trees, "--restore", _NOTE, "--sha256", _DIGEST, "--sync-plans", plans) == 3
    if change == "arrival":
        assert (vault / _NOTE).read_bytes() == b"changed"
    else:
        assert not (vault / _NOTE).exists()
    assert trash.exists()


@pytest.mark.parametrize("event", ["arrival", "interrupted", "changed", "reappeared"])
def test_exclusive_move_and_manual_recovery(
    trees: tuple[Path, Path, Path],
    event: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """An arrival survives and a stopped move leaves verified bytes and a recovery plan."""
    _, mirror, backup = trees
    _write(mirror / _COPY)
    rename = cleanup.rename_without_replacing

    def move(old: Path, new: Path) -> None:
        """Simulate an arrival just before the move or an interruption just after."""
        record = json.loads((backup / "manifest.json").read_bytes())
        assert Path(record["backup"]).read_bytes() == b"reviewed"
        assert record["from"] == str(old)
        assert record["to"] == str(new)
        if event == "arrival":
            new.write_bytes(b"arrival")
        rename(old, new)
        if event == "interrupted":
            raise KeyboardInterrupt
        (old if event == "reappeared" else new).write_bytes(b"edit")

    monkeypatch.setattr(cleanup, "rename_without_replacing", move)
    args = (
        "--sync-plans",
        _plans(backup.parent, _plan(_LOCAL)),
        "--quarantine",
        f"mirror/{_COPY}",
        "--sha256",
        _DIGEST,
    )
    assert _apply(trees, *args) == (130 if event == "interrupted" else 3)
    out = capsys.readouterr().out
    assert "sync paused" in out
    assert "manifest.json" in out
    assert (backup / "files" / _COPY).read_bytes() == b"reviewed"
    moved = backup / "originals" / _COPY
    if event == "arrival":
        assert moved.read_bytes() == b"arrival"
        assert (mirror / _COPY).read_bytes() == b"reviewed"
    else:
        assert moved.read_bytes() == (b"edit" if event == "changed" else b"reviewed")


def test_arrival_after_restore_preparation_keeps_both_versions(
    trees: tuple[Path, Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exercise the real no-replace operation after creating two missing vault folders."""
    vault, _, backup = trees
    name = "Notes/new/a.md"
    _write(vault / ".trash" / name)
    before_first_call(
        monkeypatch,
        cleanup,
        "rename_without_replacing",
        lambda: (vault / name).write_bytes(b"arrival"),
    )
    assert _apply(trees, "--restore", name, "--sha256", _DIGEST) == 3
    assert (vault / name).read_bytes() == b"arrival"
    assert (vault / ".trash" / name).read_bytes() == b"reviewed"
    assert (backup / "staged" / name).read_bytes() == b"reviewed"


def _write(path: Path, data: bytes = b"reviewed") -> None:
    """Create one synthetic note and its ancestors."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def _plan(
    decision: str, offset: int = 1, *, path: str = _NOTE, trigger: str = "manual"
) -> dict[str, object]:
    """Include ordinary unrelated entries in a Google Drive plan."""
    return {
        "/$@meta": {
            "key": "/$@meta",
            "sideNotes": {
                "version": "20240714 fs version",
                "generateTime": 1700000000000 + offset,
                "service": "googledrive",
                "triggerSource": trigger,
            },
        },
        "Notes/": {"key": "Notes/", "decision": "folder_existed_both_then_do_nothing"},
        "other.md": {"key": "other.md", "decision": "equal", "change": False},
        path: {"key": path, "decision": decision, "change": True},
    }


def _export(*plans: dict[str, object]) -> str:
    """Build the fenced Markdown produced by Export Sync Plans."""
    return "Sync plans found:\n\n" + "".join(f"```json\n{json.dumps(p)}\n```\n\n" for p in plans)


def _plans(root: Path, *plans: dict[str, object]) -> Path:
    """Write a synthetic export for the command."""
    path = root / "plans.md"
    path.write_text(_export(*plans))
    return path


def _run(trees: tuple[Path, Path, Path], *args: str | Path) -> int:
    """Run the public command with both local trees."""
    return run_cli("review-trash", *trees[:2], *args)


def _apply(trees: tuple[Path, Path, Path], *args: str | Path) -> int:
    """Request one confirmed operation with an external backup."""
    return _run(trees, *args, "--apply", "--yes", "--backup-dir", trees[2])
