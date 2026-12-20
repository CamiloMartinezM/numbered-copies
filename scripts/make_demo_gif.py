"""Draw ``docs/demo.gif``, the animation at the top of README.md.

The animation shows a synced folder with numbered copies, then ``check`` and ``clean`` on it.
The terminal output is real: the script builds the folder in a temporary folder, runs the
command line on it, and draws what it printed, with the temporary folder shown as
``~/Sync/Notes`` and the backup folder as a default one.

Run it from the repository root after a change to what ``check`` or ``clean`` print::

    uv run python scripts/make_demo_gif.py

Fonts are looked up where Windows, Linux and macOS keep them. The GIF in the repository was
drawn on Windows, with Consolas and Segoe UI.
"""

import functools
import math
import os
import re
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont
from rich.console import Console
from rich.terminal_theme import TerminalTheme
from rich.text import Text

OUTPUT = Path("docs/demo.gif")
WIDTH, HEIGHT = 960, 600  # size of the GIF in pixels
SCALE = 3  # scenes are drawn this many times larger, so zoomed-in frames stay sharp
CAPTION_SPACE = 96  # pixels at the bottom of a frame that a caption may cover
MOVE_FRAME_MS = 60  # one frame of a camera move or a fade
TYPE_FRAME_MS = 30  # one typed character
COLUMNS = 96  # terminal width the commands print for
PALETTE_COLORS = 128  # colors of the GIF; fewer make a smaller file and coarser text
SHOWN_FOLDER = "~/Sync/Notes"
SHOWN_BACKUPS = "~/numbered-copies-backups/Notes-20261210-091500"
CHECK_COMMAND = f"numbered-copies check {SHOWN_FOLDER}"
CLEAN_COMMAND = f"numbered-copies clean {SHOWN_FOLDER} --skip-flagged --apply --yes"
# Rich colors a Windows console through the console API, which a pipe does not have, so the
# command line runs with Rich's legacy-Windows detection off and writes ANSI colors instead.
CLI_BOOTSTRAP = (
    "import rich.console; rich.console.detect_legacy_windows = lambda: False; "
    "from numbered_copies.cli import main; main()"
)

INTRO = "\\section{Introduction}\nSync clients can leave several versions of one file.\n"
METHODS = "\\section{Methods}\nEvery copy is compared before any file is moved.\n"
AGENDA = [f"- Agenda item {number}: who does what, and by when\n" for number in range(1, 41)]
# The demo folder in the order the file list shows it: name, content, modification time.
FILES = [
    ("budget.xlsx", b"PK\x03\x04" + bytes(18_000), "2026-11-30 10:05:12"),
    ("budget (1).xlsx", b"PK\x03\x04" + bytes(19_400), "2026-12-02 11:20:45"),
    ("meeting-notes.md", "".join(AGENDA[:10]).encode(), "2026-12-01 09:00:03"),
    ("meeting-notes (1).md", "".join(AGENDA[:20]).encode(), "2026-12-03 09:10:41"),
    ("meeting-notes (2).md", "".join(AGENDA[:30]).encode(), "2026-12-05 09:05:19"),
    ("meeting-notes (3).md", "".join(AGENDA).encode(), "2026-12-07 09:12:58"),
    ("photo.jpg", b"\xff\xd8\xff\xe0" + bytes(240_000), "2026-10-14 15:30:27"),
    ("thesis.tex", (INTRO * 300).encode(), "2026-11-28 09:12:04"),
    ("thesis (1).tex", (INTRO * 300 + METHODS * 450).encode(), "2026-12-08 18:40:51"),
    ("thesis (2).tex", (INTRO * 300 + METHODS * 150).encode(), "2026-12-09 08:03:17"),
    ("todo.md", b"- Call the bank\n- Renew the passport\n", "2026-12-10 07:45:30"),
]

