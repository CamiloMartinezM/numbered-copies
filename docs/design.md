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
- Renaming or merging numbered folders: they are reported and never changed themselves. The groups inside them are warned, and cleaned only when asked.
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
| 7 | The newest copy is the largest | red; on a tie for the newest time between copies with different content, red when every tied copy is smaller than the largest copy, yellow otherwise | The latest version should not be smaller than an older one. A tie leaves it open which copy is the newest, so it only warns when the choice decides the outcome: when every tied copy is smaller than the largest copy, any choice gives a smaller newest version |
| 8 | No line of another copy is missing from `(max)` | yellow | Lines that only older copies have would be gone after the cleanup; edits look the same, so this warns rather than blocks |
| 9 | Every copy is readable and unchanged during the check, `(max)` is not empty, no group is nested in another, and no two files share a copy number | red, never acceptable | Without these, no decision is safe |
| 10 | Every folder was listed and none is named like a copy | yellow, for the folder and for each group inside a numbered folder | An unlistable folder makes the report incomplete. A numbered folder is often a duplicate of its plain-named sibling, so it is never changed and the groups inside it are warned: they are cleaned only when asked |

Rules 4, 5 and 8 compare UTF-8 text (up to 64 MiB) and are n/a otherwise. A file with a NUL byte is binary, even when every byte is valid UTF-8, so blocks padded with NULs are never compared as text; other control characters (tabs, form feeds) leave a file text. The report gives every copy a kind: `text`, `binary`, `empty`, or `too large` (a copy above 64 MiB, hashed but not read as text). Rules 4, 5 and 8 compare only text and binary copies, so they leave empty and too-large copies out: such a copy never makes them red or yellow, they name the copies that were too large, and a rule is n/a when no comparison is left, with a detail that names the empty or too-large copies, or says the copies are not UTF-8 text. An empty `(max)` still fails rule 9. A change of kind between `(max)` and the plain file (rule 4) or any other copy (rule 5) is red in both directions, text to binary and binary to text: a readable note replaced by unreadable bytes must not pass, and neither must a binary document replaced by a text page, such as an HTML error page saved under its name. When a copy cannot be read, rules 3 to 8 are n/a for that group and rule 9 explains why, so no comparison rests on missing data. The scan records every copy's size and modification time, and `check` reads the files later, so the check takes both values again from each open file, before and after reading it. A copy whose size or time differs from the scan's, or that changes during the read, *changed during the check*: it is treated like an unreadable copy, and rule 9 names it. The report therefore never mixes the scan's size and time with a later hash and text. The check does not wait or retry; a new `check` judges the new state.

Rule 10 judges the folder as a whole and also gives each group whose folder is a numbered folder below the scanned folder, or lies inside one, a yellow result naming the outermost such folder. The scanned folder itself never counts, even if its own name looks numbered. Those groups are warned, so `clean` leaves them out without `--include-warned`, accepted or not: a review of a group's files does not cover the folder it lies in. The rule's counts, in the rules table and in the `--json` report, add the folder's own result to one result for each such group.

The folder verdict is the worst result. `check` exits with 0, 1, or 2 for green, yellow, or red, so scripts can stop on red. Rule 10 only counts numbered and unlistable folders in the rules table, so `scan` and `check` also name them, under the summary. `scan` has no rules, and a folder it cannot list leaves groups out of its list without a sign in the table, so it exits 1 then; numbered folders alone do not change its exit code. Reading every copy can take minutes on a streaming drive, so `check` also exits 2 before reading anything when an output path (`--json`, `--write-flagged`) is a folder or has no parent folder: a typo should not cost a whole check. Whether a file can be written, for example with a read-only file, shows only when it is written. `check` then prints the option, the path and the reason, writes the other report all the same, and exits 2: the check was the expensive part, so one report that fails must not take the other with it, and a file-system error is never a traceback.

## Review and acceptance

A red group needs a person to look at it. `check --write-flagged FILE` writes every flagged group after a comment listing its red results, and a group that can be accepted as a commented-out entry, `# <fingerprint>  <relative path>`. Removing the `# ` accepts the group: `--accept FILE` then treats its red results for rules 2 to 7 as yellow. Rule 9 cannot be accepted: a group that fails it is written as comments only, its reasons and a note that it cannot be accepted, with no entry to uncomment, and the count `check` prints says how many groups were written that way.

