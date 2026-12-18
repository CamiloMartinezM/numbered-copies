"""Helpers for simulating filesystem changes and creating links in temporary trees."""

import os
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

if sys.platform == "win32":
    import _winapi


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
