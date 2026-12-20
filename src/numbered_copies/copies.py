"""Parse numbered copy names, group copies per folder, and read their content.

A *copy* is a file named like its *plain file* plus ``" (N)"`` before the last extension, or
before ``.tar.gz``, ``.tar.bz2``, ``.tar.xz`` or ``.tar.zst``: ``AGENTS (2).md`` is copy 2 of
``AGENTS.md``, and ``archive (1).tar.gz`` is copy 1 of ``archive.tar.gz``. A *group* is a plain
name with its copies in one folder; number 0 stands for the plain file itself.
"""

from __future__ import annotations

import hashlib
import os
import re
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path, PurePath
from stat import S_ISDIR
from typing import TYPE_CHECKING, Literal
from unicodedata import normalize

from numbered_copies import fileops
from numbered_copies.files import walk_tree

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator, Sequence

__all__ = [
    "TEXT_SIZE_LIMIT",
    "ContentKind",
    "CopyFile",
    "FileContent",
    "Group",
    "ScanResult",
    "check_nesting",
    "copy_suffix",
    "group_key",
    "group_unchanged",
    "groups_in_folder",
    "is_numbered_folder_name",
    "parse_copy_name",
    "plain_folder_name",
    "read_content",
    "scan_folder",
    "spelling_key",
]

# Files larger than this are hashed but not decoded: their kind is "too large".
TEXT_SIZE_LIMIT = 64 * 1024 * 1024

# Use \Z for both endings because $ also matches before a final line feed.
# A stem ending in " (N)" with N a positive integer without leading zeros.
_COPY_STEM = re.compile(r"^(?P<stem>.+) \((?P<number>[1-9][0-9]*)\)\Z")

# A name with " (N)" before one of the compound extensions browsers write it before, as in
# "archive (1).tar.gz". Only these extensions count, so "v1.2 (1).txt" and "report (1).final.pdf"
# are read as before.
_ARCHIVE_SUFFIX = r"\.tar\.(?:gz|bz2|xz|zst)\Z"
_COMPOUND_COPY = re.compile(
    rf"^(?P<stem>.+) \((?P<number>[1-9][0-9]*)\)(?P<extension>{_ARCHIVE_SUFFIX})",
    re.IGNORECASE,
)

# A lone numbered file is listed only with a number below this one; from here up, "Holiday
# (2001).md" looks like a year or a serial number rather than a copy.
_LONE_NUMBER_LIMIT = 1000

_HASH_CHUNK = 1024 * 1024

# What a file's content is, for the rules that compare text: UTF-8 text without a NUL byte,
# binary (a NUL byte, or bytes that are not UTF-8), nothing at all, or above the size limit.
ContentKind = Literal["text", "binary", "empty", "too large"]


@dataclass(frozen=True)
class CopyFile:
    """One file of a group, with the metadata read during the scan.

    Attributes:
        path: Path of the file as walked from the scanned folder.
        number: Copy number; 0 for the plain file.
        size: Size in bytes, or None if the file could not be stat'ed.
        mtime_ns: Modification time in nanoseconds, or None if the file could not be stat'ed.
    """

    path: Path
    number: int
    size: int | None
    mtime_ns: int | None

    @property
    def separate_path(self) -> Path:
        """Return the keep-all name, preserving this copy's spelling and extension."""
        if self.number == 0:
            return self.path
        parsed = parse_copy_name(self.path.name)
        assert parsed is not None
        plain, number = parsed
        suffix = copy_suffix(plain)
        return self.path.with_name(f"{plain.removesuffix(suffix)} - {number}{suffix}")


