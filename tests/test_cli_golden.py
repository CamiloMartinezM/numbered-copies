"""Golden test of the command line: what `scan`, `check` and `clean` print for one fixed folder.

The expected output is kept in `tests/golden`. It records what the code printed when the files
were written, so a change that is meant to alter the output rewrites them (see AGENTS.md,
Validation) and their diff is reviewed like any other change.
"""

import json
import os
import re
from pathlib import Path

import pytest
from rich.console import Console, ConsoleDimensions

from numbered_copies.cli import app

T0 = 1_700_000_000 * 10**9  # a fixed modification time in nanoseconds
GOLDEN_DIR = Path(__file__).parent / "golden"
# With this environment variable set to 1, the test rewrites the expected files.
REWRITE_SWITCH = "UPDATE_GOLDEN"
# Wide enough that no table cell wraps and the folder line stays on one line. The height is
# Rich's default and does not change the output.
RENDER_SIZE = ConsoleDimensions(width=200, height=25)
FOLDER_PLACEHOLDER = "<folder>"
# A local-time stamp as `format_time` writes it, and what replaces it (the same length).
TIME_STAMP = re.compile(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}")
TIME_PLACEHOLDER = "YYYY-MM-DD HH:MM:SS"
# Color codes, which the console writes when it detected a color terminal as it was created.
COLOR_CODE = re.compile(r"\x1b\[[0-9;]*m")