COLORS = {
    "backdrop": (24, 31, 46),
    "window": (255, 255, 255),
    "window bar": (241, 243, 247),
    "window line": (226, 230, 236),
    "stripe": (248, 250, 252),
    "text": (31, 41, 55),
    "muted": (107, 114, 128),
    "terminal": (15, 17, 26),
    "terminal bar": (36, 40, 54),
    "terminal text": (214, 218, 226),
    "bold text": (255, 255, 255),
    "prompt": (125, 211, 252),
    "caption": (15, 23, 42),
    "amber": (245, 158, 11),
    "red": (239, 68, 68),
    "green": (34, 197, 94),
    "blue": (59, 130, 246),
}
# Icon colors of the file list, by extension.
ICON_COLORS = {
    "xlsx": (22, 163, 74),
    "md": (37, 99, 235),
    "jpg": (147, 51, 234),
    "tex": (13, 148, 136),
}
# The terminal's eight ANSI colors, which the command line's red, green and yellow map to, and
# their bright forms.
ANSI_COLORS = [
    (40, 44, 52),
    (248, 113, 113),
    (74, 222, 128),
    (250, 204, 21),
    (96, 165, 250),
    (192, 132, 252),
    (34, 211, 238),
    (214, 218, 226),
]
BRIGHT_ANSI_COLORS = [
    (100, 106, 120),
    (252, 165, 165),
    (134, 239, 172),
    (253, 224, 71),
    (147, 197, 253),
    (216, 180, 254),
    (103, 232, 249),
    (255, 255, 255),
]
TERMINAL_THEME = TerminalTheme(
    COLORS["terminal"], COLORS["terminal text"], ANSI_COLORS, BRIGHT_ANSI_COLORS
)
# The first font file that exists is used.
FONT_FILES = {
    "mono": [
        "C:/Windows/Fonts/consola.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf",
        "/System/Library/Fonts/Menlo.ttc",
    ],
    "mono bold": [
        "C:/Windows/Fonts/consolab.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSansMono-Bold.ttf",
        "/System/Library/Fonts/Menlo.ttc",
    ],
    "ui": [
        "C:/Windows/Fonts/segoeui.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/System/Library/Fonts/Helvetica.ttc",
    ],
    "ui bold": [
        "C:/Windows/Fonts/seguisb.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/System/Library/Fonts/Helvetica.ttc",
    ],
}

# The file list window, in scene coordinates (pixels of a frame that is not zoomed in).
FOLDER_LEFT, FOLDER_TOP, FOLDER_RIGHT = 220, 34, 740
FIRST_ROW_TOP = FOLDER_TOP + 112  # below the title bar, the path bar and the column titles
ROW_HEIGHT = 30
NAME_LEFT, DATE_LEFT, SIZE_RIGHT = FOLDER_LEFT + 40, FOLDER_LEFT + 258, FOLDER_RIGHT - 18
# The terminal window: its title bar and the space around its text.
TERMINAL_TOP = 20
TERMINAL_BAR = 34
TERMINAL_PAD = 16
MONO_SIZE = 16
# The view of a whole file list scene, and of the top of a terminal scene.
WHOLE_VIEW = TOP_VIEW = (0.0, 0.0, float(WIDTH), float(HEIGHT))

type Box = tuple[float, float, float, float]  # left, top, right, bottom in scene coordinates
type Span = tuple[str, tuple[int, int, int], bool]  # text, color, bold


@dataclass(frozen=True)
class Mark:
    """A part of a scene to point at: the rest of the frame is dimmed and the part outlined.

    A label is drawn ``"above"`` the box, at its right end, or on its ``"left"`` or ``"right"``.
    """

    box: Box
    color: str
    label: str = ""
    side: str = "above"


@dataclass(frozen=True)
class Shot:
    """One step of the animation: a scene, the part of it to show, and what to say about it.

    The frames get from the previous shot's view to this one in ``move_ms``, by moving the
    camera or, with ``fade``, by fading, and then stay on this view for ``hold_ms``.
    """

    scene: Image.Image
    view: Box
    hold_ms: int
    move_ms: int = 0
    fade: bool = False
    marks: tuple[Mark, ...] = ()
    caption: str = ""


@dataclass(frozen=True)
class Terminal:
    """A drawn terminal session and where its text lies, so that marks can point at text."""

    scene: Image.Image
    lines: list[str]

    def box(self, row: int, first_column: int, last_row: int, end_column: int) -> Box:
        """Return the scene box around some text of the session.

        Args:
            row: The first line, counted from the command line as 0.
            first_column: The first column of the text.
            last_row: The last line.
            end_column: The column after the text.

        Returns:
            Box: The box, a little larger than the text.
        """
        left, top = _terminal_cell(row, first_column)
        right, bottom = _terminal_cell(last_row + 1, end_column)
        return (left - 4, top - 2, right + 4, bottom + 2)

    def find(self, needle: str, after: int = 0) -> tuple[int, int]:
        """Return the line and column where `needle` first appears, from line `after` on.

        Args:
            needle: The text to look for.
            after: The first line to look at.

        Returns:
            tuple[int, int]: The line and the column.

        Raises:
            ValueError: If the text is not there, because the command line printed something
                else than the animation expects.
        """
        for row, line in enumerate(self.lines[after:], start=after):
            if needle in line:
                return row, line.index(needle)
        raise ValueError(f"{needle!r} is not in the output any more; update the animation")


def build_folder(folder: Path) -> None:
    """Create the demo folder with its files and their modification times.

    Args:
        folder: The folder to create; it must not exist yet.
    """
    folder.mkdir()
    for name, content, modified in FILES:
        path = folder / name
        path.write_bytes(content)
        moment = int(datetime.fromisoformat(modified).timestamp()) * 10**9
        os.utime(path, ns=(moment, moment))


