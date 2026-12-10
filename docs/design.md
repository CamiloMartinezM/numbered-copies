# Design

This document explains why `numbered-copies` works the way it does. `README.md` describes how to use it.

## Problem

Sync clients sometimes leave several versions of one file side by side as `name.ext`, `name (1).ext`, `name (2).ext`. A common source is a client that uploads a new same-name file to cloud storage instead of updating the existing one: some services, Google Drive among them, allow several files with the same name in one folder, and their desktop clients show them locally with numbers. The highest number is usually the latest version, but not always. A later version can be smaller because text was deleted, and numbered names can belong to unrelated documents. Deleting the wrong copy loses work, so the tool checks before it changes anything.

## Goals

- Find every group of numbered copies in a folder tree, deterministically: the same folder state always gives the same groups, results, and report.
- Check a fixed set of rules and show each as green (fine), yellow (a warning), or red (do not proceed), with counts and the groups that fail.
- Clean up only what the rules clear, or what a person reviewed and accepted, keeping the highest-numbered copy under the plain name.
- Lose nothing: back up every copy before anything is deleted, record every action with its hash, and stop when a file no longer matches what the check saw.

## Non-goals

- Restoring another folder from the kept copies, or merging the contents of different copies.
- Cleaning numbered folders: they are reported, never changed.
- Talking to any cloud API: the tool sees only the local file system.

## Vocabulary

| Term | Meaning |
|---|---|
| Plain file | `name.ext` |
| Copy N | `name (N).ext`: one space, then a positive number without leading zeros in parentheses, before the last extension as `pathlib` defines it, or before `.tar.gz`, `.tar.bz2`, `.tar.xz` and `.tar.zst` |
| Group | A plain name and its copies in one folder, with at least two files; names that differ only in case belong to one group |
| Ladder | The copy numbers present in a group |
| Kept copy | The highest-numbered copy, `(max)` |
| Lone numbered file | `name (N).ext` with N below 1000 that is in no group: its folder holds no plain file and no other copy of its plain name |
| Clear, warned, flagged | A group with no yellow or red result; with yellow but no red; with any red |

A group needs two files because a lone numbered name, such as `Holiday (2001).md` or a single `Report (1).pdf`, duplicates nothing. Counting it would also make year-like names nest real copies (`Budget (2019).md` and `Budget (2019) (1).md` would be nested in a phantom `Budget.md` group).

A lone numbered file is still worth a mention, though: when a sync client deletes only some of several same-name files, the survivor can be a lone `name (1).ext`. So `scan` and `check` list lone numbered files under their own heading after the summary, and the `--json` report has them as `lone_files`. Only numbers below 1000 count, because a larger number such as `(2001)` looks like a year. The list is for information: it never changes the verdict or the exit code, and `clean` never touches these files.

Plain names are compared with `str.casefold()` on every platform. Windows and macOS file systems and most sync-client folders ignore case, so `Notes.md` and `notes (1).md` are one group, and a Linux folder gets the same groups as a Windows one. A group's plain name is spelled like its plain file; without one, like the kept copy without its number. When the files do not all spell the plain name alike (`a.md`, `a (1).md`, `A (2).md`), rule 2 is red and names the spellings; a person can accept that, and the cleanup then gives the kept copy the plain name's spelling. Two files for one ladder slot (`a (1).md` and `A (1).md`) can exist only on a case-sensitive file system; they make rule 9 red.

Nesting is decided by names, not by files. A group is nested when its plain name is itself a copy name of another group's plain name in the same folder (`a.md`, `a (1).md`, `a (2) (1).md` and `a (2) (2).md` nest the groups of `a.md` and `a (2).md`), even when the file between them, `a (2).md`, is missing, because cleaning both groups would leave `a.md` and a new `a (2).md` for another pass. A plain name that is a copy name of nothing with a group stays an ordinary group: `Budget (2019).md` and `Budget (2019) (1).md` are not nested.

Browsers write the number before a compound extension (`archive (1).tar.gz`) and some sync clients before the last one (`archive.tar (1).gz`). Both are copy 1 of `archive.tar.gz`, and one folder can hold both, so they join one group under that plain name and the kept copy is renamed to it. If both spellings carry the same number, two files share a slot and rule 9 is red. Only the four extensions above count, so `v1.2 (1).txt` and `report (1).final.pdf` are read as they always were.

## Rules