@dataclass(frozen=True)
class Group:
    """A plain name and its numbered copies in one folder.

    Plain names are compared ignoring case (`str.casefold`) on every file system, so
    ``a.md``, ``a (1).md`` and ``A (2).md`` are one group.

    Attributes:
        folder: Folder holding the group.
        plain_name: File name of the plain file, whether or not it exists. It is spelled like
            the plain file when there is one, and otherwise like the kept copy without its
            number.
        copies: Files of the group keyed by copy number, ascending; 0 is the plain file. When
            several files share a number, this holds the first of them by name.
        all_copies: Every scanned file, ordered by copy number and name, for display.
        nested: True when the plain name of this group is a copy name of another group's plain
            name in the same folder, or the other way round, as in ``a.md``, ``a (1).md``,
            ``a (1) (1).md``. The file between them need not exist: ``a.md``, ``a (1).md``,
            ``a (2) (1).md`` and ``a (2) (2).md`` nest the groups of ``a.md`` and ``a (2).md``.
        spelling_files: The name of the first file for each distinct spelling of the plain name
            among the files of `copies`, in ladder order, such as ``["a.md", "A (2).md"]``; more
            than one name means the files do not all spell the plain name the same way.
        slot_collisions: For each copy number that several files claim, such as ``a (1).md`` and
            ``A (1).md`` on a case-sensitive file system, the names of all of those files,
            sorted.
    """

    folder: Path
    plain_name: str
    copies: dict[int, CopyFile]
    all_copies: list[CopyFile]
    nested: bool
    spelling_files: list[str]
    slot_collisions: dict[int, list[str]]

    @property
    def plain_path(self) -> Path:
        """Path of the plain file (it may not exist)."""
        return self.folder / self.plain_name

    @property
    def max_number(self) -> int:
        """Highest copy number in the group."""
        return max(self.copies)

    @property
    def kept(self) -> CopyFile:
        """The highest-numbered copy, the one a cleanup keeps."""
        return self.copies[self.max_number]

    def relative_to(self, root: Path) -> str:
        """Return the plain file's path relative to `root`, with forward slashes.

        Args:
            root: The scanned folder.

        Returns:
            str: For example ``"docs/notes.md"``.
        """
        return self.plain_path.relative_to(root).as_posix()


@dataclass(frozen=True)
class ScanResult:
    """Everything one scan of a folder found.

    Attributes:
        root: Absolute path of the scanned folder, without resolving links.
        files_scanned: Number of files seen.
        groups: Groups sorted by their relative path.
        numbered_dirs: Folders recognized by `is_numbered_folder_name` (reported, not grouped).
        unreadable_dirs: Folders that could not be listed, so their files are missing.
        lone_files: Numbered files with a number below 1000 that belong to no group: no plain
            file and no other copy of their plain name in their folder, such as a lone
            ``notes (1).md``. Sorted by relative path; reported for information, never cleaned.
        root_identity: Device and inode of the root, or None if unavailable or unstable.
    """

    root: Path
    files_scanned: int
    groups: list[Group]
    numbered_dirs: list[Path]
    unreadable_dirs: list[Path]
    lone_files: list[Path]
    root_identity: tuple[int, int] | None = None


@dataclass(frozen=True)
class FileContent:
    """What reading one file gave.

    Attributes:
        sha256: Hex digest of the bytes, or None if the file could not be read.
        text: The content decoded as UTF-8 (a leading BOM removed; ``""`` for an empty file), or
            None for binary, oversized or unreadable files and after a group releases its text.
        error: Why the file could not be read, or None.
        kind: ``"text"``, ``"binary"`` (a NUL byte, or bytes that are not UTF-8), ``"empty"``,
            or ``"too large"`` (above `TEXT_SIZE_LIMIT`: hashed, not decoded); None when the
            file could not be read.
        changed_during_check: True when the size or modification time differs from the scan,
            the bytes read disagree with the size, or the file changes during the read.
            No state of such a file is judged, so its hash, text and kind are None too.
        characters: Length of the decoded text, even after release, or None if never decoded.
    """

    sha256: str | None
    text: str | None
    error: str | None
    kind: ContentKind | None = None
    changed_during_check: bool = False
    characters: int | None = None


