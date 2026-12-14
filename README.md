<h1 align="center">numbered-copies</h1>

<p align="center">
  <b>Find the <code>name (1).ext</code> copies that sync clients leave behind, check which one to keep, and clean up with backups.</b>
</p>

<p align="center">
  <a href="https://github.com/CamiloMartinezM/numbered-copies/actions/workflows/ci.yml"><img src="https://github.com/CamiloMartinezM/numbered-copies/actions/workflows/ci.yml/badge.svg?branch=main" alt="CI"></a>
  <a href="https://github.com/CamiloMartinezM/numbered-copies/actions/workflows/ci.yml"><img src="https://raw.githubusercontent.com/CamiloMartinezM/numbered-copies/badges/tests.svg" alt="Tests"></a>
  <a href="https://github.com/CamiloMartinezM/numbered-copies/actions/workflows/ci.yml"><img src="https://raw.githubusercontent.com/CamiloMartinezM/numbered-copies/badges/coverage.svg" alt="Coverage"></a>
  <img src="https://img.shields.io/badge/python-3.12%20%7C%203.13%20%7C%203.14-blue" alt="Python 3.12, 3.13 and 3.14">
  <img src="https://img.shields.io/badge/platform-Windows%20%7C%20Linux%20%7C%20macOS-lightgrey" alt="Windows, Linux and macOS">
  <a href="https://github.com/astral-sh/ruff"><img src="https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/astral-sh/ruff/main/assets/badge/v2.json" alt="Ruff"></a>
</p>

<p align="center">
  <a href="#install">Install</a> ·
  <a href="#usage">Usage</a> ·
  <a href="#rules">Rules</a> ·
  <a href="#reviewing-flagged-groups">Reviewing flagged groups</a> ·
  <a href="#cleanup">Cleanup</a> ·
  <a href="#development">Development</a>
</p>

<p align="center">
  <img src="docs/demo.gif" alt="A synced folder holds thesis.tex, thesis (1).tex and thesis (2).tex: copy 2 is the newest, but copy 1 is larger. numbered-copies check flags that group red; clean removes the older copies of the two clear groups, with backups, and leaves thesis.tex for review.">
</p>

Sync clients sometimes leave several versions of one file side by side: `notes.md`, `notes (1).md`, `notes (2).md`. The highest number is usually the latest version, but not always: in the animation above, `thesis (2).tex` is the newest copy and still smaller than `thesis (1).tex`. `numbered-copies` finds these groups in any folder (a synced drive, a notes folder, a downloads folder), checks each one against ten rules, and keeps the highest-numbered copy under the plain name only where the check finds nothing wrong, after backing up every copy.

## Highlights

- **Every group in a folder tree.** A plain file and its copies form a group, compared ignoring case, so `Notes.md` and `notes (1).md` belong together, and `archive (1).tar.gz` is a copy of `archive.tar.gz`.
- **Ten rules before any change.** `check` compares the copies' sizes, characters, modification times and lines, and shows each rule as green, yellow or red.
- **Nothing deleted blind.** `clean` is a dry run until `--apply`. It backs up every copy, checks each file's hash right before it deletes the file, and records the plan and every action in a manifest and a journal, so the record survives a run that ends abruptly.
- **Doubtful groups wait for you.** A flagged group stays as it is until you review it (`check --diff`) and accept it (`--accept`).
- **Safe in synced folders.** It deletes from the highest number down and finds the kept copy by its hash when the sync client renumbers the files.
- **Read-only checks.** `scan` and `check` are read-only, so they can run on any folder, on Windows, Linux and macOS.

## Where numbered copies come from

Some cloud storage services, Google Drive among them, allow several files with the same name in one folder. A sync client that uploads a new file on every change, instead of updating the existing one, therefore piles up same-name files, and a desktop sync client shows them on your computer as `name.ext`, `name (1).ext`, `name (2).ext`: the cloud names stay identical, the numbers are added locally. Browsers and file managers produce the same pattern for repeated downloads or copies.