def run_command(folder: Path, *arguments: str | Path) -> str:
    """Run the command line on the demo folder and return what it printed, paths replaced.

    Args:
        folder: The demo folder.
        *arguments: The command and its options; the folder is added after the command.

    Returns:
        str: The output with ANSI colors, the folder as ``~/Sync/Notes``, and the backup
        folder ``backups`` next to it as a default one.

    Raises:
        RuntimeError: If the demo's check does not flag the thesis, cleanup fails,
            or the output does not show the folder on one line.
    """
    environment = os.environ | {
        "TERM": "xterm-256color",
        "TTY_COMPATIBLE": "1",
        "FORCE_COLOR": "1",
        "TTY_INTERACTIVE": "0",
        "COLUMNS": str(COLUMNS),
        "PYTHONIOENCODING": "utf-8",
    }
    environment.pop("NO_COLOR", None)
    command, *options = (str(argument) for argument in arguments)
    result = subprocess.run(
        [sys.executable, "-c", CLI_BOOTSTRAP, command, str(folder), *options],
        capture_output=True,
        check=False,
        env=environment,
    )
    expected = 2 if command == "check" else 0
    reason = result.stderr.decode(errors="replace").replace("\r\n", "\n").strip()
    if result.returncode != expected:
        raise RuntimeError(f"{command} exited {result.returncode}, expected {expected}. {reason}")
    output = result.stdout.decode().replace("\r\n", "\n").strip("\n")
    # Let Rich reproduce each wrap, including any spaces it drops at the right margin.
    console = Console(width=COLUMNS, color_system="standard", legacy_windows=False)
    for label, path, shown in (
        ("\x1b[1mFolder:\x1b[0m ", folder, SHOWN_FOLDER),
        ("Backups, originals and records: ", folder.parent / "backups", SHOWN_BACKUPS),
    ):
        with console.capture() as capture:
            console.print(Text.from_ansi(label).append(str(path)), end="")
        pattern = rf"^{re.escape(capture.get())}$"
        output, count = re.subn(pattern, label + shown, output, flags=re.MULTILINE)
        if path == folder and not count:
            raise RuntimeError(
                f"the output does not name the folder on one line:\n{reason or output}"
            )
    return output


def list_folder(folder: Path) -> list[tuple[str, int, int]]:
    """Return the files of the demo folder that still exist, in the order of ``FILES``.

    Args:
        folder: The demo folder.

    Returns:
        list[tuple[str, int, int]]: Name, size in bytes and modification time in nanoseconds.
    """
    rows = []
    for name, _content, _modified in FILES:
        path = folder / name
        if path.exists():
            status = path.stat()
            rows.append((name, status.st_size, status.st_mtime_ns))
    return rows


def draw_folder(rows: list[tuple[str, int, int]]) -> Image.Image:
    """Draw the file list window with the given files.

    Args:
        rows: Name, size and modification time of each file, from `list_folder`.

    Returns:
        Image.Image: The scene, ``SCALE`` times the size of a frame.
    """
    scene = Image.new("RGB", (WIDTH * SCALE, HEIGHT * SCALE), COLORS["backdrop"])
    draw = ImageDraw.Draw(scene)
    bottom = FIRST_ROW_TOP + len(rows) * ROW_HEIGHT + 12
    _rectangle(draw, (FOLDER_LEFT, FOLDER_TOP, FOLDER_RIGHT, bottom), COLORS["window"], 12)
    title_bar = (FOLDER_LEFT, FOLDER_TOP, FOLDER_RIGHT, FOLDER_TOP + 40)
    _rectangle(draw, title_bar, COLORS["window bar"], 12)
    _rectangle(
        draw, (FOLDER_LEFT, FOLDER_TOP + 28, FOLDER_RIGHT, title_bar[3]), COLORS["window bar"]
    )
    _text(draw, (FOLDER_LEFT + 18, FOLDER_TOP + 10), "Notes", "ui bold", 15, COLORS["text"])
    _text(draw, (FOLDER_LEFT + 18, FOLDER_TOP + 50), SHOWN_FOLDER, "ui", 13, COLORS["muted"])
    _line(draw, FOLDER_TOP + 76)
    header_top = FOLDER_TOP + 84
    for left, title in ((NAME_LEFT, "Name"), (DATE_LEFT, "Date modified")):
        _text(draw, (left, header_top), title, "ui", 13, COLORS["muted"])
    _text(draw, (SIZE_RIGHT, header_top), "Size", "ui", 13, COLORS["muted"], anchor="ra")
    _line(draw, FIRST_ROW_TOP - 6)
    for index, (name, size, modified) in enumerate(rows):
        top = FIRST_ROW_TOP + index * ROW_HEIGHT
        if index % 2:
            stripe = (FOLDER_LEFT + 6, top, FOLDER_RIGHT - 6, top + ROW_HEIGHT)
            _rectangle(draw, stripe, COLORS["stripe"])
        extension = name.rpartition(".")[2]
        icon = (FOLDER_LEFT + 16, top + 5, FOLDER_LEFT + 32, top + 25)
        _rectangle(draw, icon, ICON_COLORS[extension], 3)
        _text(
            draw,
            (FOLDER_LEFT + 24, top + 18),
            extension[:3],
            "ui bold",
            5.5,
            (255, 255, 255),
            "ms",
        )
        _text(draw, (NAME_LEFT, top + 6), name, "ui", 15, COLORS["text"])
        when = datetime.fromtimestamp(modified / 10**9, UTC).astimezone()
        _text(draw, (DATE_LEFT, top + 7), f"{when:%Y-%m-%d %H:%M}", "ui", 14, COLORS["muted"])
        kilobytes = f"{math.ceil(size / 1024)} KB"
        _text(draw, (SIZE_RIGHT, top + 7), kilobytes, "ui", 14, COLORS["muted"], anchor="ra")
    return scene