- Entries start commented out, so an unedited file accepts nothing.
- The fingerprint is a hash over every copy number and its content hash. If the group changes after the review, for example when a new copy appears, the acceptance lapses and the tool reports it.
- An entry is the fingerprint, exactly two spaces (as the tool writes it), and the path to the end of the line, kept exactly as written, so a path that starts or ends with a space still matches its group. Whitespace before the fingerprint is ignored, so removing only the `#` works, and backslashes in the path count as forward slashes.
- A line that is neither a comment nor a fingerprint and a path is an error, so a typo cannot silently accept or skip a group.
- An entry written by hand for a group that fails rule 9 does not accept it: the group stays flagged and unaccepted, and `check` names its path as not acceptable, as it names stale entries. `clean` refuses while a group is flagged, and its refusal suggests `--accept` only when some flagged group can be accepted; it also counts the flagged groups that fail rule 9.

## Cleanup

`clean` runs the same check, prints the plan, and changes nothing without `--apply`. It cleans clear and accepted groups by default; warned groups need `--include-warned`, because a warning should be acknowledged, and so does an accepted group inside a numbered folder, because an acceptance covers a group's red results and not where the group lies. One function, `needs_include_warned`, decides this for both the plan and the yellow verdict line. A folder warning (rule 1 or 10) is no group to include, so the yellow verdict line suggests the option only when warned groups exist that the cleanup would leave out, and otherwise says the warning is about the folder. A flagged group stops the whole cleanup unless `--skip-flagged` leaves flagged groups out. When standard input is closed or empty, the confirmation question gets the answer "no" rather than a crash, so a script that forgets `--yes` changes nothing.

For each group:

1. Every copy must still have the size, modification time, and SHA-256 the check recorded, the group's files must be deletable and renamable (see below), and the plain name must be free for the kept copy. A group with a plain file needs no look at the name, because the plain name is that file, which is deleted before the rename. For a group without one, a folder, a link (a dangling one too) or any other entry under the plain name would stop the run at the rename, after the other copies were deleted, so the name is looked at here without following links, and an error other than "missing" counts as a problem, not as "free". Otherwise the group is skipped untouched, rather than half cleaned, and the detail says what holds the name. The check right before the rename stays, for a name that is taken during the run.
2. Every copy, the kept one too, is copied into the `files` folder of the backup folder, keeping its relative path, and each backup's hash is verified. Backing up the kept copy means no race between the check and a deletion can lose it. The manifest and its temporary file stay at the top of the backup folder, and the backups go one level down, so a scanned file called `manifest.json` (or `manifest.json.tmp`, or `MANIFEST.JSON` on a file system that ignores case) can never share a path with them and lose its backup to the manifest.
3. Every copy, the kept one too, is verified once more against the size, modification time, and SHA-256 the check recorded, now that the backups exist. A copy can change while the backups are made, and the kept copy would otherwise go unnoticed until the other copies were deleted: the search for it by hash comes only after the deletions. A difference skips the group with nothing deleted, and the detail names the copy.
4. The other copies are deleted from the highest number down to the plain file, each verified again right before it is deleted.
5. The kept copy takes the plain name. It is first located by hash under its own name, the plain name, or any other copy name of the group in its folder, even a number the group never had, because a sync client may already have renamed or renumbered it. Only a file with the kept copy's hash is ever renamed.
6. The plain name must then hold the kept copy's hash. Every action and the group's outcome go into `manifest.json` at the top of the backup folder, which is written as soon as the folder exists, rewritten after each group, and also written when a run is interrupted.