The [Obsidian](https://obsidian.md) sync plugin [Remotely Save](https://github.com/remotely-save/remotely-save) is one known source: with Google Drive as the remote, editing a note that already exists uploads a new file with the same name instead of updating it, and a later sync can pick an older copy and revert the note. [Pull request #1198](https://github.com/remotely-save/remotely-save/pull/1198) proposes a fix that updates existing files in place.

Usually the highest number is the latest version, but not always: a copy can be newer and smaller because text was deleted, and two numbered files can be unrelated documents that merely share a name. The tool therefore checks before it changes anything.

## Install

With [uv](https://docs.astral.sh/uv/), as a command available everywhere:

```sh
uv tool install git+https://github.com/CamiloMartinezM/numbered-copies
numbered-copies --help
```

Or from a clone, for development:

```sh
git clone https://github.com/CamiloMartinezM/numbered-copies
cd numbered-copies
uv sync                       # creates .venv with Python 3.12 (any 3.12 or later works), cyclopts and rich
uv run numbered-copies --help
```

## Usage

```sh
# List the groups from file metadata only (no file is read)
numbered-copies scan ~/Sync

# Read every copy and check the rules; exit code 0 green, 1 yellow, 2 red
numbered-copies check ~/Sync --json report.json --write-flagged flagged.txt

# Show what changed between the copies of warned and flagged groups
numbered-copies check ~/Sync --diff

# Dry run of the cleanup: prints the plan, changes nothing
numbered-copies clean ~/Sync --skip-flagged

# Clean the clear groups: back up every copy, delete the older ones, give the kept copy its plain name
numbered-copies clean ~/Sync --skip-flagged --apply

# Also clean the warned groups
numbered-copies clean ~/Sync --skip-flagged --include-warned --apply
```

Replace `~/Sync` with your folder; on Windows, for example, `"D:\Sync\Documents"`. From a clone, prefix the commands with `uv run`.

`--exclude-dir NAME` (repeatable, glob patterns such as `.git` or `.*`) skips folders with everything below them. Symlinked folders and Windows junctions are never followed.

`scan` and `check` name two kinds of folder under the summary, relative to the scanned folder, up to 20 of each followed by "and N more" (`check --json` keeps the full lists, as `numbered_dirs`, `unreadable_dirs` and `lone_files`, all with absolute paths as walked): numbered folders such as `Projects (1)`, which are never renamed or merged (the groups inside them are cleaned only with `--include-warned`), and folders that could not be listed, whose files are missing from the result. Exit codes of `scan`: 0, or 1 when a folder could not be listed, because groups may then be missing from its list; numbered folders alone leave it at 0.

`check` looks at the `--json` and `--write-flagged` paths before it reads anything: a path that is a folder, or whose parent folder does not exist, is named in a message and ends the command with exit code 2, so a typo costs no check. An existing file is overwritten. Whether a file can be written, for example a read-only one, shows only when it is written, after the verdict: `check` then names the option, the path and the reason, still writes the other report, and exits with 2, so no failure ends in a traceback. An `--accept` file that cannot be opened or read is handled like a malformed one, for `check` and `clean`: "Cannot use the accept file: ..." and exit code 2, before any copy is read.

## Groups and copies

| Term | Meaning |
|---|---|
| Plain file | `name.ext` |
| Copy N | `name (N).ext`: one space, then a positive number without leading zeros in parentheses, before the last extension (`archive.tar (1).gz`, `README (1)`, `.gitignore (1)`), or before `.tar.gz`, `.tar.bz2`, `.tar.xz` and `.tar.zst` (`archive (1).tar.gz`); both archive forms are copies of `archive.tar.gz` and share one group |
| Group | A plain name and its copies in one folder, compared ignoring case (`Notes.md` and `notes (1).md` are one group); at least two files, so a lone `Paper (2001).md` or `Report (1).pdf` is not a group |
| Ladder | The copy numbers present in a group |
| Kept copy | The highest-numbered copy, `(max)` |
| Lone numbered file | `name (N).ext` with N below 1000 that is in no group: no plain file and no other copy of its plain name in its folder, such as a single `notes (1).md` |

A group is **clear** with no yellow or red result, **warned** with yellow but no red, and **flagged** with any red.

`scan` and `check` list lone numbered files under "Lone numbered files" after the summary, and `check --json` has them as `lone_files`, with absolute paths like `numbered_dirs`, because one can be what is left after a sync client deleted its siblings. The list is for information: it never changes the verdict or the exit code, and `clean` never touches these files.

## Rules

| # | Rule | Fails as |
|---|---|---|
| 1 | Every group has the same highest copy number | yellow (describes the folder, not a group) |
| 2 | The ladder is complete: plain file and copies 1 to max, no gaps, all spelled alike (`a.md` and `A (2).md` are not) | red |
| 3 | `(max)` is the largest copy in bytes (ties allowed) | red |
| 4 | `(max)` has at least as many characters as the plain file | red |
| 5 | `(max)` has at least as many characters as every other copy | red |
| 6 | `(max)` is the newest copy | red; yellow when it shares its time with a copy of different content |
| 7 | The newest copy is the largest | red; when copies with different content share the newest time, red if every one of them is smaller than the largest copy, yellow otherwise |
| 8 | No line of another copy is missing from `(max)` | yellow |
| 9 | Safe to act on: every copy readable and unchanged during the check, `(max)` not empty, no nested copies (`a (1) (1).md`, or `a (2) (1).md` next to `a.md` even without `a (2).md`), no two files for one copy number (`a (1).md` and `A (1).md` on a case-sensitive file system) | red, never acceptable |
| 10 | Every folder was listed and none is named like a numbered copy | yellow (numbered folders are reported and never renamed or merged, and each group inside one is warned) |

Rules 4, 5 and 8 apply only to files that decode as UTF-8 text (up to 64 MiB, and without a NUL byte, which marks a file as binary) and show n/a otherwise, for example for PDFs; when `(max)` is text and the plain file (rule 4) or another copy (rule 5) is binary, or the other way round, those rules are red. These rules compare only text and binary copies: an empty copy and a copy above 64 MiB (too large to compare) are left out, neither makes these rules red or yellow, and their detail names the copies that were too large, and the empty ones too when no comparison is left. Characters are Unicode code points; lines are compared exactly, ignoring blank lines, so an edited line counts as missing, and they are counted, so a line that another copy has twice and `(max)` once (`---`, a code fence, `- [ ] todo`) is missing once. Order does not matter: a moved line is not missing.

A copy whose size or modification time differs from the scan's, or that changes while it is read (a sync client still downloading, an editor saving), *changed during the check*: rule 9 names it, rules 3 to 8 show n/a for that group, and the group cannot be accepted. Run `check` again once the files are stable.

A folder is numbered when its whole name ends in ` (N)`, with N as for copies, whatever dots come before: `Projects (1)`, `1. Projects (1)` and `D.v1 (1)` are numbered, `v1.2`, `Report (final)` and `1. Projects` are not. (The text after a folder's last dot is not an extension, so the rule for files, which puts the number before the last extension, does not apply to folders.)

Rule 10 also gives each group inside a numbered folder below the scanned folder, at any depth, a yellow result that names that folder, so `clean` leaves such a group alone unless you pass `--include-warned`, even when you accepted it: an acceptance covers a group's red results, not the folder it lies in. The scanned folder itself does not count, even if its name looks numbered. Rule 10's counts add the folder's own result to one result for each such group.

The verdict is red when any group is flagged, yellow when a group is warned or rule 1 or 10 fails, and green otherwise. A yellow verdict line suggests `--include-warned` only when warned groups exist that the cleanup would leave out; when only rule 1 or 10 is yellow, it says the warning is about the folder and names the rule.

## Reviewing flagged groups

A red result means "look before deleting". To clean a flagged group after you have checked it:

1. `check --write-flagged flagged.txt` writes every flagged group as a commented-out entry, `# <fingerprint>  <relative path>`, after a comment with its red results. The fingerprint identifies the exact copies you are looking at. A group that fails rule 9 cannot be accepted, so it is written as comments only, with its reasons and a note, and has no entry. So is a group whose path holds a character that ends a line (U+2028, U+2029 or U+0085 on Windows; on Linux and macOS also a line feed, a carriage return and other control characters), because an entry could not name it exactly. The file never contains such a character: in the comments it is shown as an escape such as `\u2028`, and a line of the file ends only at a line feed.
2. Look at the groups (`check --diff` shows the line differences) and remove the `# ` in front of the entries you accept, leaving the rest of the line as it is (the path is read exactly as written, spaces included). Be careful with groups without a plain file: numbered names without a plain file are often distinct documents.
3. `clean --accept flagged.txt` treats the accepted groups' red results for rules 2 to 7 as yellow and cleans them (an accepted group inside a numbered folder also needs `--include-warned`). Rule 9 stays red: an entry added by hand for a group that fails it does not accept it, and `check` names the path. If a group's files changed after you reviewed it, its fingerprint no longer matches, the acceptance lapses, and the tool says so.

The kept copy is always `(max)`; to keep a different copy, handle that group by hand.

## Cleanup

`clean` changes nothing without `--apply`, refuses while any group is flagged (unless accepted, or left out with `--skip-flagged`), and asks for confirmation unless `--yes` (end of input at the question counts as "no": it prints "Cancelled; nothing was changed." and exits 1). It cleans clear and accepted groups; warned groups, and accepted groups inside numbered folders, only with `--include-warned`. For each group it:

1. checks that every copy still has the size, modification time and SHA-256 the check recorded, that its files can be deleted and renamed, and, for a group without a plain file, that nothing holds the plain name the kept copy will take (a folder or a link does, even one whose target is gone), and skips the group untouched otherwise, naming what holds the name (see below);
2. copies every copy, the kept one too, into the `files` folder of the backup folder, keeping relative paths, flushes each backup to disk, and verifies its hash after the flush;
3. checks every copy again, the kept one too, against the size, modification time and SHA-256 the check recorded, and lists the folder again for files of the group's name that the check did not see, meaning the plain name or a copy of it under any number, compared ignoring case; folders do not count, a link does even when its target is gone, and a name that differs from a recorded one only in capitals is no new file where the file system says it is the same file, as on Windows and macOS. It skips the group with nothing deleted if a copy changed since its backup or such a file appeared, for example a newer copy that a sync client added, and the detail names the file;
4. flushes the folders of the backups to disk and records the backups in the journal, so that everything needed to undo the group is on disk before anything is deleted, then deletes the other copies from the highest number down to the plain file, verifying each one right before deleting it and recording each one in the journal right after;
5. gives the kept copy the plain name, finding it by hash, under any copy number of the group, if the sync client already renamed or renumbered it. A file, a folder or a link (even one whose target is gone) at the plain name stops the group with "another file took the plain name" instead of being replaced. The name is looked at just before the rename, and on Linux and macOS the rename itself asks the system to refuse an existing name (`renameat2` with `RENAME_NOREPLACE`, `renamex_np` with `RENAME_EXCL`), because a plain rename would replace a file that a sync client wrote in the meantime, without a backup. Where the system call is not available or fails for another reason, the tool hard-links the new name and removes the old one, which also refuses an existing name. Only a system that supports neither, such as some network or FUSE file systems, gets a plain rename after the look, so a file written to the plain name in the instant between the look and the rename is replaced there;
6. verifies that the plain name now holds the kept copy and is the only file of the group's name left in the folder, and rewrites `manifest.json` at the top of the backup folder with every action and hash (the rename is recorded in the journal as soon as it is done). Its `backup` paths point into the `files` folder, so no scanned file, not even one named `manifest.json`, can take the manifest's place.

The backup folder defaults to `~/numbered-copies-backups/<folder name>-<YYYYmmdd-HHMMSS>`, with `-2`, `-3`, ... added when that name is already taken (for example by a run started in the same second), must lie outside the scanned folder, and must be missing or an empty folder (an existing file, or a path below one, is refused). `clean --apply` checks this before it asks for confirmation and exits 2 without changing anything when the folder does not qualify or cannot be examined (an empty folder without permission to list it, for example). Right before the first backup it also reserves the folder for its own run, by creating the folder, or `manifest.json` in an empty one, so that it can never be created twice; a run that finds another run already holding the folder exits 2 with "the backup folder is in use by another run" and changes nothing. Any other file-system error while it creates the folder or writes the first manifest, such as a read-only folder or one that another program removed, also exits 2 with "Not cleaning: ..." and the folder's path, before any file of the scanned folder is touched and any backup is made; a failed first write leaves the empty `manifest.json` in the folder, so the folder must be emptied or removed before the next try. A group where anything goes wrong before its first deletion is skipped and the run goes on: a file that changed after the check, a copy that changed after its backup, a file of the group's name that the check did not see, one that cannot be deleted or renamed, a plain name that a folder, a link or another entry already holds, a backup that cannot be made or does not match, or a deletion that fails before anything was deleted. No file of that group was deleted, and the backups it had made stay in the backup folder and in the manifest. The run stops at the first group where something goes wrong after a deletion, because that group is half cleaned; a file of the group's name that arrives after the first deletion and is still there when the kept copy has the plain name is such a problem, and the detail names it. An interrupted run (Ctrl+C) records the current group's actions in the manifest, unless the manifest cannot be written either: the interrupt carries a note that says so, which `clean` prints together with the backup folder before it exits 130, and the group is in the journal only (see "What is recorded when").

What "can be deleted and renamed" means depends on the system, and the group is checked once, before its first backup:

- Windows: none of the files the group will delete or rename, the kept copy included, is read-only, and every one of them can be opened with delete access, which fails for a file that another program holds open without sharing delete access. The tool probes this through the Windows API (`ctypes`); a file that another program opens after the check can still make its deletion fail, which skips the group when nothing was deleted yet and stops the run otherwise.
- Linux and macOS: the group's folder has write and search permission. The permissions of the files themselves do not matter, so a read-only file in a writable folder is cleaned and a writable file in a read-only folder is not.

Exit codes of `clean`: 0 done or dry run, 1 cancelled or a group skipped, 2 refused (a flagged group, an accept file that cannot be used, or a backup folder that cannot be used), 3 stopped part-way (also when the manifest or the journal could not be written after a group was started), 130 interrupted with Ctrl+C.

### What is recorded when

Two records sit at the top of the backup folder, beside the `files` folder that holds the backups, where no scanned file's name can reach them:

- `manifest.json` is first written before any group is touched. Its `plan` lists every group the run will clean: each copy's path, size, modification time (`mtime_ns`) and SHA-256, the paths that will be deleted (highest number first), the path of the kept copy, and the plain name it will take (`target`). The manifest is rewritten after each group, which adds that group to `groups` with its status, detail and every action; the keys `tool`, `root`, `backup_dir`, `started` and `groups` are the same as before, and the `plan` stays. A new version is flushed to disk before it replaces the old one.
- `journal.jsonl` is created when the first group reaches its deletions. It holds one JSON object per line: `group` (the group's relative path), then the keys of the action as the manifest records it (`action` is `backup`, `delete`, `rename` or `renamed by sync client`, with `path` or `from` and `to`, and `sha256`; a backup also has `backup`, `size` and `mtime_ns`). All of a group's verified backups are recorded before its first deletion, and each deletion and rename right after it happens, before the run changes anything else. Each backup file is flushed to disk with `os.fsync` as it is made, and the folders of the backups (on Linux and macOS) and the journal before the group's first deletion; the journal is flushed after every later line. That is a plain `os.fsync`, so a power loss after a deletion is unlikely, not impossible, to take the backup or its record with it: a backup folder that this run created is not flushed into its parent folder, and on macOS `fsync` does not flush the drive's own cache (`fcntl.F_FULLFSYNC` would; it is not used).

If a run ends abruptly (the terminal window is closed, the process is killed, the machine loses power), the manifest still holds the plan and the groups finished before, and the journal also covers the group that was in progress. To see what happened to the files, compare the plan with the scanned folder: for each path in a plan entry's `delete`, take that copy's `sha256` from the entry's `copies` and look at the file at that path (`Get-FileHash` in PowerShell, `sha256sum` on Linux, `shasum -a 256` on macOS). The copy was deleted when the file is missing or its SHA-256 differs from the plan's. Do not rely on the file being missing: the plain file is in `delete` too, but once the group's rename is done its name holds the kept copy, so it shows another hash, not a missing file. The kept copy itself is not in `delete`; its old name is empty after the rename. The backup of a deleted copy is in the journal: the line with `"action": "backup"` and that file's `path` gives the `backup` path, under `files` in the backup folder, and the `sha256` it must have, the plan's hash for that copy. Copy that file back to `path` to undo the deletion only when nothing is at `path`. When a file is still there with another hash, never copy over it: it can be the kept copy, which holds the plain name once the group's rename is done, or which a sync client renumbered into that name before the run ended. Copy the backup next to it under another name instead. A deletion's own line may be missing when the run ended right after it, but its backup line is not, because the backups are recorded first. A group that was skipped before its first deletion has no journal lines, and nothing of it was deleted. The last line of the journal may be cut short if the power failed while it was written; ignore it.

A manifest or journal that cannot be written after a group was started (an antivirus or indexer holds the file, or the disk is full) ends the run instead of letting it go on without a record. If the journal cannot be written before the group's first deletion, the group is skipped with nothing deleted; after it, the group is stopped, before any further change. If only the manifest cannot be written after a group, the group keeps its outcome. In every case no later group is touched, and the command prints what happened and where the backup folder is, and exits 3. The first write of `manifest.json`, before any group is touched, belongs to the start of the run and is refused with exit 2, as described above.

### Synced folders

- Stop the sync client that created the copies before cleaning, or new copies keep appearing. A new copy of a group skips the group, or stops the run if it arrives after a deletion, instead of being left beside the kept copy under a "done"; run `check` and `clean` again to plan the group with it.
- Deleting in a synced folder deletes in the cloud too (most services keep deleted files in a trash for a while), so the backups are a second safety net.
- A desktop sync client may renumber the remaining siblings after a deletion. The cleanup deletes from the highest number down, verifies every file by hash before touching it, and finds the kept copy by hash before renaming it.

## Development

```sh
uv run pytest
uv run ruff check src tests scripts
uv run ruff format --check src tests scripts
uv run mypy src tests scripts
uv run coverage run -m pytest && uv run coverage report   # coverage, with the lines not run
git config core.hooksPath .githooks   # once per clone: lint and type gate on commit
```

GitHub Actions runs the same checks on every pull request and every push to `main`, with the tests on Linux, macOS and Windows under Python 3.12, 3.13 and 3.14, and keeps the test and coverage badges above up to date.

The animation at the top is drawn by `scripts/make_demo_gif.py`, which runs `check` and `clean` on a demo folder in a temporary folder and draws what they print. After a change to that output, draw it again with `uv run python scripts/make_demo_gif.py`.

`docs/design.md` explains why the tool works the way it does; `AGENTS.md` and `CODING_STANDARDS.md` hold the working rules for contributors and coding agents.