def row_box(rows: list[tuple[str, int, int]], first: str, last: str | None = None) -> Box:
    """Return the scene box around the file list rows from `first` to `last`.

    Args:
        rows: The rows of the file list.
        first: Name of the first file.
        last: Name of the last file; the first one when missing.

    Returns:
        Box: The box.
    """
    names = [name for name, _size, _modified in rows]
    top = FIRST_ROW_TOP + names.index(first) * ROW_HEIGHT
    bottom = FIRST_ROW_TOP + (names.index(last or first) + 1) * ROW_HEIGHT
    return (FOLDER_LEFT + 8, top + 1, FOLDER_RIGHT - 8, bottom - 1)


def cell_box(rows: list[tuple[str, int, int]], name: str, column: str) -> Box:
    """Return the scene box around the date or the size of one file in the file list.

    Args:
        rows: The rows of the file list.
        name: Name of the file.
        column: ``"date"`` or ``"size"``.

    Returns:
        Box: The box.
    """
    row = row_box(rows, name)
    if column == "date":
        return (DATE_LEFT - 6, row[1] + 3, DATE_LEFT + 124, row[3] - 3)
    return (SIZE_RIGHT - 52, row[1] + 3, SIZE_RIGHT + 6, row[3] - 3)


def draw_terminal(command: str, output: str = "", *, cursor: bool = False) -> Terminal:
    """Draw a terminal window with a typed command and what the command printed.

    Args:
        command: The command line, as far as it is typed.
        output: What the command printed, with ANSI colors.
        cursor: Whether to draw the cursor after the command.

    Returns:
        Terminal: The scene, at least as large as a frame, and its lines of text.
    """
    prompt: Span = ("$ ", COLORS["prompt"], True)
    rows: list[list[Span]] = [[prompt, (command, COLORS["bold text"], True)]]
    if output:
        rows += [_spans(line) for line in Text.from_ansi(output).split("\n", allow_blank=True)]
        rows.append([prompt])  # the next prompt, once the command is done
    # Room below the last line, so that a view of it can sit above the caption.
    height = max(HEIGHT, _terminal_cell(len(rows), 0)[1] + TERMINAL_PAD + 20 + CAPTION_SPACE)
    scene = Image.new("RGB", (WIDTH * SCALE, math.ceil(height * SCALE)), COLORS["backdrop"])
    draw = ImageDraw.Draw(scene)
    left, _top = _terminal_cell(0, 0)
    right = left + COLUMNS * _char_width()
    window = (left - TERMINAL_PAD, TERMINAL_TOP, right + TERMINAL_PAD, height - 20)
    _rectangle(draw, window, COLORS["terminal"], 12)
    bar = (window[0], TERMINAL_TOP, window[2], TERMINAL_TOP + TERMINAL_BAR)
    _rectangle(draw, bar, COLORS["terminal bar"], 12)
    _rectangle(draw, (bar[0], bar[3] - 12, bar[2], bar[3]), COLORS["terminal bar"])
    for index, color in enumerate(((255, 95, 87), (254, 188, 46), (40, 200, 64))):
        center = (window[0] + 20 + index * 20, TERMINAL_TOP + TERMINAL_BAR / 2)
        _rectangle(draw, (center[0] - 6, center[1] - 6, center[0] + 6, center[1] + 6), color, 6)
    title_center = ((window[0] + window[2]) / 2, TERMINAL_TOP + TERMINAL_BAR / 2)
    _text(draw, title_center, "Terminal", "ui", 13, COLORS["muted"], anchor="mm")
    for row, spans in enumerate(rows):
        column = 0
        for text, color, bold in spans:
            _mono(draw, _terminal_cell(row, column), text, color, bold=bold)
            column += len(text)
        if cursor and row == 0:
            cell_left, cell_top = _terminal_cell(0, column)
            cell = (cell_left, cell_top, cell_left + _char_width(), cell_top + _line_height())
            _rectangle(draw, cell, COLORS["terminal text"])
    lines = ["".join(text for text, _color, _bold in spans) for spans in rows]
    return Terminal(scene, lines)