The backup folder must lie outside the scanned folder and be missing or an empty folder, so backups never mix between runs. A missing folder must also be creatable: the nearest folder above it that exists must be a folder, so a path below a file is refused, not left to fail at the first `mkdir`. One function checks this; the command runs it before it asks for confirmation, so a bad folder is refused without a question, and `apply_cleanup` runs it again before it creates anything. A file-system error while either one looks at the folder, such as a `PermissionError` on a folder that cannot be listed, is a refusal as well, not a traceback. The paths are stat'ed directly, because `Path.exists` hides every `OSError` from Python 3.14 on, so a folder that cannot be searched would pass the check there and fail after the question; the same guard covers the search for a default name that is not taken. Passing the check does not reserve the folder, though: two runs can both pass it before either writes. So `apply_cleanup` then reserves the folder with an operation that only one run can win, before any backup is made. A folder that was missing is created with `mkdir` and no `exist_ok`, and then (as for a folder that was empty) `manifest.json` is created exclusively. The empty file is the claim, and the manifest's first write replaces it at once, as every later rewrite does. The run that loses is refused with `CleanupRefusedError`, so `clean` exits 2 and nothing is copied. Only a `FileExistsError` from the last two steps means that another run was first, so the parent folders are created before them, outside that mapping. Any other `OSError` while the run creates the folder or writes the first manifest is a refusal too (exit 2, not a traceback), because no file has been copied or deleted yet; the message names the folder, and after a failed first write it asks for what the run left in the folder, the empty `manifest.json` of the claim, to be removed, since the folder is no longer empty. The default name, `<folder name>-<YYYYmmdd-HHMMSS>`, gets `-2`, `-3`, ... when a folder of that name exists, so a run started in the same second as an earlier one gets its own folder. The command picks the name before it asks for confirmation, so two runs that pick it before either has reserved it still race, and the loser is refused instead of renamed. A group where anything goes wrong before its first deletion is skipped and the run continues: a changed file, a plain name that something else holds, a backup that cannot be copied or whose hash differs, a copy, the kept one included, that changed after its backup, a first deletion that fails. Nothing of the group was deleted, so skipping loses nothing, and the backups already made stay in the backup folder and in the group's actions in the manifest. The run stops at the first group where something goes wrong after a deletion, because that group is half cleaned and what comes next is for a person to decide.

What "deletable and renamable" means is decided before the first backup, so a problem gives `skipped` and not `stopped`:

- On POSIX, deleting and renaming need write and search permission on the folder and nothing on the file, so the group's folder is checked with `os.access` and the files are not. A read-only file in a writable folder is cleaned.
- On Windows, the standard library cannot tell that a file is locked before the deletion fails. For every file the group will delete or rename, the kept copy included, the tool first tests the read-only attribute (the delete-access open below succeeds on a read-only file, and only the deletion fails), then opens the file through `ctypes` (`CreateFileW`, `DELETE` access only, every sharing mode, no data access) and closes it at once. That open fails when another program holds the file without sharing delete access, which is what makes a deletion fail with a sharing violation. Python's own `open` is such a program. A read-only kept copy skips the group too, although renaming it would work, so that the attribute is never ignored silently.
- The alternatives were a trial rename and accepting a failure part-way through. A trial rename changes names that sync clients react to, and an undo that fails leaves a group half renamed. A failure part-way leaves the group half cleaned.

The check cannot see a program that opens a file after it ran; its deletion then fails: the group is skipped when that was its first deletion, and the run stops otherwise, with the manifest recording what was done. The `ctypes` code is limited to Windows and sits in one small function of `cleanup.py`. Its tests skip on Windows, and CI runs them on Linux and macOS.

Deleting from the highest number down matters in synced folders. Desktop sync clients may renumber the remaining siblings after a deletion. Removing the higher copies first keeps the plain file's name stable, and the hash checks before every deletion mean a renumbered file is never deleted by mistake.

## Walking the folder

The walk never follows symlinks or Windows junctions, which Python's `os.walk` enters even when told not to follow links, and it uses paths exactly as walked rather than resolved. Both keep every deletion inside the scanned folder. Folders that cannot be listed are reported through rule 10 instead of silently missing from the report.

## Implementation

- Python 3.12 or later, managed with uv; `cyclopts` for the command line and `rich` for output.
- `src/numbered_copies/`: `files.py` (folder walking), `copies.py` (name parsing, groups, file content), `rules.py` (rules, reports, accept files), `cleanup.py` (plan, backups, manifest), `cli.py` (commands).
- Tests build their folders in `tmp_path` and never touch real folders; `ruff`, `ruff format`, and strict `mypy` gate every change.
