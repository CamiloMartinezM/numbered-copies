"""Tests for the command line, run through the real cyclopts app."""

import io
import json
import os
import re
from pathlib import Path

import pytest
from cyclopts import CycloptsError
from rich.prompt import Confirm

from numbered_copies.cli import app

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