def fit(box: Box, scene: Image.Image, margin: float = 20) -> Box:
    """Return the view that shows `box` as large as possible above the caption.

    Args:
        box: The part of the scene to show.
        scene: The scene, which the view stays inside.
        margin: Space to keep around the box, in scene pixels.

    Returns:
        Box: A view with the frame's aspect ratio, at most as wide as the scene.
    """
    usable = (HEIGHT - CAPTION_SPACE) / HEIGHT  # the share of the frame above the caption
    width = max(
        box[2] - box[0] + 2 * margin, (box[3] - box[1] + 2 * margin) / usable * WIDTH / HEIGHT
    )
    width = min(width, WIDTH)
    height = width * HEIGHT / WIDTH
    left = (box[0] + box[2]) / 2 - width / 2
    top = (box[1] + box[3]) / 2 - height * usable / 2
    left = min(max(left, 0), scene.width / SCALE - width)
    top = min(max(top, 0), scene.height / SCALE - height)
    return (left, top, left + width, top + height)


def timeline(
    before: list[tuple[str, int, int]],
    check_output: str,
    clean_output: str,
    after: list[tuple[str, int, int]],
) -> Iterator[Shot]:
    """Yield the shots of the animation, one scene at a time.

    Args:
        before: The demo folder's files before the cleanup.
        check_output: What ``check`` printed.
        clean_output: What ``clean`` printed.
        after: The demo folder's files after the cleanup.

    Yields:
        Shot: The next shot.
    """
    folder = draw_folder(before)
    yield Shot(
        folder, WHOLE_VIEW, 1500, caption="A sync client left numbered copies in this folder"
    )
    groups = (
        row_box(before, "budget.xlsx", "budget (1).xlsx"),
        row_box(before, "meeting-notes.md", "meeting-notes (3).md"),
        row_box(before, "thesis.tex", "thesis (2).tex"),
    )
    yield Shot(
        folder,
        WHOLE_VIEW,
        2600,
        marks=tuple(Mark(group, "amber") for group in groups),
        caption="Each plain file and its copies form a group\n"
        "name.ext, name (1).ext, name (2).ext …",
    )
    thesis = groups[2]
    yield Shot(
        folder,
        fit(thesis, folder),
        1300,
        move_ms=600,
        marks=(Mark(thesis, "amber"),),
        caption="Usually the highest number is the latest version. But here?",
    )
    yield Shot(
        folder,
        fit(thesis, folder),
        3400,
        marks=(
            Mark(thesis, "amber"),
            Mark(cell_box(before, "thesis (2).tex", "date"), "blue", "newest", "right"),
            Mark(cell_box(before, "thesis (1).tex", "size"), "red", "largest", "left"),
        ),
        caption="Copy 2 is newer, but copy 1 is larger.\nKeeping only copy 2 could lose work.",
    )

    caption = "numbered-copies check reads every copy and tests ten rules"
    yield from _typing(CHECK_COMMAND, caption)
    check = draw_terminal(CHECK_COMMAND, check_output)
    yield Shot(check.scene, TOP_VIEW, 1200, caption=caption)
    flagged, _column = check.find("Flagged groups")
    group_row, _column = check.find("│ thesis.tex", flagged)
    kept_row, _column = check.find("<- kept", flagged)
    _row, copies_column = check.find("Copies (", flagged)
    _row, rules_column = check.find("Rules ", flagged)
    copies = check.box(group_row, copies_column - 1, kept_row, rules_column - 2)
    larger_row, larger_column = check.find("│ (1) ", group_row)
    kept_column = check.lines[kept_row - 1].index("(2) ")
    yield Shot(
        check.scene,
        fit(copies, check.scene),
        3400,
        move_ms=660,
        marks=(
            Mark(copies, "red"),
            Mark(check.box(larger_row, larger_column + 2, larger_row, larger_column + 14), "red"),
            Mark(check.box(kept_row - 1, kept_column, kept_row - 1, kept_column + 12), "amber"),
        ),
        caption="The thesis is flagged red because copy 2 has\n"
        "fewer bytes and characters than copy 1.",
    )
    warned, _column = check.find("Warned groups")
    bottom, end = check.find("┘", warned)
    budget = check.box(warned, 0, bottom, end + 1)
    yield Shot(
        check.scene,
        fit(budget, check.scene),
        2900,
        move_ms=600,
        marks=(Mark(budget, "amber"),),
        caption="The spreadsheets differ. Size and date alone\n"
        "can't tell you which version to keep.",
    )
    verdict_row, _column = check.find("Verdict:")
    _row, verdict_end = check.find("clear groups.", verdict_row)
    verdict = check.box(verdict_row, 0, verdict_row, verdict_end + len("clear groups."))
    yield Shot(
        check.scene,
        fit(verdict, check.scene),
        2600,
        move_ms=600,
        marks=(Mark(verdict, "red"),),
        caption="Only the meeting notes are clear for cleanup.",
    )

    yield from _typing(CLEAN_COMMAND, "clean leaves the flagged group out with --skip-flagged")
    clean = draw_terminal(CLEAN_COMMAND, clean_output)
    plan_row, _column = clean.find("Plan:")
    table_top, _column = clean.find("┏", plan_row)
    table_bottom, table_end = clean.find("┘", table_top)
    plan = clean.box(table_top, 0, table_bottom, table_end + 1)
    yield Shot(
        clean.scene,
        fit(plan, clean.scene),
        3200,
        move_ms=720,
        marks=(Mark(plan, "green"),),
        caption="It keeps the highest copy of each clear group\n"
        "under the plain name and moves the rest to originals/",
    )
    done_row, _column = clean.find("1 group cleaned")
    _row, backups_end = clean.find(SHOWN_BACKUPS, done_row)
    result = clean.box(done_row, 0, done_row + 1, backups_end + len(SHOWN_BACKUPS))
    yield Shot(
        clean.scene,
        fit(result, clean.scene),
        2800,
        move_ms=600,
        marks=(Mark(result, "green"),),
        caption="Every copy of the meeting notes was backed up first.",
    )

    cleaned = draw_folder(after)
    yield Shot(
        cleaned,
        WHOLE_VIEW,
        4000,
        move_ms=360,
        fade=True,
        marks=(
            Mark(row_box(after, "budget.xlsx", "budget (1).xlsx"), "amber", "warned", "right"),
            Mark(row_box(after, "meeting-notes.md"), "green", "kept (3)", "right"),
            Mark(row_box(after, "thesis.tex", "thesis (2).tex"), "red", "flagged", "right"),
        ),
        caption="The notes are cleaned up. The budget and thesis\nare still there for review.",
    )


