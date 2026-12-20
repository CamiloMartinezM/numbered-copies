"""Walk folder trees and format file sizes.

`find_files` lists the files below a folder that match extensions or name patterns, with a
depth limit, excluded folder names, and a callback for folders that cannot be listed. It can
return paths exactly as walked, and when links are not followed it skips Windows junctions
as well as symlinks, which `os.walk` alone does not. `find_dirs` lists folders. Both use
`walk_tree`, which the scan uses directly to collect files and folders in one pass.
`format_size_bytes` turns a byte count into a readable size.

The scan uses only some of these options. The rest are kept on purpose, with a test each,
because planned features will use them beyond the scan.
"""

from __future__ import annotations

import fnmatch
import math
import os
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, overload

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Sequence

__all__ = ["find_dirs", "find_files", "format_size_bytes", "walk_tree"]


@overload
def find_files(
    folder: str | Path,
    *,
    extensions: str | list[str] | None = None,
    name_patterns: str | list[str] | None = None,
    depth: int | None = None,
    case_sensitive: bool = False,
    followlinks: bool = True,
    as_path: Literal[False] = False,
    resolve: bool = True,
    exclude_dirs: Sequence[str] | None = None,
    onerror: Callable[[OSError], None] | None = None,
) -> list[str]: ...


@overload
def find_files(
    folder: str | Path,
    *,
    extensions: str | list[str] | None = None,
    name_patterns: str | list[str] | None = None,
    depth: int | None = None,
    case_sensitive: bool = False,
    followlinks: bool = True,
    as_path: Literal[True],
    resolve: bool = True,
    exclude_dirs: Sequence[str] | None = None,
    onerror: Callable[[OSError], None] | None = None,
) -> list[Path]: ...


def find_files(
    folder: str | Path,
    *,
    extensions: str | list[str] | None = None,
    name_patterns: str | list[str] | None = None,
    depth: int | None = None,
    case_sensitive: bool = False,
    followlinks: bool = True,
    as_path: bool = False,
    resolve: bool = True,
    exclude_dirs: Sequence[str] | None = None,
    onerror: Callable[[OSError], None] | None = None,
) -> list[str] | list[Path]:
    """Recursively finds all files matching given extensions and/or name patterns.

    This function traverses the directory tree and returns a sorted list of file paths
    that satisfy the search criteria. At least one of `extensions` or `name_patterns` must be
    provided. `None` means no filter on that criterion, while an empty list matches no file.

    Args:
        folder (str | Path): Path to the folder to search.
        extensions (str | list[str] | None, optional): A single file extension (e.g., ".txt")
            or a list of extensions to search for (e.g., [".jpg", ".png"]).
        name_patterns (str | list[str] | None, optional): A single glob-style pattern
            (e.g., "report_*") or a list of patterns to match against the full filename.
            `"*"` matches every filename. An empty string matches none.
        depth (int | None, optional): The maximum depth to recurse.
            0 means only the root folder. None or -1 means unlimited depth. Defaults to None.
        case_sensitive (bool, optional): If True, the extension, name, and excluded-folder
            matches are case-sensitive. Defaults to False (e.g., ".jpg" will match ".JPG").
        followlinks (bool, optional): If True, the search will traverse into directories that are
            symbolic links or Windows junctions. If False, it enters neither; note that
            `os.walk` itself would still enter junctions. Defaults to True.
        as_path (bool, optional): If True, returns a list of Path objects instead of strings.
        resolve (bool, optional): If True, returns absolute, resolved paths. If False, returns
            the paths as walked from `folder` as given, which keeps them inside that folder
            even when it is reached through a mapped drive or link. Defaults to True.
        exclude_dirs (Sequence[str] | None, optional): Glob patterns matched against folder
            names; a matching folder and everything below it are skipped. Defaults to None.
        onerror (Callable[[OSError], None] | None, optional): Called with the error for each
            folder that cannot be listed. Defaults to None, which skips such folders silently.

    Returns:
        (list[str] | list[Path]): A sorted list of file paths matching the criteria.

    Raises:
        ValueError: If neither `extensions` nor `name_patterns` is given.
    """
    if extensions is None and name_patterns is None:
        raise ValueError("At least one of `extensions` or `name_patterns` must be provided.")
    if extensions == [] or name_patterns == []:
        # An empty list is a filter that nothing passes, not a missing filter.
        return []

    folder_path = Path(folder).resolve() if resolve else Path(folder)
    found_files: list[Any] = []

    # --- Normalize Extensions ---
    ext_set = set()
    if extensions:
        ext_list = [extensions] if isinstance(extensions, str) else extensions
        for ext in ext_list:
            normalized_ext = f".{ext.lstrip('.')}"
            ext_set.add(normalized_ext if case_sensitive else normalized_ext.lower())

    # --- Normalize Name Patterns ---
    pattern_list = []
    if name_patterns is not None:
        pattern_list = [name_patterns] if isinstance(name_patterns, str) else name_patterns
        if not case_sensitive:
            pattern_list = [p.lower() for p in pattern_list]

    walk = walk_tree(
        folder_path,
        depth=depth,
        case_sensitive=case_sensitive,
        followlinks=followlinks,
        exclude_dirs=exclude_dirs,
        onerror=onerror,
    )
    for dirpath, _dirnames, filenames in walk:
        for filename in filenames:
            # Create a full Path object for matching and storage
            f = Path(dirpath) / filename

            # Prepare file attributes for comparison
            file_name_to_check = f.name if case_sensitive else f.name.lower()
            file_suffix_to_check = f.suffix if case_sensitive else f.suffix.lower()

            # --- Apply Filters ---
            passes_ext_filter = not ext_set or file_suffix_to_check in ext_set

            passes_name_filter = not pattern_list or any(
                # `fnmatchcase`, like `find_dirs`, so `case_sensitive` means the same everywhere
                fnmatch.fnmatchcase(file_name_to_check, p)
                for p in pattern_list
            )

            if passes_ext_filter and passes_name_filter:
                path = f.resolve() if resolve else f
                found_files.append(path if as_path else str(path))

    return sorted(found_files)