def parse_copy_name(name: str) -> tuple[str, int] | None:
    """Split a copy name into its plain name and copy number.

    The number sits before the last extension, as `pathlib` defines it, so a leading-dot
    name such as ``.gitignore (1)`` has no extension. It may also sit before ``.tar.gz``,
    ``.tar.bz2``, ``.tar.xz`` or ``.tar.zst``, so ``archive (1).tar.gz`` and
    ``archive.tar (1).gz`` are both copy 1 of ``archive.tar.gz``.

    Args:
        name: A file name. Folder names go through `is_numbered_folder_name`.

    Returns:
        tuple[str, int] | None: ``(plain_name, number)``, or None when `name` is not a copy.

    Examples:
        >>> parse_copy_name("archive.tar (1).gz")
        ('archive.tar.gz', 1)
        >>> parse_copy_name("archive (1).tar.gz")
        ('archive.tar.gz', 1)
        >>> parse_copy_name("Report (final).md") is None
        True
    """
    if " (" not in name:
        return None
    compound = _COMPOUND_COPY.match(name)
    if compound is not None:
        return compound["stem"] + compound["extension"], int(compound["number"])
    suffix = PurePath(name).suffix
    stem = name[: len(name) - len(suffix)]
    match = _COPY_STEM.match(stem)
    if match is None:
        return None
    return match["stem"] + suffix, int(match["number"])


def copy_suffix(plain: str) -> str:
    """Keep the full archive suffix when generating a new name from a plain name."""
    archive = re.search(_ARCHIVE_SUFFIX, plain, re.IGNORECASE)
    return archive[0] if archive and archive.start() else PurePath(plain).suffix


def is_numbered_folder_name(name: str) -> bool:
    """Tell whether a folder name is numbered, that is, ends in ``" (N)"``.

    The text after the last dot of a folder name is not an extension, so unlike
    `parse_copy_name` this looks at the end of the whole name: ``1. Projects (1)`` and
    ``D.v1 (1)`` are numbered. A name that `parse_copy_name` reads as a copy stays numbered, so
    ``Report (1).pdf`` and ``archive (1).tar.gz`` still count as folder names. N follows the
    rules for files: a positive number without leading zeros.

    Args:
        name: The name of a folder, without its parent folders.

    Returns:
        bool: True when the folder is numbered.

    Examples:
        >>> is_numbered_folder_name("1. Projects (1)")
        True
        >>> is_numbered_folder_name("v1.2")
        False
    """
    return plain_folder_name(name) is not None


def plain_folder_name(name: str) -> str | None:
    """Strip a whole-name folder number first, then try the older file forms.

    Args:
        name: A single folder name.

    Returns:
        str | None: The unnumbered spelling, without checking that it is a safe path.
    """
    if match := re.fullmatch(r"(.+) \([1-9][0-9]*\)", name, flags=re.DOTALL):
        return match[1]
    # Retain the older extension forms without admitting a trailing newline as a suffix.
    if PurePath(name).suffix and (parsed := parse_copy_name(name)):
        return parsed[0]
    return None


def group_key(plain_name: str) -> str:
    """Return the key that names a group: its plain name, casefolded.

    Files whose plain names have the same key are one group on every file system, so
    ``Notes.md`` and ``notes (1).md`` belong together. Code that matches a file name against a
    group's plain name compares these keys, never the names themselves.

    Args:
        plain_name: A plain name such as ``"Notes.md"``.

    Returns:
        str: The key, such as ``"notes.md"``.
    """
    return plain_name.casefold()


def spelling_key(name: str) -> str:
    """Fold case, then normalize to NFC for spelling conflicts in names and relative paths."""
    return normalize("NFC", group_key(name))


