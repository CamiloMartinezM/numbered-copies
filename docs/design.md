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
| Copy N | `name (N).ext`: one space, then a positive number without leading zeros in parentheses, before the last extension as `pathlib` defines it |
| Group | A plain name and its copies in one folder, with at least two files |
| Ladder | The copy numbers present in a group |
| Kept copy | The highest-numbered copy, `(max)` |
| Clear, warned, flagged | A group with no yellow or red result; with yellow but no red; with any red |

A group needs two files because a lone numbered name, such as `Holiday (2001).md` or a single `Report (1).pdf`, duplicates nothing. Counting it would also make year-like names nest real copies (`Budget (2019).md` and `Budget (2019) (1).md` would share a file with a phantom `Budget.md` group).

## Rules

| # | Rule | Fails as | Why |
|---|---|---|---|
| 1 | Every group has the same highest copy number | yellow | Describes the folder as a whole; it says nothing about any one group |
| 2 | The ladder is complete: plain file and copies 1 to max | red | A gap or a missing plain file means the history is not the simple one the tool assumes; such files may be distinct documents |
| 3 | `(max)` is the largest copy in bytes | red | A smaller latest copy may have lost content |
| 4 | `(max)` has at least as many characters as the plain file | red | The same check in characters, which UTF-8 byte counts can hide |
| 5 | `(max)` has at least as many characters as every other copy | red | As rule 4, against every copy |
| 6 | `(max)` is the newest copy | red; yellow on a tie with different content | The kept copy should be the latest version |
| 7 | The newest copy is the largest | red; yellow on an ambiguous newest | The latest version should not be smaller than an older one |
| 8 | No line of another copy is missing from `(max)` | yellow | Lines that only older copies have would be gone after the cleanup; edits look the same, so this warns rather than blocks |
| 9 | Every copy is readable and unchanged during the check, `(max)` is not empty, and no file belongs to two groups | red, never acceptable | Without these, no decision is safe |
| 10 | Every folder was listed and none is named like a copy | yellow | An unlistable folder makes the report incomplete; numbered folders are out of scope |

Rules 4, 5 and 8 compare UTF-8 text (up to 64 MiB) and are n/a otherwise. A file with a NUL byte is binary, even when every byte is valid UTF-8, so blocks padded with NULs are never compared as text; other control characters (tabs, form feeds) leave a file text. An empty copy is neither text nor binary, and a copy above 64 MiB is *too large to compare* (it is hashed but not read as text). Neither counts as a kind: they never make rules 4, 5 or 8 red or yellow, those rules name the copies that were too large, and a rule is n/a when no comparison is left. An empty `(max)` still fails rule 9. A change of kind between `(max)` and the plain file (rule 4) or any other copy (rule 5) is red in both directions, text to binary and binary to text: a readable note replaced by unreadable bytes must not pass, and neither must a binary document replaced by a text page, such as an HTML error page saved under its name. When a copy cannot be read, rules 3 to 8 are n/a for that group and rule 9 explains why, so no comparison rests on missing data. The scan records every copy's size and modification time, and `check` reads the files later, so the check takes both values again from each open file, before and after reading it. A copy whose size or time differs from the scan's, or that changes during the read, *changed during the check*: it is treated like an unreadable copy, and rule 9 names it. The report therefore never mixes the scan's size and time with a later hash and text. The check does not wait or retry; a new `check` judges the new state.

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
