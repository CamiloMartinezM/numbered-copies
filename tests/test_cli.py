"""Tests for the command line, run through the real cyclopts app."""

import json
import os
import re
from pathlib import Path

import pytest
from cyclopts import CycloptsError
from rich.prompt import Confirm

from numbered_copies.cli import app
from numbered_copies.copies import scan_folder
from numbered_copies.rules import check_folder, fingerprint

T0 = 1_700_000_000 * 10**9  # a fixed modification time in nanoseconds


@pytest.fixture
def root(tmp_path: Path) -> Path:
    """A scanned folder kept apart from backup and report files."""
    folder = tmp_path / "synced"
    folder.mkdir()
    return folder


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

    assert _run("scan", root) == 0
    assert "a.md" in capsys.readouterr().out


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


def test_check_write_flagged_says_which_groups_cannot_be_accepted(
    root: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The count of written groups separates the ones that fail rule 9."""
    _ladder(root, "e.md", ["", ""])
    _ladder(root, "bad.md", ["longer text", "short"])
    flagged = tmp_path / "flagged.txt"

    assert _run("check", root, "--write-flagged", flagged) == 2

    out = " ".join(capsys.readouterr().out.split())
    assert "2 flagged group(s) written" in out
    assert "1 of them cannot be accepted (rule 9)" in out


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


def test_diff_keeps_latex_backslashes(root: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """`--diff` prints lines literally, including LaTeX line breaks ending in two backslashes."""
    _ladder(root, "m.md", ["x\ny \\\\\n", "x\nz \\\\\n"])

    _run("check", root, "--diff")

    lines = capsys.readouterr().out.splitlines()
    assert "-y \\\\" in lines
    assert "+z \\\\" in lines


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
    assert all(p.exists() for p in paths)

    accepted = _run("clean", root, "--apply", "--yes", "--backup-dir", tmp_path / "bk2")
    assert accepted == 0
    assert sorted(p.name for p in root.iterdir()) == ["a.md"]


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


def test_folder_must_exist(tmp_path: Path) -> None:
    """A folder that does not exist is a usage error."""
    with pytest.raises(CycloptsError):
        _run("check", tmp_path / "missing")


def _run(*tokens: str | Path) -> int:
    """Run the CLI with `tokens` and return the command's exit code.

    Args:
        *tokens: Command-line tokens.

    Returns:
        int: The exit code the command returned.
    """
    result = app([str(t) for t in tokens], result_action="return_value", exit_on_error=False)
    assert isinstance(result, int)
    return result


def _ladder(folder: Path, name: str, contents: list[str]) -> list[Path]:
    """Create a plain file and copies 1..n with the given contents and increasing times.

    Args:
        folder: Folder to create the files in.
        name: Plain file name such as ``"a.md"``.
        contents: Content per copy number, starting with the plain file.

    Returns:
        list[Path]: The created files, plain file first.
    """
    stem, dot, ext = name.rpartition(".")
    paths = []
    for number, content in enumerate(contents):
        path = folder / (name if number == 0 else f"{stem} ({number}){dot}{ext}")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8", newline="")
        mtime = T0 + number * 10 * 10**9
        os.utime(path, ns=(mtime, mtime))
        paths.append(path)
    return paths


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