@pytest.fixture(autouse=True)
def fixed_rendering(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make Rich draw the same output on every machine.

    The console reads ``FORCE_COLOR`` and ``TTY_COMPATIBLE`` whenever it asks whether it writes
    to a terminal, and a terminal gets the progress bar's cursor codes, so those are cleared.

    The console decides three things once, when the CLI is imported. An exported ``COLUMNS``
    becomes its fixed width, so setting the variable later has no effect. A Windows stdout that
    is not a console (as under pytest's capture) makes it a legacy Windows console, which draws
    other box characters and one column less. A terminal stdout makes it interactive, which
    changes how the progress bar leaves the output. The size and both flags are replaced on the
    class, so the output is the same whatever the shell exports.

    Args:
        monkeypatch: Pytest's monkeypatch fixture.
    """
    monkeypatch.delenv("FORCE_COLOR", raising=False)
    monkeypatch.delenv("TTY_COMPATIBLE", raising=False)
    monkeypatch.setattr(Console, "size", property(lambda _self: RENDER_SIZE))
    for flag in ("legacy_windows", "is_interactive"):
        # The class has no such attribute (only instances do), so `raising` must be off.
        monkeypatch.setattr(
            Console, flag, property(lambda _self: False, lambda _self, _value: None), raising=False
        )


@pytest.fixture
def folder(tmp_path: Path) -> Path:
    """Build the fixed folder the expected files describe.

    Args:
        tmp_path: Pytest's temporary folder.

    Returns:
        Path: The folder, which holds only the files below.

    Notes:
        - ``budget.md``, ``(1)`` and ``(2)``: a clear group.
        - ``docs/plan.md`` and ``(1)``: a clear group in a subfolder.
        - ``photo.png`` and ``(1)`` to ``(3)``: a warned group of differing binary files
          (rule 8, with rules 4 and 5 n/a).
        - ``report.txt`` and ``(1)``: a warned group (rule 8: lines of the plain file are
          missing from the kept copy).
        - ``summary.txt`` and ``(1)``: a flagged group (rule 3: the kept copy is smaller).
        - ``archive (1)``: an empty numbered folder (rule 10).
        - ``todo.txt``: a file that belongs to no group.
        - The groups end at (2), (1), (3), (1) and (1), so rule 1 reports the spread.
    """
    root = tmp_path / "synced"
    png = b"\x89PNG\r\n\x1a\n"
    _ladder(
        root,
        "budget.md",
        [b"Rent: 900\n", b"Rent: 900\nFood: 300\n", b"Rent: 900\nFood: 300\nTravel: 150\n"],
    )
    _ladder(root / "docs", "plan.md", [b"# Plan\n", b"# Plan\n\nShip the first version.\n"])
    _ladder(root, "photo.png", [png + bytes(size) for size in (8, 16, 24, 32)])
    _ladder(root, "report.txt", [b"alpha\nbeta\n", b"alpha\ngamma\ndelta\n"])
    _ladder(root, "summary.txt", [b"The full summary, as first written.\n", b"Short.\n"])
    (root / "archive (1)").mkdir()
    (root / "todo.txt").write_bytes(b"Call the bank.\n")
    return root


def test_scan_output_matches_golden_file(folder: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """`scan` prints the recorded groups table and exits 0."""
    code = _run("scan", folder)

    _check_golden("scan.txt", _transcript(capsys, code, folder))


def test_check_diff_output_matches_golden_file(
    folder: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """`check --diff` prints the recorded rules, groups and diffs, and exits 2."""
    code = _run("check", folder, "--diff")

    _check_golden("check_diff.txt", _transcript(capsys, code, folder))


def test_check_json_output_and_report_match_golden_files(
    folder: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """`check --json` prints the recorded output, writes the recorded report, and exits 2."""
    monkeypatch.chdir(tmp_path)  # so the printed report path is just the name given below

    code = _run("check", folder, "--json", "report.json")

    _check_golden("check_json.txt", _transcript(capsys, code, folder))
    _check_golden("check_json_report.json", _report_text(tmp_path / "report.json", folder))


def test_clean_dry_run_output_matches_golden_file(
    folder: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """`clean` without `--apply` prints the recorded plan and exits 0."""
    # The folder has a flagged group, which a plain `clean` refuses before it plans anything.
    code = _run("clean", folder, "--skip-flagged")

    _check_golden("clean_dry_run.txt", _transcript(capsys, code, folder))


def test_keep_all_review_and_dry_run_match_golden_files(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The review file and mixed plan distinguish separate documents from ordinary copies."""
    folder = tmp_path / "synced"
    _ladder(folder, "budget.md", [b"a\n", b"a\nb\n"])
    _ladder(folder, "notes.md", [b"original\n", b"first\n", b"other\n"])
    review = tmp_path / "review.txt"
    assert _run("check", folder, "--write-flagged", review) == 2
    capsys.readouterr()
    text = review.read_text(encoding="utf-8")
    _check_golden("review.txt", text.replace(str(folder), FOLDER_PLACEHOLDER))
    reviewed = re.sub(r"(?m)^# (?=[0-9a-f]{16}  )", "keep-all ", text)
    review.write_text(reviewed, encoding="utf-8")
    code = _run("clean", folder, "--accept", review)
    _check_golden("clean_keep_all.txt", _transcript(capsys, code, folder))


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


def _ladder(folder: Path, name: str, contents: list[bytes]) -> None:
    """Create a plain file and copies 1..n with the given bytes and increasing times.

    Args:
        folder: Folder to create the files in; it is created when missing.
        name: Plain file name such as ``"a.md"``.
        contents: Bytes per copy number, starting with the plain file.
    """
    stem, dot, ext = name.rpartition(".")
    folder.mkdir(parents=True, exist_ok=True)
    for number, content in enumerate(contents):
        path = folder / (name if number == 0 else f"{stem} ({number}){dot}{ext}")
        path.write_bytes(content)
        mtime = T0 + number * 10 * 10**9
        os.utime(path, ns=(mtime, mtime))


def _transcript(capsys: pytest.CaptureFixture[str], code: int, folder: Path) -> str:
    """Turn what a command printed and its exit code into text that is the same on any machine.

    The scanned folder's path and the local-time stamps are replaced by placeholders. A stamp
    and its placeholder have the same length, so the tables stay aligned. Color codes are
    removed, and so are the trailing spaces Rich pads table titles with, so no expected file
    carries invisible whitespace.

    Args:
        capsys: Pytest's capture fixture, holding the command's output.
        code: The command's exit code.
        folder: The scanned folder.

    Returns:
        str: The output with the placeholders, then a last line with the exit code.
    """
    output = COLOR_CODE.sub("", capsys.readouterr().out)
    output = output.replace(str(folder), FOLDER_PLACEHOLDER)
    lines = [line.rstrip() for line in _mask_times(output).splitlines()]
    return "\n".join([*lines, f"exit code: {code}"]) + "\n"


def _report_text(path: Path, folder: Path) -> str:
    """Read a ``--json`` report and drop or mask what differs between runs and machines.

    The ``folder`` field is masked like the rest, so this first asserts that it names `folder`.

    Args:
        path: The report file.
        folder: The scanned folder.

    Returns:
        str: The report as indented JSON, without the tool version and the check time, with the
            folder paths under a placeholder (and forward slashes) and local-time stamps masked.
    """
    report = json.loads(path.read_text(encoding="utf-8"))
    del report["tool"], report["checked_at"]
    assert report["folder"] == str(folder)  # checked here, because the golden file holds the mask
    report["folder"] = FOLDER_PLACEHOLDER
    report["numbered_dirs"] = [
        f"{FOLDER_PLACEHOLDER}/{Path(numbered).relative_to(folder).as_posix()}"
        for numbered in report["numbered_dirs"]
    ]
    return _mask_times(json.dumps(report, indent=2, ensure_ascii=False)) + "\n"


def _mask_times(text: str) -> str:
    """Replace every local-time stamp in `text` by a placeholder of the same length.

    Args:
        text: Text with stamps such as ``"2023-11-14 23:13:20"``.

    Returns:
        str: The text with ``"YYYY-MM-DD HH:MM:SS"`` in their place.
    """
    return TIME_STAMP.sub(TIME_PLACEHOLDER, text)


def _check_golden(name: str, actual: str) -> None:
    """Compare `actual` with the expected file `name`, or rewrite that file when the switch is set.

    Args:
        name: File name inside `tests/golden`.
        actual: What the code produced.
    """
    path = GOLDEN_DIR / name
    if os.environ.get(REWRITE_SWITCH) == "1":
        path.parent.mkdir(exist_ok=True)
        path.write_text(actual, encoding="utf-8", newline="\n")
        return
    # Text mode turns the CRLF of a checkout with autocrlf into LF, so line endings do not count.
    expected = path.read_text(encoding="utf-8")
    message = f"{name} differs; if the change is intended, rerun with {REWRITE_SWITCH}=1"
    assert actual == expected, message