def scan_folder(root: Path, *, exclude_dirs: Sequence[str] = ()) -> ScanResult:
    """Find every group of numbered copies below `root`, reading metadata only.

    A group needs at least two files: the plain file and a copy, or two copies. A numbered
    file that is in no group, with a number below 1000, is reported as a lone file. Symlinked
    folders and Windows junctions are not followed. Anchor relative paths at scan time
    so a later change of working folder cannot redirect the check or cleanup. If the
    root's identity cannot be verified across the walk, the scan still allows review.

    Args:
        root: Folder to scan.
        exclude_dirs: Glob patterns for folder names to skip with everything below them.

    Returns:
        ScanResult: The groups, numbered folders, folders that could not be listed, and lone
            numbered files.

    Raises:
        NotADirectoryError: If `root` is not an existing folder.
    """
    root = root.absolute()
    if not root.is_dir():
        raise NotADirectoryError(f"Not a folder: {root}")

    root_identity = fileops.folder_identity(root)
    unreadable: set[Path] = set()

    def note_unreadable(error: OSError) -> None:
        """Remember a folder the walk could not list.

        Args:
            error: The error `os.walk` reported; its `filename` is the folder.
        """
        unreadable.add(Path(error.filename) if error.filename else root)

    files_scanned = 0
    groups: list[Group] = []
    lone_files: list[Path] = []
    numbered_dirs: list[Path] = []
    walk = walk_tree(
        root,
        depth=None,
        case_sensitive=False,
        followlinks=False,
        exclude_dirs=exclude_dirs,
        onerror=note_unreadable,
    )
    for dirpath, dirnames, filenames in walk:
        folder = Path(dirpath)
        # A numbered folder is visible from its parent even if we cannot list it.
        numbered_dirs.extend(folder / name for name in dirnames if is_numbered_folder_name(name))
        files_scanned += len(filenames)
        folder_groups, folder_lone_files = groups_in_folder(folder, set(filenames))
        groups += folder_groups
        lone_files += folder_lone_files

    if fileops.folder_identity(root) != root_identity:
        root_identity = None
    groups.sort(key=lambda group: group.relative_to(root))
    lone_files.sort(key=lambda path: path.relative_to(root).as_posix())
    return ScanResult(
        root=root,
        files_scanned=files_scanned,
        groups=groups,
        numbered_dirs=sorted(numbered_dirs),
        unreadable_dirs=sorted(unreadable),
        lone_files=lone_files,
        root_identity=root_identity,
    )


def read_content(
    path: Path,
    *,
    scanned_size: int | None = None,
    scanned_mtime_ns: int | None = None,
) -> FileContent:
    """Hash a regular file without following links and decode it as UTF-8 when possible.

    Check the open file against the scan and verify that the same name still points to it
    after the read. Read at most one byte beyond the original size to detect a growing file.

    Args:
        path: File to read.
        scanned_size: Size the scan saw, in bytes; None skips that comparison.
        scanned_mtime_ns: Modification time the scan saw, in nanoseconds; None skips that
            comparison.

    Returns:
        FileContent: The SHA-256 digest, the kind of content and the text (None for binary or
            very large files); or the error that stopped the read; or, for a file that changed
            during the check, only `changed_during_check`.
    """
    digest = hashlib.sha256()
    data: bytes | None = None  # stays None for files above the text-size limit
    try:
        with fileops.open_regular_file(path) as handle:
            before = os.fstat(handle.fileno())
            remaining = before.st_size
            if remaining <= TEXT_SIZE_LIMIT:
                data = handle.read(remaining)
                digest.update(data)
                remaining -= len(data)
            else:
                while remaining and (chunk := handle.read(min(remaining, _HASH_CHUNK))):
                    digest.update(chunk)
                    remaining -= len(chunk)
            wrong_size = remaining != 0 or bool(handle.read(1))
            after = os.fstat(handle.fileno())
            current = path.lstat()
    except OSError as error:
        return FileContent(sha256=None, text=None, error=f"{type(error).__name__}: {error}")

    seen = (before.st_size, before.st_mtime_ns)
    changed_while_reading = (
        wrong_size
        or not os.path.samestat(before, current)
        or seen != (after.st_size, after.st_mtime_ns)
        or seen != (current.st_size, current.st_mtime_ns)
    )
    differs_from_scan = (scanned_size is not None and scanned_size != before.st_size) or (
        scanned_mtime_ns is not None and scanned_mtime_ns != before.st_mtime_ns
    )
    if changed_while_reading or differs_from_scan:
        return FileContent(
            sha256=None, text=None, error=None, kind=None, changed_during_check=True
        )
    if data is None:
        return FileContent(sha256=digest.hexdigest(), text=None, error=None, kind="too large")
    text: str | None = None
    # A NUL byte marks binary data, even when every byte is valid UTF-8.
    if b"\x00" not in data:
        try:
            text = data.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = None
    kind: ContentKind
    if not data:
        kind = "empty"
    elif text is None:
        kind = "binary"
    else:
        kind = "text"
    return FileContent(
        sha256=digest.hexdigest(),
        text=text,
        error=None,
        kind=kind,
        characters=len(text) if text is not None else None,
    )


