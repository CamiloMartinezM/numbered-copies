"""Check names reserved for reviewed documents that will stay in their own folder."""

from __future__ import annotations

import os
from stat import S_ISDIR
from typing import TYPE_CHECKING
from unicodedata import normalize

from numbered_copies import fileops
from numbered_copies.copies import check_nesting, group_key, parse_copy_name

if TYPE_CHECKING:
    from pathlib import Path

    from numbered_copies.copies import Group
    from numbered_copies.rules import GroupReport

__all__ = ["check_destinations", "check_names"]


def check_destinations(reports: list[GroupReport]) -> None:
    """Check keep-all names against other groups, including future plain names.

    Args:
        reports: All groups under consideration, before applying skip options.

    Raises:
        OSError: If a destination is unsafe or cannot be checked.
    """
    selected = [report.group for report in reports if report.keep_all]
    if not selected:
        return
    reserved: set[tuple[Path, str]] = set()
    for report in reports:
        group = report.group
        reserved.add((group.folder, _key(group.plain_name)))
        # A future plain name can itself be numbered, even when it doesn't exist yet.
        parsed = parse_copy_name(group.plain_name)
        if parsed is not None:
            reserved.add((group.folder, _key(parsed[0])))
    for group in selected:
        for copy in group.copies.values():
            if copy.number == 0:
                continue
            target = copy.separate_path
            key = (group.folder, _key(target.name))
            if key in reserved or parse_copy_name(target.name) is not None:
                raise OSError(f"conflicting destination: {target}")
            reserved.add(key)
        check_names(group)


def check_names(group: Group, *, renamed: int = 0) -> None:
    """Check all destinations and exact source spellings during a keep-all cleanup.

    A directory listing exposes case variants and lone numbered files even on a
    case-sensitive volume. Looking up the proposed path also catches aliases such as
    Windows short names that aren't in the listing.

    Args:
        group: The original group.
        renamed: Highest copy number already renamed, or zero before the first rename.

    Raises:
        OSError: If an expected name changed, a destination conflicts, the group became
            nested after a rename or a lookup failed.
    """
    fileops.check_folders(group.folder)
    names = set(os.listdir(group.folder))
    expected: set[str] = set()
    keys = {_key(group.plain_name)}
    for number, copy in group.copies.items():
        target = copy.separate_path
        keys.add(_key(copy.path.name))
        keys.add(_key(target.name))
        if number <= renamed:
            expected.add(target.name)
            continue
        expected.add(copy.path.name)
        try:
            target.lstat()
        except FileNotFoundError:
            continue
        raise FileExistsError(f"destination already taken: {target}")
    for name in expected - names:
        raise OSError(f"expected name missing: {group.folder / name}")
    for name in names - expected:
        parsed = parse_copy_name(name)
        path = group.folder / name
        if _key(name) in keys:
            raise FileExistsError(f"conflicting name: {path}")
        if parsed is None or _key(parsed[0]) not in keys:
            continue
        # A numbered folder cannot form a group. A link still occupies the name.
        if not S_ISDIR(path.lstat().st_mode) or path.is_junction():
            raise FileExistsError(f"conflicting numbered file: {path}")
    if renamed:
        check_nesting(group, names)


def _key(name: str) -> str:
    """Also reserve canonically equivalent spellings on normalizing filesystems."""
    return normalize("NFC", group_key(name))