def find_dirs(
    folder: str | Path,
    *,
    name_patterns: str | list[str] = "*",
    depth: int | None = None,
    case_sensitive: bool = False,
    followlinks: bool = True,
    resolve: bool = True,
    exclude_dirs: Sequence[str] | None = None,
    onerror: Callable[[OSError], None] | None = None,
) -> list[Path]:
    """Recursively finds all folders below `folder` whose names match the patterns.

    The walk is the one `find_files` uses, so `depth`, `followlinks`, `exclude_dirs`, and
    `onerror` behave the same way. The root folder itself is not listed; a folder directly
    inside it has depth 1.

    Args:
        folder (str | Path): Path to the folder to search.
        name_patterns (str | list[str], optional): Glob patterns matched against folder names.
            Defaults to "*" (every folder).
        depth (int | None, optional): The deepest folder level to list. None or -1 means
            unlimited depth. Defaults to None.
        case_sensitive (bool, optional): If True, name matches are case-sensitive.
            Defaults to False.
        followlinks (bool, optional): If True, linked folders are listed and walked into.
            Defaults to True.
        resolve (bool, optional): If True, returns absolute, resolved paths; otherwise the
            paths as walked from `folder`. Defaults to True.
        exclude_dirs (Sequence[str] | None, optional): Glob patterns for folder names to skip
            together with everything below them. Defaults to None.
        onerror (Callable[[OSError], None] | None, optional): Called with the error for each
            folder that cannot be listed. Defaults to None.

    Returns:
        list[Path]: A sorted list of matching folder paths.
    """
    folder_path = Path(folder).resolve() if resolve else Path(folder)
    patterns = [name_patterns] if isinstance(name_patterns, str) else name_patterns
    if not case_sensitive:
        patterns = [p.lower() for p in patterns]

    found: list[Path] = []
    walk = walk_tree(
        folder_path,
        depth=depth,
        case_sensitive=case_sensitive,
        followlinks=followlinks,
        exclude_dirs=exclude_dirs,
        onerror=onerror,
    )
    for dirpath, dirnames, _filenames in walk:
        for dirname in dirnames:
            name = dirname if case_sensitive else dirname.lower()
            if any(fnmatch.fnmatchcase(name, p) for p in patterns):
                path = Path(dirpath) / dirname
                found.append(path.resolve() if resolve else path)
    return sorted(found)