def groups_in_folder(folder: Path, names: set[str]) -> tuple[list[Group], list[Path]]:
    """Group the files of one folder by plain name, ignoring case, and find its lone files.

    Args:
        folder: The folder.
        names: The names of the files in it.

    Returns:
        tuple[list[Group], list[Path]]: The groups and the lone numbered files, each in no
            particular order.
    """
    # File names per copy number for each casefolded plain name, then the plain files. Names
    # are visited in sorted order, so the first file of a shared slot is always the same one.
    plain_files: dict[str, list[str]] = defaultdict(list)
    numbered: dict[str, dict[int, list[str]]] = defaultdict(lambda: defaultdict(list))
    spelling_of_copy: dict[str, str] = {}
    for name in sorted(names):
        plain_files[group_key(name)].append(name)
        parsed = parse_copy_name(name)
        if parsed is not None:
            plain_name, number = parsed
            numbered[group_key(plain_name)][number].append(name)
            spelling_of_copy[name] = plain_name
    for key, members in numbered.items():
        if key in plain_files:
            members[0] = plain_files[key]
    # A lone numbered name, with neither a plain file nor another copy, is not a group:
    # "Paper (2001).md" or "Report (1).pdf" alone duplicates nothing.
    lone_names: list[str] = []
    for key, members in list(numbered.items()):
        member_names = [name for slot_names in members.values() for name in slot_names]
        if len(member_names) == 1:
            if max(members) < _LONE_NUMBER_LIMIT:  # the only number the group has
                lone_names.append(member_names[0])
            del numbered[key]

    # The spelling of the plain file wins; without one, the kept copy's spelling does.
    plain_names: dict[str, str] = {}
    for key, members in numbered.items():
        if 0 in members:
            plain_names[key] = members[0][0]
        else:
            plain_names[key] = spelling_of_copy[members[max(members)][0]]
    # A group whose plain name is a copy name of another group's plain name nests both, as
    # "a (2).md" does inside "a.md", whether or not a file called "a (2).md" exists.
    nested_keys: set[str] = set()
    for key, plain_name in plain_names.items():
        parsed = parse_copy_name(plain_name)
        if parsed is not None and group_key(parsed[0]) in numbered:
            nested_keys |= {key, group_key(parsed[0])}

    groups = []
    for key, members in numbered.items():
        all_copies = [
            _stat_copy(folder / name, number)
            for number, slot_names in sorted(members.items())
            for name in slot_names
        ]
        copies: dict[int, CopyFile] = {}
        for copy in all_copies:
            copies.setdefault(copy.number, copy)
        file_of_spelling: dict[str, str] = {}
        for number, slot_names in sorted(members.items()):
            spelling = slot_names[0] if number == 0 else spelling_of_copy[slot_names[0]]
            file_of_spelling.setdefault(spelling, slot_names[0])
        collisions = {
            number: slot_names
            for number, slot_names in sorted(members.items())
            if len(slot_names) > 1
        }
        groups.append(
            Group(
                folder,
                plain_names[key],
                copies,
                all_copies,
                key in nested_keys,
                list(file_of_spelling.values()),
                collisions,
            )
        )
    # A file that is also the plain file of a group is accounted for there.
    grouped = {
        name
        for members in numbered.values()
        for slot_names in members.values()
        for name in slot_names
    }
    return groups, [folder / name for name in lone_names if name not in grouped]


