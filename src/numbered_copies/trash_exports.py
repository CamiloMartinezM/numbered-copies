"""Read local Remotely Save plan history and optional Google Drive trash metadata."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import PurePosixPath
from typing import NoReturn

__all__ = [
    "FILE_PULLS",
    "LOCAL_MISSING",
    "REMOTE_MISSING",
    "SKIP_FOLDERS",
    "DriveFile",
    "Plan",
    "SyncPlans",
    "check_name",
    "drive_files",
    "sync_plans",
]

LOCAL_MISSING = "local_is_deleted_thus_also_delete_remote"
REMOTE_MISSING = "remote_is_deleted_thus_also_delete_local"
FILE_PULLS = {
    "remote_is_created_then_pull",
    "remote_is_modified_then_pull",
    "conflict_created_then_keep_remote",
    "conflict_modified_then_keep_remote",
}
SKIP_FOLDERS = {".obsidian", "_debug_remotely_save"}
_DECISIONS = {LOCAL_MISSING, REMOTE_MISSING, *FILE_PULLS}
_META = "/$@meta"
_TRIGGERS = {"manual", "auto", "auto_once_init", "auto_sync_on_save", "dry"}
_BLOCK = re.compile(r"```json[ \t]*\r?\n(.*?)\r?\n```(?=\s|$)\s*", re.DOTALL)


@dataclass(frozen=True, order=True)
class Plan:
    """One proposed change, ordered by generation time in milliseconds."""

    time: int
    path: str
    trigger: str
    decision: str


@dataclass
class SyncPlans:
    """Only active plans have validated note paths. Dry paths are display labels."""

    active: list[Plan] = field(default_factory=list)
    dry: list[Plan] = field(default_factory=list)


@dataclass(frozen=True)
class DriveFile:
    """A trashed Drive item with an optional path supplied by the reviewer."""

    id: str
    name: str
    time: str
    path: str | None
    sha256: str | None


def sync_plans(text: str) -> SyncPlans:
    """Read every fenced plan and separate live note evidence from dry runs.

    Args:
        text: A complete Export Sync Plans Markdown document.

    Returns:
        SyncPlans: Chronological lists of active proposals for live Markdown
            notes and dry proposals whose paths are for display only.

    Raises:
        ValueError: If any block, service, timestamp or relevant decision is unsafe.
    """
    plans = SyncPlans()
    text = text.strip()
    if text == "No sync plans history found":
        return plans
    if not text.startswith("Sync plans found:"):
        raise ValueError("Expected a Remotely Save sync plans export.")
    text = text.removeprefix("Sync plans found:").lstrip()
    pos = 0
    while match := _BLOCK.match(text, pos):
        data = _object(match[1])
        meta = data.pop(_META, None)
        if not isinstance(meta, dict) or meta.get("key") != _META:
            raise ValueError("Missing or invalid sync plan metadata.")
        notes = meta.get("sideNotes")
        if not isinstance(notes, dict) or notes.get("service") != "googledrive":
            raise ValueError("Expected a googledrive sync plan.")
        time, trigger = notes.get("generateTime"), notes.get("triggerSource")
        if (
            type(time) is not int
            or time <= 0
            or not isinstance(trigger, str)
            or trigger not in _TRIGGERS
        ):
            raise ValueError("Invalid sync plan generateTime or triggerSource.")
        for path, entry in data.items():
            if not isinstance(entry, dict) or entry.get("key") != path:
                raise ValueError(f"Invalid sync plan entry: {path!r}")
            decision = entry.get("decision")
            if not isinstance(decision, str) or not decision:
                raise ValueError(f"Invalid sync plan decision: {path!r}")
            if decision not in _DECISIONS:
                continue
            if path.endswith("/"):
                raise ValueError(f"File decision on a sync plan folder key: {path!r}")
            if trigger == "dry":
                proposals = plans.dry
            else:
                check_name(path.split("/")[-1])
                if not path.casefold().endswith(".md"):
                    continue
                _check_note(path)
                proposals = plans.active
            if entry.get("change") is not True:
                raise ValueError(f"Inconsistent sync plan entry: {path!r}")
            proposals.append(Plan(time, path, trigger, decision))
        pos = match.end()
    if not pos or pos != len(text):
        raise ValueError("Incomplete or malformed sync plans export.")
    plans.active.sort()
    plans.dry.sort()
    return plans


def drive_files(text: str) -> list[DriveFile]:
    """Read a complete files.list export without guessing where an item belonged.

    Args:
        text: Local JSON with optional reviewer-added vault paths.

    Returns:
        list[DriveFile]: Trashed items, including unmapped ones.

    Raises:
        ValueError: If the list is incomplete or an item is invalid.
    """
    data = _object(text)
    rows = data.get("files")
    if (
        not isinstance(rows, list)
        or "nextPageToken" in data
        or data.get("incompleteSearch", False) is not False
    ):
        raise ValueError("Expected a complete Drive trash listing without nextPageToken.")
    files = []
    ids = set()
    for row in rows:
        if not isinstance(row, dict) or row.get("trashed") is not True:
            raise ValueError("Expected trashed Drive files.")
        id_, name = row.get("id"), row.get("name")
        if not isinstance(id_, str) or not id_.strip() or not id_.isprintable() or id_ in ids:
            raise ValueError("Invalid or duplicate Drive ID.")
        ids.add(id_)
        if not isinstance(name, str) or not name or not name.isprintable():
            raise ValueError(f"Invalid name for Drive ID {id_!r}")
        if "trashedTime" in row:
            time = row["trashedTime"]
            if (
                not isinstance(time, str)
                or "T" not in time
                or datetime.fromisoformat(time).tzinfo is None
            ):
                raise ValueError(f"Invalid Drive trashedTime for {id_!r}")
        path = row.get("path")
        if "path" in row:
            if not isinstance(path, str) or path.split("/")[-1] != name:
                raise ValueError(f"Drive path must match the name of {id_!r}")
            _check_note(path)
        digest = row.get("sha256Checksum")
        if "sha256Checksum" in row:
            if not isinstance(digest, str) or not re.fullmatch("[0-9a-fA-F]{64}", digest):
                raise ValueError(f"Invalid Drive sha256Checksum for {id_!r}")
            digest = digest.lower()
        files.append(DriveFile(id_, name, row.get("trashedTime", "unknown"), path, digest))
    return files


def check_name(name: str) -> None:
    """Reject ambiguous path components before any platform can normalize them."""
    device = name.partition(".")[0].rstrip().upper()
    if (
        not name
        or not name.isprintable()
        or name.endswith((" ", "."))
        or any(c in name for c in '<>:"/\\|?*')
        or device in {"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$"}
        or re.fullmatch(r"(COM|LPT)[0-9¹²³]", device)
    ):
        raise ValueError(f"Unsafe name: {name!r}")


def _check_note(path: str) -> None:
    """Accept only literal, relative, slash-separated live Markdown paths."""
    for name in path.split("/"):
        check_name(name)
        if name.casefold() == ".trash" or name.casefold() in SKIP_FOLDERS:
            raise ValueError(f"Expected a live note path: {path!r}")
    if PurePosixPath(path).suffix.casefold() != ".md":
        raise ValueError(f"Expected a Markdown note: {path!r}")


def _object(text: str) -> dict[str, object]:
    """Require one JSON object with no duplicate keys or nonstandard constants."""
    data = json.loads(text, object_pairs_hook=_unique_keys, parse_constant=_invalid_number)
    if isinstance(data, dict):
        return data
    raise ValueError("Expected a JSON object.")


def _unique_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    """Prevent a later field or decision from hiding an earlier one."""
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate JSON key.")
    return result


def _invalid_number(value: str) -> NoReturn:
    """Reject NaN and infinity in JSON exports."""
    raise ValueError(f"Invalid JSON number: {value}")
