"""Helpers for running the CLI and building or changing temporary file trees."""

import ctypes
import os
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from numbered_copies.cli import app

if sys.platform == "win32":
    import _winapi

T0 = 1_700_000_000 * 10**9  # a fixed modification time in nanoseconds


def run_cli(*tokens: str | Path) -> int:
    """Run the CLI with `tokens` and return the command's exit code.

    Args:
        *tokens: Command-line tokens.

    Returns:
        int: The exit code the command returned.
    """
    result = app(list(map(str, tokens)), result_action="return_value", exit_on_error=False)
    assert isinstance(result, int)
    return result


def tree_contents(first: Path, second: Path) -> dict[Path, bytes | None]:
    """Map each descendant path in both trees to its file bytes or None for a directory."""
    return {
        p: p.read_bytes() if p.is_file() else None
        for root in (first, second)
        for p in root.rglob("*")
    }


def text_ladder(folder: Path, name: str, contents: list[str]) -> list[Path]:
    """Create a plain text file and its copies ten seconds apart.

    Args:
        folder: Folder to create the files in.
        name: Plain file name such as ``"a.md"``.
        contents: Content per copy number, starting with the plain file.

    Returns:
        list[Path]: The created files, plain file first.
    """
    plain = folder / name
    paths = []
    for number, content in enumerate(contents):
        path = plain if number == 0 else plain.with_stem(f"{plain.stem} ({number})")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8", newline="")
        mtime = T0 + number * 10 * 10**9
        os.utime(path, ns=(mtime, mtime))
        paths.append(path)
    return paths


def capitalized_root_and_backup(root: Path, kind: str) -> tuple[Path, Path]:
    """Use the capitalized root itself, an empty child or a missing child as the backup."""
    alternate = root.with_name(root.name.capitalize())
    alternate.mkdir(exist_ok=True)  # Only a case-sensitive folder needs a new sibling.
    backup = alternate if kind == "root" else alternate / "backup"
    if kind == "empty":
        backup.mkdir()
    return alternate, backup


def before_first_call(
    monkeypatch: pytest.MonkeyPatch, owner: object, name: str, action: Callable[[], object]
) -> None:
    """Run `action` once, right before the first call of `owner.name`, which then runs for real.

    Args:
        monkeypatch: Fixture that replaces the function for the test.
        owner: Module that holds the function, such as `os` or `cleanup`.
        name: Name of the function, such as ``"remove"``.
        action: What happens right before that first call.
    """
    real = getattr(owner, name)
    ran: list[bool] = []

    def act_then_call(*args: Any, **kwargs: Any) -> Any:
        """Let `action` run the first time, then call the real function.

        Args:
            *args: Arguments of the call.
            **kwargs: Keyword arguments of the call.

        Returns:
            Any: What the real function returns.
        """
        if not ran:
            ran.append(True)
            action()
        return real(*args, **kwargs)

    monkeypatch.setattr(owner, name, act_then_call)


def deny_path(
    monkeypatch: pytest.MonkeyPatch, method: str, path: Path, *, children: bool = False
) -> None:
    """Simulate denied access to a path or to its immediate children.

    Args:
        monkeypatch: Fixture that replaces the method for the test.
        method: Name of the `Path` method, such as ``"stat"`` or ``"iterdir"``.
        path: The affected file or folder.
        children: Fail on names directly below the folder instead of the folder itself.
    """
    real_method = getattr(Path, method)

    def denied(self: Path, *args: Any, **kwargs: Any) -> Any:
        """Fail for the affected paths and delegate other calls to the real method.

        Args:
            self: The path the method is called on.
            *args: Passed on to the real method.
            **kwargs: Passed on to the real method.

        Returns:
            Any: What the real method returns.

        Raises:
            PermissionError: For an affected path.
        """
        if (self.parent if children else self) == path:
            raise PermissionError(13, "Permission denied", str(self))
        return real_method(self, *args, **kwargs)

    monkeypatch.setattr(Path, method, denied)


def ntfs_short_path(path: Path) -> Path:
    """Use the short name Windows assigned, skipping volumes without one.

    Args:
        path: Existing temporary file or folder.

    Returns:
        Path: The same file or folder with only its final component shortened.

    Raises:
        OSError: If Windows cannot look up the short path.
    """
    if sys.platform != "win32":
        pytest.skip("NTFS short names require Windows")
    short = ctypes.create_unicode_buffer(32768)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    length = kernel32.GetShortPathNameW(str(path), short, len(short))
    if not length:
        raise ctypes.WinError(ctypes.get_last_error())
    assert length < len(short)
    alias = path.with_name(Path(short.value).name)
    if alias == path:
        pytest.skip("No NTFS short name on this volume")
    assert alias.samefile(path)
    return alias


def make_hard_link(link: Path, target: Path) -> None:
    """Create a second name for a real file or skip on volumes without hard links."""
    try:
        link.hardlink_to(target)
    except (FileNotFoundError, FileExistsError):
        raise
    except OSError as error:
        pytest.skip(f"cannot create a hard link here: {error}")


def make_folder_link(link: Path, target: Path) -> None:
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


def make_dangling_link(link: Path, scratch: Path) -> None:
    """Create a link at `link` whose target is gone.

    Args:
        link: Path of the link to create.
        scratch: Existing folder to make the target in; the target is removed again.
    """
    target = scratch / "nowhere"
    target.mkdir()
    make_folder_link(link, target)
    target.rmdir()