def format_size_bytes(
    size_bytes: float,
    *,
    style: Literal["auto", "detailed", "bytes_and_gib"] = "auto",
) -> str:
    """Convert a byte count to a human-readable string.

    Args:
        size_bytes (float): Number of bytes.
        style (Literal["auto", "detailed", "bytes_and_gib"]): Output format.

            * ``"auto"`` (default) -- picks the best single unit up to TB, e.g. ``"1.23 MB"``;
              larger sizes stay in TB, e.g. ``"1024.0 TB"`` for 1 PiB.
            * ``"detailed"`` -- always shows both MB and GB, e.g.``"1,234.5678 MB (1.2056 GB)"``.
            * ``"bytes_and_gib"`` -- raw byte count plus GiB, e.g. ``"123456 bytes (0.0011 GiB)"``.

    Returns:
        str: Human-readable size string.
    """
    size_bytes_int = max(0, int(size_bytes))

    if style == "detailed":
        if size_bytes_int == 0:
            return "0.0000 MB (0.0000 GB)"
        mb = size_bytes_int / (1024**2)
        gb = size_bytes_int / (1024**3)
        return f"{mb:,.4f} MB ({gb:,.4f} GB)"

    if style == "bytes_and_gib":
        if size_bytes_int == 0:
            return "0 bytes (0.0000 GiB)"
        gib = float(size_bytes_int) / (1024.0**3)
        return f"{size_bytes_int} bytes ({gib:.4f} GiB)"

    if size_bytes_int == 0:
        return "0B"
    size_name = ("B", "KB", "MB", "GB", "TB")
    i = min(math.floor(math.log(size_bytes_int, 1024)), len(size_name) - 1)
    p = math.pow(1024, i)
    s = round(size_bytes_int / p, 2)
    if s >= 1024 and i < len(size_name) - 1:
        # Rounding reached 1024 of this unit, so show it in the next unit up.
        i += 1
        s = round(size_bytes_int / math.pow(1024, i), 2)
    return f"{s} {size_name[i]}"


def walk_tree(
    folder: Path,
    *,
    depth: int | None,
    case_sensitive: bool,
    followlinks: bool,
    exclude_dirs: Sequence[str] | None,
    onerror: Callable[[OSError], None] | None,
) -> Iterator[tuple[str, list[str], list[str]]]:
    """Yield `os.walk` triples with depth limits, excluded folders, and link pruning applied.

    Args:
        folder: Folder to walk.
        depth: Deepest folder level whose files are yielded; None or negative is unlimited.
        case_sensitive: Whether excluded-folder patterns match case-sensitively.
        followlinks: Whether to walk into symlinked folders and Windows junctions.
        exclude_dirs: Glob patterns for folder names to skip with their subtrees.
        onerror: Called with the error for each folder that cannot be listed.

    Yields:
        tuple[str, list[str], list[str]]: The folder path, the subfolders that will be walked,
            and the file names in that folder.
    """
    excluded = [p if case_sensitive else p.lower() for p in exclude_dirs or []]
    for dirpath, dirnames, filenames in os.walk(
        str(folder), onerror=onerror, followlinks=followlinks
    ):
        # --- Depth Control ---
        if depth is not None and depth >= 0:
            # Calculate current depth relative to the root folder
            rel_path = Path(dirpath).relative_to(folder)
            current_depth = 0 if str(rel_path) == "." else len(rel_path.parts)
            if current_depth > depth:
                del dirnames[:]
                continue
            if current_depth == depth:
                del dirnames[:]

        # --- Excluded folders and links (pruning `dirnames` stops os.walk descending) ---
        kept = []
        for name in dirnames:
            folded = name if case_sensitive else name.lower()
            if any(fnmatch.fnmatchcase(folded, p) for p in excluded):
                continue
            path = Path(dirpath) / name
            if not followlinks and (path.is_symlink() or path.is_junction()):
                continue
            kept.append(name)
        dirnames[:] = kept
        yield dirpath, dirnames, filenames