def group_unchanged(group: Group, *, include_related_junctions: bool = False) -> bool:
    """Rebuild the ladder to catch new slots, collisions and nested groups before moving.

    Args:
        group: The group as checked.
        include_related_junctions: Count junctions in parent and child groups as the
            mirror comparison does. A junction at the group's own plain name or a copy
            number always occupies that name.

    Returns:
        bool: Whether its membership, names and metadata are unchanged.

    Raises:
        OSError: If a parent is linked or the folder cannot be inspected.
    """
    fileops.check_folders(group.folder)
    names = set()
    for name, member in _related_names(group.plain_name, os.listdir(group.folder)):
        path = group.folder / name
        if not S_ISDIR(path.lstat().st_mode) or (
            (member or include_related_junctions) and path.is_junction()
        ):
            names.add(name)
    current, _ = groups_in_folder(group.folder, names)
    return group in current


def check_nesting(group: Group, names: Iterable[str]) -> None:
    """Recheck rule 9 for a planned group against one current folder listing.

    Args:
        group: The group as checked.
        names: All entry names in its folder, including directories.

    Raises:
        OSError: If the group is now nested or a relevant entry cannot be inspected.
    """
    # Put back names that cleanup has moved. Neither a change in capitals nor giving
    # the kept copy a previously missing plain name should add a file to this check.
    key = group_key(group.plain_name)
    original = {copy.path.name for copy in group.copies.values()}
    known = {group_key(name) for name in original} | {key}
    files = set()
    for name, _ in _related_names(group.plain_name, names):
        if group_key(name) in known:
            continue
        path = group.folder / name
        try:
            # lstat reports Windows junctions as directories. The scan prunes them.
            if not S_ISDIR(path.lstat().st_mode):
                files.add(name)
        except FileNotFoundError:
            continue
    if not files:
        return
    current, _ = groups_in_folder(group.folder, original | files)
    if any(g.nested and group_key(g.plain_name) == key for g in current):
        raise OSError(f"nested copies involving {group.plain_name} (rule 9)")


def _related_names(plain_name: str, names: Iterable[str]) -> Iterator[tuple[str, bool]]:
    """Select possible members of the group, its parent or its children before reading metadata.

    Args:
        plain_name: The planned group's plain name.
        names: A fresh folder listing, including directories.

    Yields:
        Each name that can affect membership or nesting and whether it belongs directly
        to the planned group.
    """
    key = group_key(plain_name)
    parent = parse_copy_name(plain_name)
    base = parent[0] if parent else plain_name
    keys = {key, group_key(base)}
    # A number can go before a dot or at the end. Only use the part before the first
    # dot to rule names out, since removing a number can change the suffix of a dotfile.
    prefix = group_key(base.partition(".")[0])
    for name in names:
        folded = group_key(name)
        if not folded.startswith(prefix):
            continue
        if folded in keys:
            yield name, folded == key
            continue
        parsed = parse_copy_name(name)
        if parsed is None:
            continue
        plain_key = group_key(parsed[0])
        if plain_key in keys:
            yield name, plain_key == key
            continue
        # A child's plain name is itself a copy of this group, as in x (2) (1).md.
        child = parse_copy_name(parsed[0])
        if child is not None and group_key(child[0]) == key:
            yield name, False


def _stat_copy(path: Path, number: int) -> CopyFile:
    """Record metadata for the group entry itself without following a file link.

    Args:
        path: The file.
        number: Its copy number (0 for the plain file).

    Returns:
        CopyFile: Size and modification time, both None if the file cannot be stat'ed.
    """
    try:
        stat = path.lstat()
    except OSError:
        return CopyFile(path, number, None, None)
    return CopyFile(path, number, stat.st_size, stat.st_mtime_ns)