def render(shots: Iterator[Shot]) -> Iterator[tuple[Image.Image, int]]:
    """Yield the frames of the animation and how long each one shows.

    Args:
        shots: The shots, from `timeline`.

    Yields:
        tuple[Image.Image, int]: A frame and its duration in milliseconds.
    """
    previous: tuple[Box, Image.Image] | None = None  # the last shot's view and frame
    for shot in shots:
        if previous is not None:
            view, frame = previous
            steps = shot.move_ms // MOVE_FRAME_MS
            for step in range(1, steps):
                progress = _ease(step / steps)
                if shot.fade:
                    target = _shoot(shot.scene, shot.view, (), shot.caption)
                    yield Image.blend(frame, target, progress), MOVE_FRAME_MS
                else:
                    between = _between(view, shot.view, progress)
                    yield _shoot(shot.scene, between, (), shot.caption), MOVE_FRAME_MS
        frame = _shoot(shot.scene, shot.view, shot.marks, shot.caption)
        previous = (shot.view, frame)
        yield frame, shot.hold_ms


def _typing(command: str, caption: str) -> Iterator[Shot]:
    """Yield the shots of typing a command into an empty terminal, one character at a time.

    Args:
        command: The command to type.
        caption: The caption to show meanwhile.

    Yields:
        Shot: The next shot.
    """
    empty = draw_terminal("", cursor=True).scene
    yield Shot(empty, TOP_VIEW, 300, move_ms=360, fade=True, caption=caption)
    for typed in range(1, len(command) + 1):
        hold = 400 if typed == len(command) else TYPE_FRAME_MS
        yield Shot(
            draw_terminal(command[:typed], cursor=True).scene, TOP_VIEW, hold, caption=caption
        )


def _shoot(scene: Image.Image, view: Box, marks: tuple[Mark, ...], caption: str) -> Image.Image:
    """Return one frame: the view of the scene, its marks and its caption.

    Args:
        scene: The scene.
        view: The part of the scene to show.
        marks: Parts of the view to point at.
        caption: Text for the bottom of the frame.

    Returns:
        Image.Image: The frame.
    """
    crop = (view[0] * SCALE, view[1] * SCALE, view[2] * SCALE, view[3] * SCALE)
    frame = scene.resize((WIDTH, HEIGHT), Image.Resampling.LANCZOS, box=crop)
    zoom = WIDTH / (view[2] - view[0])
    boxes = [
        (
            (mark.box[0] - view[0]) * zoom,
            (mark.box[1] - view[1]) * zoom,
            (mark.box[2] - view[0]) * zoom,
            (mark.box[3] - view[1]) * zoom,
        )
        for mark in marks
    ]
    if marks:
        shade = Image.new("L", frame.size, 140)
        shade_draw = ImageDraw.Draw(shade)
        for box in boxes:
            shade_draw.rounded_rectangle(box, radius=8, fill=0)
        frame = Image.composite(Image.new("RGB", frame.size), frame, shade)
    draw = ImageDraw.Draw(frame, "RGBA")
    for mark, box in zip(marks, boxes, strict=True):
        draw.rounded_rectangle(box, radius=8, outline=COLORS[mark.color], width=3)
        if mark.label:
            font = _font("ui bold", 15)
            width = draw.textlength(mark.label, font=font) + 16
            top = box[1] - 30 if mark.side == "above" else (box[1] + box[3]) / 2 - 12
            lefts = {"above": box[2] - width, "left": box[0] - width - 8, "right": box[2] + 8}
            pill = (lefts[mark.side], top, lefts[mark.side] + width, top + 24)
            draw.rounded_rectangle(pill, radius=12, fill=COLORS[mark.color])
            draw.text((pill[0] + 8, top + 12), mark.label, font=font, fill="white", anchor="lm")
    if caption:
        font = _font("ui bold", 21)
        left, top, right, bottom = draw.multiline_textbbox(
            (WIDTH / 2, HEIGHT - 18), caption, font=font, anchor="md", align="center", spacing=6
        )
        pill = (left - 18, top - 12, right + 18, bottom + 10)
        draw.rounded_rectangle(pill, radius=14, fill=(*COLORS["caption"], 235))
        draw.multiline_text(
            (WIDTH / 2, HEIGHT - 18),
            caption,
            font=font,
            fill="white",
            anchor="md",
            align="center",
            spacing=6,
        )
    return frame