| # | Rule | Fails as | Why |
|---|---|---|---|
| 1 | Every group has the same highest copy number | yellow | Describes the folder as a whole; it says nothing about any one group |
| 2 | The ladder is complete: plain file and copies 1 to max, all spelled alike | red | A gap or a missing plain file means the history is not the simple one the tool assumes; such files may be distinct documents. Names that differ in case (`a.md`, `A (2).md`) form one group, but the cleanup would respell one of them, so a person looks first |
| 3 | `(max)` is the largest copy in bytes | red | A smaller latest copy may have lost content |
| 4 | `(max)` has at least as many characters as the plain file | red | The same check in characters, which UTF-8 byte counts can hide |
| 5 | `(max)` has at least as many characters as every other copy | red | As rule 4, against every copy |
| 6 | `(max)` is the newest copy | red; yellow on a tie with different content | The kept copy should be the latest version |
| 7 | The newest copy is the largest | red; yellow on an ambiguous newest | The latest version should not be smaller than an older one |
| 8 | No line of another copy is missing from `(max)` | yellow | Lines that only older copies have would be gone after the cleanup; edits look the same, so this warns rather than blocks |
| 9 | Every copy is readable, `(max)` is not empty, no group is nested in another, and no two files share a copy number | red, never acceptable | Without these, no decision is safe |
| 10 | Every folder was listed and none is named like a copy | yellow | An unlistable folder makes the report incomplete; numbered folders are out of scope |

Rules 4, 5 and 8 compare UTF-8 text (up to 64 MiB) and are n/a otherwise. If other copies are text but `(max)` is not, rules 4 and 5 are red: a readable note replaced by unreadable bytes must not pass. When a copy cannot be read, rules 3 to 8 are n/a for that group and rule 9 explains why, so no comparison rests on missing data.

The folder verdict is the worst result. `check` exits with 0, 1, or 2 for green, yellow, or red, so scripts can stop on red.

## Review and acceptance

A red group needs a person to look at it. `check --write-flagged FILE` writes every flagged group as a commented-out entry, `# <fingerprint>  <relative path>`, after a comment listing its red results. Removing the `# ` accepts the group: `--accept FILE` then treats its red results for rules 2 to 7 as yellow. Rule 9 cannot be accepted.

- Entries start commented out, so an unedited file accepts nothing.
- The fingerprint is a hash over every copy number and its content hash. If the group changes after the review, for example when a new copy appears, the acceptance lapses and the tool reports it.
- A line that is neither a comment nor a fingerprint and a path is an error, so a typo cannot silently accept or skip a group.

## Cleanup

`clean` runs the same check, prints the plan, and changes nothing without `--apply`. It cleans clear and accepted groups by default; warned groups need `--include-warned`, because a warning should be acknowledged. A flagged group stops the whole cleanup unless `--skip-flagged` leaves flagged groups out.

For each group:

1. Every copy must still have the size, modification time, and SHA-256 the check recorded, and the copies to delete must not be read-only. Otherwise the group is skipped untouched, rather than half cleaned.
2. Every copy, the kept one too, is copied into the backup folder, keeping its relative path, and each backup's hash is verified. Backing up the kept copy means no race between the check and a deletion can lose it.
3. The other copies are deleted from the highest number down to the plain file, each verified again right before it is deleted.
4. The kept copy takes the plain name. It is first located by hash under its own name, the plain name, or another copy name, because a sync client may already have renamed or renumbered it.
5. The plain name must then hold the kept copy's hash. Every action and the group's outcome go into `manifest.json` in the backup folder, which is rewritten after each group and also when a run is interrupted.

The backup folder must lie outside the scanned folder and be empty, so backups never mix between runs. A run stops at the first group where something no longer matches; a group that changed before anything was touched is skipped and the run continues.

Deleting from the highest number down matters in synced folders. Desktop sync clients may renumber the remaining siblings after a deletion. Removing the higher copies first keeps the plain file's name stable, and the hash checks before every deletion mean a renumbered file is never deleted by mistake.

## Walking the folder

The walk never follows symlinks or Windows junctions, which Python's `os.walk` enters even when told not to follow links, and it uses paths exactly as walked rather than resolved. Both keep every deletion inside the scanned folder. Folders that cannot be listed are reported through rule 10 instead of silently missing from the report.

## Implementation

- Python 3.12, managed with uv; `cyclopts` for the command line and `rich` for output.
- `src/numbered_copies/`: `files.py` (folder walking), `copies.py` (name parsing, groups, file content), `rules.py` (rules, reports, accept files), `cleanup.py` (plan, backups, manifest), `cli.py` (commands).
- Tests build their folders in `tmp_path` and never touch real folders; `ruff`, `ruff format`, and strict `mypy` gate every change.