def _between(start: Box, end: Box, progress: float) -> Box:
    """Return the view a share of the way from `start` to `end`.

    The center moves evenly and the zoom changes by a constant factor per step, so zooming in
    and out looks steady.

    Args:
        start: The view to start from.
        end: The view to end at.
        progress: How far along, from 0 to 1.

    Returns:
        Box: The view in between.
    """
    width = (start[2] - start[0]) * ((end[2] - end[0]) / (start[2] - start[0])) ** progress
    height = width * HEIGHT / WIDTH
    start_x, start_y = (start[0] + start[2]) / 2, (start[1] + start[3]) / 2
    end_x, end_y = (end[0] + end[2]) / 2, (end[1] + end[3]) / 2
    center_x = start_x + (end_x - start_x) * progress
    center_y = start_y + (end_y - start_y) * progress
    return (
        center_x - width / 2,
        center_y - height / 2,
        center_x + width / 2,
        center_y + height / 2,
    )


def _ease(progress: float) -> float:
    """Return `progress` eased in and out, so a move starts and ends slowly."""
    return progress * progress * (3 - 2 * progress)


def _spans(line: Text) -> list[Span]:
    """Split one line of command output into runs of text with one color and weight.

    Args:
        line: The line, with its styles from the ANSI codes.

    Returns:
        list[Span]: The runs, with colors from ``TERMINAL_THEME``.
    """
    spans: list[Span] = []
    for segment in line.render(Console(width=COLUMNS * 2), end=""):
        style = segment.style
        bold = bool(style and style.bold)
        color = COLORS["bold text"] if bold else COLORS["terminal text"]
        if style and style.color:
            triplet = style.color.get_truecolor(TERMINAL_THEME)
            color = (triplet.red, triplet.green, triplet.blue)
        spans.append((segment.text, color, bold))
    return spans


def _terminal_cell(row: int, column: int) -> tuple[float, float]:
    """Return the scene position of the top-left corner of one character cell of the terminal.

    Args:
        row: The line, counted from the command line as 0.
        column: The column.

    Returns:
        tuple[float, float]: The left and top of the cell.
    """
    text_width = COLUMNS * _char_width()
    left = (WIDTH - text_width) / 2
    top = TERMINAL_TOP + TERMINAL_BAR + TERMINAL_PAD
    return left + column * _char_width(), top + row * _line_height()


@functools.cache
def _char_width() -> float:
    """Return the width of one terminal character in scene pixels."""
    return _font("mono", MONO_SIZE * SCALE).getlength("M") / SCALE


@functools.cache
def _line_height() -> float:
    """Return the height of one terminal line in scene pixels.

    It is the height of the box-drawing character ``│``, so that the lines of a table join up.
    """
    _left, top, _right, bottom = _font("mono", MONO_SIZE * SCALE).getbbox("│")
    return (bottom - top) / SCALE


def _mono(
    draw: ImageDraw.ImageDraw,
    cell: tuple[float, float],
    text: str,
    color: tuple[int, int, int],
    *,
    bold: bool,
) -> None:
    """Draw terminal text with its first character in the given cell.

    Args:
        draw: The scene's drawing context.
        cell: The scene position of the first cell, from `_terminal_cell`.
        text: The text.
        color: The text color.
        bold: Whether the text is bold.
    """
    font = _font("mono bold" if bold else "mono", MONO_SIZE * SCALE)
    _left, glyph_top, _right, _bottom = _font("mono", MONO_SIZE * SCALE).getbbox("│")
    draw.text((cell[0] * SCALE, cell[1] * SCALE - glyph_top), text, font=font, fill=color)


def _text(
    draw: ImageDraw.ImageDraw,
    position: tuple[float, float],
    text: str,
    font: str,
    size: float,
    color: tuple[int, int, int],
    anchor: str = "la",
) -> None:
    """Draw interface text at a scene position.

    Args:
        draw: The scene's drawing context.
        position: The scene position of the anchor.
        text: The text.
        font: A key of ``FONT_FILES``.
        size: The font size in scene pixels.
        color: The text color.
        anchor: Pillow's text anchor, ``"la"`` for left and ascender.
    """
    point = (position[0] * SCALE, position[1] * SCALE)
    draw.text(point, text, font=_font(font, round(size * SCALE)), fill=color, anchor=anchor)


def _rectangle(
    draw: ImageDraw.ImageDraw, box: Box, color: tuple[int, int, int], radius: float = 0
) -> None:
    """Fill a scene box, with rounded corners when `radius` is given.

    Args:
        draw: The scene's drawing context.
        box: The box.
        color: The fill color.
        radius: The corner radius in scene pixels.
    """
    scaled = (box[0] * SCALE, box[1] * SCALE, box[2] * SCALE, box[3] * SCALE)
    draw.rounded_rectangle(scaled, radius=radius * SCALE, fill=color)


def _line(draw: ImageDraw.ImageDraw, top: float) -> None:
    """Draw a thin horizontal line across the file list window at a scene height.

    Args:
        draw: The scene's drawing context.
        top: The scene height of the line.
    """
    _rectangle(draw, (FOLDER_LEFT, top, FOLDER_RIGHT, top + 1), COLORS["window line"])


def _palette(frames: list[Image.Image]) -> Image.Image:
    """Return one palette for every frame, so that colors do not shift from frame to frame.

    Most colors come from the given frames. The marks' and the terminal's colors are added as
    they are, because they cover too few pixels to survive the reduction otherwise.

    Args:
        frames: The frames that show longest.

    Returns:
        Image.Image: A one-pixel image that carries the palette, for ``Image.quantize``.
    """
    accents = [COLORS[name] for name in ("amber", "red", "green", "blue", "prompt")]
    accents += ANSI_COLORS[1:4] + list(ICON_COLORS.values())
    sample = Image.new("RGB", (WIDTH, HEIGHT * len(frames)))
    for index, frame in enumerate(frames):
        sample.paste(frame, (0, index * HEIGHT))
    reduced = sample.quantize(colors=PALETTE_COLORS - len(accents))
    colors = (reduced.getpalette() or [])[: 3 * (PALETTE_COLORS - len(accents))]
    palette = Image.new("P", (1, 1))
    palette.putpalette(colors + [value for color in accents for value in color])
    return palette


@functools.cache
def _font(name: str, size: int) -> ImageFont.FreeTypeFont:
    """Return a font of ``FONT_FILES`` in a size.

    Args:
        name: A key of ``FONT_FILES``.
        size: The size in pixels.

    Returns:
        ImageFont.FreeTypeFont: The font from the first file that exists.

    Raises:
        FileNotFoundError: If none of the font's files exists.
    """
    for file in FONT_FILES[name]:
        if Path(file).exists():
            return ImageFont.truetype(file, size)
    raise FileNotFoundError(f"no font file for {name!r}; add one to FONT_FILES")


def run_demo() -> tuple[list[tuple[str, int, int]], str, str, list[tuple[str, int, int]]]:
    """Run the demo commands in a disposable folder.

    Returns:
        The file list before cleanup, the check and clean output, and the final file list.

    Raises:
        RuntimeError: If a command fails or its report lacks the folder heading.
    """
    with tempfile.TemporaryDirectory() as temporary:
        folder = Path(temporary).resolve() / "Notes"
        build_folder(folder)
        before = list_folder(folder)
        check_output = run_command(folder, "check")
        backups = folder.parent / "backups"
        clean_output = run_command(
            folder, "clean", "--skip-flagged", "--apply", "--yes", "--backup-dir", backups
        )
        return before, check_output, clean_output, list_folder(folder)


def main() -> None:
    """Run the commands on the demo folder and write the animation."""
    demo = run_demo()
    # The frames are drawn twice, first to pick the palette, so that only one is kept in memory
    # at a time before it is reduced to the palette.
    shots = timeline(*demo)
    palette = _palette([frame for frame, duration in render(shots) if duration >= 1000])
    frames: list[Image.Image] = []
    durations: list[int] = []
    for frame, duration in render(timeline(*demo)):
        frames.append(frame.quantize(palette=palette, dither=Image.Dither.NONE))
        durations.append(duration)
    frames[0].save(OUTPUT, save_all=True, append_images=frames[1:], duration=durations, loop=0)
    print(f"{OUTPUT}: {len(frames)} frames, {OUTPUT.stat().st_size / 1e6:.1f} MB")


if __name__ == "__main__":
    main()
