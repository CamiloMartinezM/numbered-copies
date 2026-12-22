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
  <a href="#merging-a-numbered-folder">Merge a folder</a> ·
  <a href="#comparing-a-vault-with-a-mirror">Compare a vault</a> ·
  <a href="#reviewing-missing-and-returning-notes">Review trash</a> ·
  <a href="#rules">Rules</a> ·
  <a href="#using-a-trusted-local-copy">Trusted copies</a> ·
  <a href="#reviewing-flagged-groups">Reviewing flagged groups</a> ·
  <a href="#cleanup">Cleanup</a> ·
  <a href="#development">Development</a>
</p>

<p align="center">
  <img src="docs/demo.avif" alt="The check flags a shorter thesis revision and warns about differing spreadsheets. A dry run selects only the meeting notes. After confirmation, cleanup backs up all four versions and keeps copy 3 under the plain name. The thesis and budget stay untouched.">
</p>

Sync clients sometimes leave several versions of one file side by side: `notes.md`, `notes (1).md`, `notes (2).md`. The highest number is usually the latest version, but not always: in the animation above, `thesis (2).tex` is the newest copy and still smaller than `thesis (1).tex`. `numbered-copies` finds these groups in any folder (a synced drive, a notes folder, a downloads folder), checks each one against ten rules, and keeps the highest-numbered copy under the plain name only where the check finds nothing wrong, after backing up every copy.

> [!WARNING]
> **Do not run `clean --apply` on a streamed Google Drive folder.** In a Windows test, cleanup kept the newest bytes and exited 0 with sync paused. After sync resumed, the live note reverted to the oldest contents. In other runs, the newest bytes survived under a different cloud file ID. Cleanup now refuses volumes matching the tested Windows setup, but other mounts can go undetected. Use `scan`, `check` or a dry run for review. Keep an independent copy outside Drive. [See the experiment and its limits](docs/design.md#google-drive-for-desktop-experiment).

## Highlights

- **Every group in a folder tree.** A plain file and its copies form a group, compared ignoring case, so `Notes.md` and `notes (1).md` belong together, and `archive (1).tar.gz` is a copy of `archive.tar.gz`.
- **Ten cleanup rules.** `check` compares the copies' sizes, characters, modification times and lines, and shows each rule as green, yellow or red.
- **Dry run by default.** With `--apply`, cleanup saves a verified snapshot of every copy, then moves older originals into a separate folder so late edits survive too.
- **Review before cleanup.** Inspect flagged groups with `check --diff`. Use `--accept` to keep the highest copy or mark distinct documents `keep-all`. With an independent local copy of the intended version, `--trust-from` can accept matching content automatically.
- **Checks for local renumbering.** It moves older copies from the highest number down and looks for the kept copy by hash if its local name changes. This cannot verify cloud file IDs or revision history.
- **Read-only by default.** `scan` reads metadata. `check` reads the copies and only writes reports you request with `--json` or `--write-flagged`.
- **Find possible reverts.** Before cleanup, `compare` checks vault notes against the mirror's numbered copies. You can restore individual notes after review.
- **Review missing and returning notes.** `review-trash` brings together local notes, vault trash and optional exports. You can quarantine or restore one reviewed file at a time.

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

# Clean the clear groups: back up every copy, move the older ones and rename the kept copy
numbered-copies clean ~/Sync --skip-flagged --apply

# Also clean the warned groups
numbered-copies clean ~/Sync --skip-flagged --include-warned --apply
```

Replace `~/Sync` with your folder; on Windows, for example, `"D:\Sync\Documents"`. From a clone, prefix the commands with `uv run`.

For `scan`, `check` and `clean`, `--exclude-dir NAME` (repeatable, glob patterns such as `.git` or `.*`) skips folders with everything below them. The scan skips symlinked folders and Windows junctions inside the tree.

These three commands collect files and folders in one walk. The summary names numbered folders such as `Projects (1)` and folders that could not be listed. It shows up to 20 relative paths of each kind, followed by "and N more" for longer lists. `check --json` keeps the full lists in `numbered_dirs` and `unreadable_dirs`, with absolute paths as walked. These commands leave the folders themselves in place.

`scan` exits 1 if it could not list a folder, because groups may be missing, and 0 otherwise. Numbered folders alone leave it at 0. An incomplete scan makes rule 10 yellow, so `check` exits 1 unless a red result or another error makes it exit 2.

If the scan root or any of its ancestors is a symlink or Windows junction, the command exits 2 before scanning. The same applies to `--backup-dir` in `clean` and `compare`. Relative paths such as `../notes` work. In `work/project/../notes`, `project` must be an existing, unlinked folder because following a link before stepping up can lead to a different tree.

If multiple files share a copy number, `scan` and `check` list each file and mark the shared number. The JSON report marks every affected file with `"collision": true`. Only the first name in sorted order for each number is read. The other files have sizes and times, with `null` for content fields. Rule 9 keeps the group flagged and prevents cleanup.

Before scanning, `check` validates both report paths. Their parent folders must exist. Use different files for `--json`, `--write-flagged` and `--accept`, even when multiple names refer to the same file.

Windows ignores trailing dots and spaces in ordinary paths. For example, `C:\out\report.` conflicts with both `C:\out\report` and `\\?\C:\out\report` even before the file exists. Verbatim Windows paths such as `\\?\C:\out\report.` keep the final dot. Linux and macOS keep trailing dots and spaces as part of the filename.

Each destination must be new, empty or an earlier report of the same kind. A flagged report is reusable only while all entries remain commented out. Save your review under a separate name before requesting another report.

`check --json` recognizes an earlier report by its versioned tool name and the structure of its records, including rule counts, results, paths, groups and copies. This cannot prove who wrote the file. A file that matches the format can be overwritten, including any extra fields you added. Keep annotations in a separate file.

An invalid path or an unreadable accept file exits with code 2 before scanning. A write failure after the verdict also exits with code 2. The command identifies the affected option, path and reason. When both reports are requested, JSON is written first. A failed write stops the command and any completed report remains available.

## Merging a numbered folder

When `D.v1` and `D.v1 (1)` contain different documents, use `merge-folders` to bring them together for review. **Make both trees available locally, close editors and pause sync through recovery.** Moving files can cause cloud deletions when sync resumes. This command works only on local paths and cannot guarantee what a cloud service or vault sync client will do.

```sh
# Preview all moves and folder changes without writing
numbered-copies merge-folders "D.v1 (1)"

# After reviewing the plan, use a fresh backup folder on the same filesystem
numbered-copies merge-folders "D.v1 (1)" --apply --backup-dir ../merge-backup

# Inspect the resulting groups separately
numbered-copies check "D.v1" --diff
```

Select one numbered folder by its exact name. Its plain sibling must already exist. The command combines matching subfolders recursively, preserves empty folders and leaves every existing destination file in place. Unique files keep their names. If both folders contain `notes.md`, the incoming file gets the first free copy number, even for identical bytes. If either tree already has `notes (1).md`, the new name starts at `notes (2).md`. **The number says nothing about which version to keep.** Review the files before running any cleanup.

Preview and apply check for duplicate copy numbers and nested groups in every new folder and every folder that gains a file or subfolder directly. A conflict anywhere in that folder's combined listing blocks the merge, even if the addition is unrelated.

Existing conflicts can remain where the immediate names stay the same. For example, a conflict in `D.v1/Archive` can remain if `D.v1 (1)/Archive` is missing, is empty or adds files only inside an existing child folder. Review those conflicts with `check` after merging.

Both trees must be fully readable. Links, junctions, special files, file/folder conflicts, ambiguous spellings and collisions between already numbered files block the merge. The backup folder must be empty or missing, outside both trees and on the same filesystem. Allow space for both trees. Applying asks for confirmation unless you pass `--yes`.

Before any move, the command writes `manifest.json`, saves verified snapshots under `files/D.v1/` and `files/D.v1 (1)/`, and checks the plan again. Each move is atomic and refuses to replace an occupied name. The whole merge can stop partway through. Only empty source folders are removed.

On NTFS, a numbered copy can get a short name such as `ABCDEF~2.MD`. To protect incoming names, the command creates folders first and, within each folder, moves files that keep their names before making numbered copies. Even a file that keeps its long name can get a new short name when moved. Preview cannot see that alias. If it takes a later destination, the merge stops with exit 3. Check the exact names in the folder listing before recovery. The planned path may now open a different file.

**If a merge stops**, keep sync paused. The manifest lists planned changes. Inspect both `path` and `to` for every file and compare their SHA-256 hashes with `sha256` and the snapshot at `backup`. Preserve late edits separately. To undo a move, recreate missing source folders from `remove` in reverse order and restore verified files only to vacant paths. Check the folders in `create` before removing any empty ones. There is no automatic rollback.

`merge-folders` exits 0 for preview or success, 1 for cancellation, 2 for refusal, 3 for a stopped merge and 130 for Ctrl+C.

## Comparing a vault with a mirror

**Compare before cleaning the mirror.** Cleanup removes the older versions that can identify a reverted note. Make both folders available locally, close editors and pause every sync client, including Remotely Save and the desktop client. Keep sync paused through review and recovery. The command cannot pause syncing or fix the underlying sync bug.

```sh
numbered-copies compare ~/Vault ~/Mirror
numbered-copies check ~/Mirror --diff

# After reviewing the notes, preview the selected restores
numbered-copies compare ~/Vault ~/Mirror --restore "Ideas/Travel.md" --restore Notes.md

# Apply those same selections with a fresh backup folder
numbered-copies compare ~/Vault ~/Mirror --restore "Ideas/Travel.md" --restore Notes.md \
    --apply --backup-dir ~/vault-recovery
```

`compare` pairs each Markdown note (`.md`, ignoring case) with the mirror **group** at the same relative path, ignoring case in folder and file names. A single mirror file supplies no group. The report names vault notes with no mirror group and mirror groups with no vault note. When a scan is incomplete, a missing match on that side is marked uncertain. The command skips `.trash` in both trees. Ambiguous paths, unreadable files, symlinks, junctions and special files cannot supply a match.

| Result | Evidence, in order |
|---|---|
| In sync | The vault SHA-256 matches the kept copy, even if an older copy is identical |
| Possible revert | It matches an older copy, including the plain file. The older version could be intentional |
| Newer in vault | It differs from every copy and its modification time is strictly later than all of theirs. Device clocks can disagree |
| Diverged | The bytes differ and at least one mirror copy is as recent or newer |

Only a possible revert in an unflagged group is eligible. Specify the **exact vault spelling** of each relative path, once per `--restore`. An invalid selection or incomplete scan blocks the whole request. Each invocation checks the current files afresh.

`compare` writes each finding and restore preview on one line. You can copy a printable vault path into `--restore` with its case and repeated spaces intact. Nonprinting characters appear as escapes.

Review the warnings for each selected note in the preview and before confirmation. If the mirror group is inside a numbered folder, rule 10 names the outermost such folder below the mirror root. The root itself does not count. Warnings leave the note eligible, so check the actual files before proceeding.

With `--apply`, the command asks for confirmation unless you pass `--yes`. The backup folder must be empty or missing, outside both trees and on the vault's filesystem. The mirror stays unchanged.

Before moving any note, the command writes `manifest.json` with the planned paths and SHA-256 hashes, saves vault snapshots under `files/` and stages the kept copies under `staged/`. Once all files are ready, it rechecks the whole selection and verifies every snapshot and staged file against the recorded hashes. It checks each pair again just before moving that vault original to `originals/` and installing the staged file. Neither move can replace an occupied name.

If the check finds another [hard link](#hard-links) to any selected vault note or staged replacement, the whole restore stops before the first move. The mirror is read-only. A kept copy with another hard link can still supply the bytes for an independent replacement.

**If a restore stops**, keep sync paused. Earlier notes may already be restored and a vault path may be empty. The manifest is a plan. Check which paths exist and compare their hashes with the record. Look for late edits in `originals/` and at the vault path. Preserve them separately before copying a verified snapshot from `files/` back to an empty vault path. A file left in `staged/` may still be awaiting installation. Verify the vault before cleanup or resuming sync.

`compare` exits 0 for a complete report, preview or successful restore, even when notes differ. It exits 1 for an incomplete report or cancellation, 2 for a refused request, 3 for a stopped restore and 130 for Ctrl+C.

## Reviewing missing and returning notes

When a deleted note seems to return, another same-name file may have survived on Drive. A failed remote listing can also make a sync client move a note into local trash and later plan to download it again. **Pause all sync clients, close editors and make both trees available locally.** Keep sync paused through recovery. Moving a local file can propagate a deletion when sync resumes.

```sh
numbered-copies review-trash ~/Vault ~/Mirror
numbered-copies review-trash ~/Vault ~/Mirror --sync-plans plans.md --drive-trash trash.json
```

Both exports are optional. The command checks Markdown notes in both trees, including plain files, lone numbered files and complete groups. It shows exact relative paths, available SHA-256 hashes and the reasons for each finding. It omits unchanged plain pairs without evidence. Only `Vault/.trash` supplies local trash. Other `.trash` folders, `.obsidian`, `_debug_remotely_save` and the supplied exports stay out of the live scan.

A number of 1000 or more may be a year. A plan for `Holiday.md` cannot authorize moving `Holiday (2001).md`. Quarantine requires a plan for that exact name.

| Finding | What to check |
|---|---|
| Possible return | A plan saw the local note missing and proposed removing the remote file. Inspect each live match in that same folder, including numbered survivors. |
| Possible loss | The finding lists the exact missing vault paths in sorted order. For each path, a plan proposed local removal or a reviewer mapped a Drive trash item there. Check for a later planned pull. |
| Uncertain | A matching name or a trash file alone cannot explain what happened. Check the actual contents. |
| Conflicting evidence | Resolve opposite deletion directions, ambiguous names, duplicate mappings or conflicting checksums before acting. |

### Optional exports

`review-trash` checks the structure of every sync plan. A key ending in `/` identifies a folder. The command ignores folder operations, but a recognized file deletion or pull on a folder key makes the whole export invalid, even in a dry run.

The command lists valid dry deletions and pulls separately as `(ignored)`, including attachments and paths in excluded folders. Their paths and times do not affect findings or which files you can quarantine or restore.

For non-dry deletions and pulls, an unsafe filename stops review even for an attachment. The command skips other non-Markdown files. Markdown paths must be relative to the vault and outside `.obsidian`, `.trash` and `_debug_remotely_save`, even if the notes no longer exist.

In Remotely Save 0.5.25 use **Export Sync Plans** for the latest 1, 5 or all plans. Pass the [exported Markdown](https://github.com/CamiloMartinezM/remotely-save/blob/34db181af002f8d71ea0a87e7965abc57b294914/src/debugMode.ts#L32-L69) from `_debug_remotely_save/sync_plans_hist_exported_on_<ts>.md` to `--sync-plans`. The plugin [saves plans before execution, including dry runs](https://github.com/CamiloMartinezM/remotely-save/blob/34db181af002f8d71ea0a87e7965abc57b294914/pro/src/sync.ts#L2033-L2050). They prove neither execution nor human intent. An export contains `No sync plans history found` or one or more fenced blocks like this one.

````markdown
Sync plans found:

```json
{
  "/$@meta": {"key":"/$@meta","sideNotes":{"version":"20240714 fs version","generateTime":1700000000000,"service":"googledrive","triggerSource":"manual"}},
  "Notes/a.md": {"key":"Notes/a.md","decision":"local_is_deleted_thus_also_delete_remote","change":true}
}
```
````

For `--drive-trash`, supply a complete local Drive v3 `files.list` JSON export of trashed files. An unannotated row is informational only. Neither its name nor a parent ID identifies a vault path. **Only the reviewer adds `path`**, after independently verifying the exact vault-relative path and matching basename. The first row below is unverified. The second shows a reviewer annotation and the checksum of a synthetic file containing `abc` without a newline.

```json
{"files":[
  {"id":"one","name":"a.md","trashed":true,"trashedTime":"2026-01-03T11:00:00Z"},
  {"id":"two","name":"a.md","trashed":true,"path":"Notes/a.md","sha256Checksum":"ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"}
]}
```

[Drive provides `trashedTime` only for shared-drive items](https://developers.google.com/workspace/drive/api/reference/rest/v3/files). Missing dates remain unknown. A next page token or incomplete search blocks review. Keep exports, output and backups private. They can expose note paths, hashes, identifiers, times and file contents. The command uses local files only. It never opens a plugin database, reads credentials, contacts Drive or inspects system trash.

### One reviewed decision

Use the exact displayed spelling with forward slashes and replace `HASH` with the full SHA-256 of the file you reviewed. Repeat the same evidence options when applying. These are separate examples.

```sh
# Preview moving just one survivor. A vault/ path is also valid.
numbered-copies review-trash ~/Vault ~/Mirror --sync-plans plans.md \
    --quarantine "mirror/Notes/a (1).md" --sha256 HASH

# After review, move that original into the external backup
numbered-copies review-trash ~/Vault ~/Mirror --sync-plans plans.md \
    --quarantine "mirror/Notes/a (1).md" --sha256 HASH --apply --backup-dir ~/quarantine-a

# Preview copying Vault/.trash/Notes/a.md to the vacant path Vault/Notes/a.md
numbered-copies review-trash ~/Vault ~/Mirror --restore Notes/a.md --sha256 HASH

# Or preview a separately downloaded file matched to one annotated Drive checksum
numbered-copies review-trash ~/Vault ~/Mirror --drive-trash trash.json \
    --restore Notes/a.md --download ~/Downloads/a.md --sha256 HASH
```

Quarantine requires a non-dry plan that saw the local note missing. A restore requires the actual bytes and preserves its source. A conflicting local-missing plan blocks restore. No operation replaces a file or selects siblings implicitly. Applying either decision requires `--apply`, an empty or missing `--backup-dir` outside both trees on the affected filesystem, and confirmation unless you pass `--yes`.

**If a change stops**, keep sync paused. Inspect `manifest.json` in the backup. It describes the intended move. Check `source`, `from` and `to` against `sha256` and the snapshot at `backup` under `files/`. A quarantined original may be in `originals/`. A restore may have created folders listed in `create` and left its copy in `staged/`. Preserve any late edits separately. Recover verified bytes only to a vacant path and check the result before resuming sync. There is no automatic rollback.

`review-trash` exits 0 for a complete report, preview or success, 1 for cancellation, 2 for incomplete input or refusal, 3 for a stopped change and 130 for Ctrl+C.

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
| 8 | No missing lines or differing binary or oversized content | yellow |
| 9 | Safe to act on: every copy readable and unchanged during the check, `(max)` not empty, no nested groups, no two files for one copy number (`a (1).md` and `A (1).md` on a case-sensitive file system) | red, never acceptable |
| 10 | Every folder was listed and none is named like a numbered copy | yellow (`clean` leaves numbered folders in place and each group inside one is warned) |

Rules 4 and 5 count Unicode code points in UTF-8 text up to 64 MiB. A NUL byte or invalid UTF-8 makes a file binary. A change between text and binary in either direction is red. Empty and oversized copies are left out of the character counts.

Rule 6 compares modification times in nanoseconds. If another copy is newer than the kept copy but both times look the same in the table, the explanation gives the exact difference, for example `plain is newer than (1) by 500,000,000 ns`.

Rule 8 compares nonblank lines exactly, including repeated lines. An edited line counts as missing, a moved line is preserved, and two occurrences reduced to one count as one loss. If either file in a comparison with `(max)` is binary or exceeds 64 MiB, rule 8 warns when their SHA-256 hashes differ, even at the same size. Identical bytes add no warning. Rule 8 skips empty files. An empty kept copy still fails rule 9.

`check --diff` shows up to 40 lines per comparison. When an added or removed line contains a tab, the preview puts `[escaped]` before the `+` or `-` sign. On those lines, `\t` means a tab and `\\` means one backslash. For example, `[escaped] -\tChecklist` shows a tab before `Checklist`, while `-\tChecklist` shows a literal backslash and the letter `t`.

A copy whose size or modification time differs from the scan's, or that changes while it is read (a sync client still downloading, an editor saving), *changed during the check*: rule 9 names it, rules 3 to 8 show n/a for that group, and the group cannot be accepted. Run `check` again once the files are stable.

In one folder, `a.md`, `a (1).md`, `a (2) (1).md` and `a (2) (2).md` form two groups. The last two files are copies 1 and 2 of `a (2).md`, so they form a group even though that plain file is missing. Rule 9 flags both groups as nested because `a (2).md` is also the name of copy 2 of `a.md`.

A folder counts as numbered if its whole name ends in ` (N)` for a positive number with no leading zeros, even after dots, as in `1. Projects (1)` or `D.v1 (1)`. It also counts if the file parser recognizes a numbered copy, as in `Report (1).pdf` or `archive (1).tar.gz`. Names like `v1.2` and `Report (final)` do not count.

Rule 10 also gives each group inside a numbered folder below the scanned folder, at any depth, a yellow result that names that folder, so `clean` leaves such a group alone unless you pass `--include-warned`, even when you accepted it: an acceptance covers a group's red results, not the folder it lies in. The scanned folder itself does not count, even if its name looks numbered. Rule 10's counts add the folder's own result to one result for each such group.

The verdict is red when any group is flagged, yellow when a group is warned or rule 1 or 10 fails, and green otherwise. An incomplete scan blocks cleanup regardless of the verdict. After a complete scan, a yellow verdict suggests `--include-warned` only when warned groups exist that cleanup would leave out. When only rule 1 or 10 is yellow, it names the folder rule.

## Using a trusted local copy

Use `--trust-from FOLDER` only if you have a separate local tree that you know contains the intended versions. **Pause sync and close editors first.** A hash proves that two files have the same bytes. Only you can establish that the source is independent and current. A copy made from the damaged tree can repeat the same mistake.

```sh
numbered-copies check ~/Sync --trust-from ~/KnownGood --json report.json
numbered-copies clean ~/Sync --trust-from ~/KnownGood
numbered-copies clean ~/Sync --trust-from ~/KnownGood --apply
```

For `notes/a.md`, `notes/a (1).md` and `notes/a (2).md`, the tool compares `~/KnownGood/notes/a.md` with copy 2. A match with an older copy alone proves nothing about copy 2. Repeat the option on each command. The tool reads the source locally and never writes to it.

- Use separate, non-overlapping roots and keep reports and backups outside the trusted tree. Linked roots and ancestors are refused. Each relative name must match exactly and unambiguously. Missing, unreadable, linked, multiply linked or differing files leave the ordinary verdict in place.
- The ladder must be complete and unambiguous. The kept copy must be strictly newer than every other copy. A match can accept differences under rules 3, 4, 5, 7 and 8. Rule 9 and the restriction on line separators in relative paths still apply.
- An accepted group stays yellow so you can see the differences. Both commands explain the SHA-256 match. Cleanup includes the group by default unless it lies inside a numbered folder, which still requires `--include-warned`. An incomplete scan always blocks `--apply`. A valid `--accept` review takes precedence.

## Reviewing flagged groups

A red result calls for review before cleanup. To clean a flagged group after you have checked it:

1. Run `check --write-flagged flagged.txt`. The file lists each flagged group and its red results. For groups you can accept, it includes a commented entry `# <fingerprint>  <relative path>`. The fingerprint identifies the exact copies you are reviewing.
2. Inspect the files. Use `check --diff` to compare text. Leave unreviewed entries commented out. For each reviewed group, choose one of the two edits below. Keep the fingerprint, two spaces and exact relative path, including any spaces in the name.
3. Preview with `clean --accept flagged.txt`. A review turns red results for rules 2 to 7 yellow. Groups inside numbered folders still require `--include-warned`. Check the proposed names before adding `--apply`.

| What to keep | Edit to the generated line | Example |
|---|---|---|
| Only the highest copy, under the plain name | Remove the leading `# ` | `c844c9858db1c51b  notes.md` |
| Every document in the group | Replace the leading `# ` with `keep-all ` | `keep-all c844c9858db1c51b  notes.md` |

**Use `/` as the directory separator.** Windows also accepts `\`. On Linux and macOS, the file named `sub\a.md` and the file `a.md` inside `sub` can be different files. Both `check` and `clean` refuse the entire review if an active ordinary or `keep-all` path contains a backslash on these systems. Generate a fresh file with `check --write-flagged new-review.txt` and review the `sub/a.md` entry again. Simply changing the slash in an old entry could approve the wrong group.

Some groups get an explanation with no entry to uncomment. This applies to rule 9 failures, line separators in relative paths and literal backslashes in file or folder names on Linux and macOS. A handwritten entry cannot authorize these groups either. Editors can split a path at a line separator, so the file shows it as an escape such as `\u2028`. The summary counts each omission once, in the order above.

Use your own generated fingerprint. An ordinary acceptance lapses if the copy numbers or contents change. **An invalid keep-all request blocks the whole cleanup.** This includes a missing group, changed fingerprint or a group ineligible for a review entry. Duplicate decisions are rejected. Neither `--skip-flagged`, `--include-warned` nor `--trust-from` can turn an invalid keep-all request into an ordinary cleanup. Generate a fresh review after a change or after applying the renames.

### Keeping distinct documents

Two numbered notes without a plain file may be unrelated. With `keep-all`, `notes (1).md` and `notes (2).md` become `notes - 1.md` and `notes - 2.md` in the same folder. An existing `notes.md` stays in place. If there was no plain file, none is created. The tool preserves each copy's spelling and extension, including `.env (1)` → `.env - 1` and `data.tar (2).gz` → `data - 2.tar.gz`.

The names are fixed. A file, folder, link, alias or conflicting spelling at a destination blocks cleanup. So does another planned name or a numbered file such as `notes - 2 (1).md` that would form a new group. Resolve the conflict and review again. The tool does not guess whether documents are related, choose alternate names or update links inside notes.

Pause sync and close editors before review and cleanup. These are local renames. Check the results before resuming sync. The tool cannot predict what a sync client will do.

## Cleanup

On Windows, `clean --apply` exits 2 before confirmation or backup if the scanned folder's volume matches the [streamed Google Drive test](docs/design.md#google-drive-for-desktop-experiment) or Windows cannot check the volume. This also applies to reviewed `keep-all` groups, which stopped between renames in the test even with sync paused. There is no override. A successful volume check cannot establish how a sync client will handle local changes.

**If you already cleaned a streamed Drive folder**, pause sync and keep the backup. Compare the live note and the kept copy's snapshot under `files/` with the SHA-256 recorded in `manifest.json`. Check the original Drive links and revision histories before deciding which files to keep. A file under `originals/` may now carry the kept note's cloud ID. Copy any versions you need outside Drive before further changes.

If even one folder could not be listed, `clean` shows a partial plan and exits 1 unless a flagged group blocks the plan (exit 2). **`clean --apply` refuses an incomplete scan with exit 2** before confirmation, backup or file changes, even with no groups to clean. The options `--yes`, `--skip-flagged` and `--include-warned` cannot override this check. Check access to the named folders and run the command again. Folders deliberately skipped with `--exclude-dir` are outside the scan.

`clean --apply` also exits 2 before backup if the scanned folder was replaced at the same path or its filesystem identity cannot be verified, even with nothing selected. Check the folder and scan again. If the filesystem cannot supply stable identifiers, use `scan`, `check` or a dry run. Keep sync and other writers paused. The [identity checks](docs/design.md#cleanup) cannot detect reused identifiers or lock the folder against later changes.

`clean` changes nothing without `--apply`. Accept reviewed groups or use `--skip-flagged` to leave flagged groups alone. Cleanup includes clear and accepted groups by default. Warned groups and accepted groups inside numbered folders require `--include-warned`. The command asks for confirmation unless you pass `--yes`. If input ends at the prompt, cleanup cancels and exits 1.

**Choose a backup folder on the same filesystem as the scanned folder.** It must be outside the scanned folder and either empty or missing. The default is `~/numbered-copies-backups/<folder name>-<YYYYmmdd-HHMMSS>`, with `-2`, `-3`, ... added if that name is taken. If your home folder is on another drive, use `--backup-dir` to choose a suitable location.

Allow space for a snapshot of every copy. The older originals also stay on disk, so cleanup does not free their space. Both trees preserve paths relative to the scanned folder. For example, after cleaning `notes/a.md`, `notes/a (1).md` and `notes/a (2).md`, the backup folder looks like this.

```text
files/notes/a.md            verified snapshots of all three files
files/notes/a (1).md
files/notes/a (2).md
originals/notes/a.md        the two older files, including any late writes
originals/notes/a (1).md
manifest.json
journal.jsonl
```

The scanned folder now has copy 2 under `notes/a.md`. A program with an older file still open can keep writing to it under `originals/`. Those writes leave the snapshot in `files/` intact.

### Hard links

Two hard links are names for one file. Moving one name preserves the link, so editing a retained original could also change a live file. `scan` and `check` count each path separately. Dry runs and read-only comparisons remain available.

After saving snapshots, `clean --apply` skips the whole group if an older original or the kept copy has another hard link, even outside the scanned folder. Other groups can still be cleaned. For `keep-all`, this check covers only the numbered files being renamed. An existing plain file stays in place.

Both cleanup and restore require the filesystem to report exactly one link for each file they move. Some filesystems cannot report link counts reliably. These checks cannot prevent another program from creating a link later. A problem detected after a move stops the run.

**Inspect a retained original without editing it.** Pause sync and close editors. From the backup folder, list other names with `fsutil hardlink list "originals\notes\a.md"` on NTFS or read the link count in the second column of `ls -l originals/notes/a.md` on Linux or macOS. Compare the original's hash with the verified snapshot under `files/` and the manifest. Equal hashes alone cannot tell you whether files share edits. To review or edit the contents, copy the bytes to a fresh file outside the synced trees and backup folder.

### How cleanup works

Before asking for confirmation, `clean --apply` checks the backup folder. It reserves the folder for this run by creating it or claiming an empty one with an exclusive `manifest.json`. An unusable folder, a competing run or a failed initial manifest write ends the command with exit 2 before any copies change. A failed initial write can leave an empty manifest there.

Every group goes through steps 1 to 3. Ordinary cleanup then follows steps 4 and 5.

1. Check size, modification time and SHA-256 for each copy. Check for obstacles such as locks or an occupied plain name. Windows checks for read-only files and for programs that deny delete access. Linux and macOS require write and search permission on the group's folder.
2. Save every copy, including the kept copy, under `files/`. Create each snapshot exclusively, flush it, verify its hash and record the verified backups in the journal.
3. After the journal flush, recheck the size and SHA-256 of every snapshot. A missing, unreadable or changed snapshot skips the group before any move or rename. Then check all live copies again and list the folder. For an automatic acceptance, recheck the trusted file and rebuild the ladder before the first move. A change, lost match or extra file skips the group. A link at the plain name or a copy number counts as occupied even if its target is missing. A numbered folder alone does not count.
4. Move the other files into `originals/` from the highest number down to the plain file. Check each file immediately before the move, record the move, then verify the moved file. A mismatch stops the run before the next change. Keep both versions for comparison.
5. Find the kept copy by hash, even if a sync client has renumbered it, and give it the plain name. Record the rename and verify that the plain file holds the kept copy's contents and no other file in the group remains.

On Windows, a junction named `x (1) (1).md` beside `x.md` and `x (1).md` stays outside the scan and the rule 9 nesting checks. Cleanup leaves the junction and its contents alone. A junction at a move or rename destination still blocks that operation.

For `keep-all`, cleanup rechecks the group and destinations after verifying the snapshots. It renames each numbered file in place, records each rename and verifies all final names and contents, including the unchanged plain file. No original from this group moves to `originals/`.

Each move and rename requires an atomic operation that refuses an occupied destination. If the operation is unavailable or the move would cross filesystems, the source stays in place. A problem before the group's first move skips the group and the run continues. A problem after a move stops the run, leaving later groups untouched. A record failure always ends the run.

| `clean` exit code | Meaning |
|---|---|
| 0 | Cleanup finished or a dry run completed with a full scan |
| 1 | Partial dry run, cancellation or a skipped group |
| 2 | Refused because of a failed Windows volume check, an unverifiable or changed folder identity, an incomplete scan with `--apply`, a flagged group, an unusable accept file, an invalid trusted tree or an unusable backup folder |
| 3 | Stopped part-way, including a changed backup folder, manifest or journal after a group started |
| 130 | Interrupted with Ctrl+C |

### What is recorded when

Each group in `check --json` and each `plan` entry in `manifest.json` has an `acceptance` field. An automatic acceptance records `"method": "trust-from"`, the absolute evidence `path` and the full `sha256`. Manual decisions record `"method": "accept"` or `"method": "keep-all"`. Other groups have `null`. For `keep-all`, the JSON report sets `kept` to `null` and shows each file's proposed name in `copies[].target`. Check the outcomes and journal to see what actually moved.

- `manifest.json` starts with the entire `plan` before cleanup touches any group. Each copy has a source `path`, a snapshot `backup`, size, modification time (`mtime_ns`) and SHA-256. The ordered `move` list pairs each older file's `from` path with its `to` path under `originals/`. Ordinary groups list the kept copy and its new plain name (`target`). For `keep-all`, `move` is empty and `rename` lists the `from` and `to` paths of every numbered file. Cleanup saves the first outcome immediately and all outcomes in `groups` when the run finishes or stops.
- `journal.jsonl` records one group action per line. The `backup` lines give the paths, sizes, times and hashes of snapshots as first verified. Cleanup flushes them together before rechecking the snapshots. Each successful `move` gets its own `from` and `to` record immediately, even if verification then fails. Each `rename` or `renamed by sync client` line gives the old and new names and expected hash.

Cleanup checks that the backup folder and `manifest.json` still belong to this run before writing more backups or moving files. It leaves an occupied `manifest.json.tmp` alone. Cleanup replaces the empty claim or last saved manifest only after reading back the flushed temporary file and checking that every byte matches. A failed initial save leaves all copies untouched. These checks do not lock the folder. Another program can still change a file after a check.

Cleanup creates `journal.jsonl` exclusively when it first records backups. If the name is taken or the journal later disappears, changes identity or gains another hard link, cleanup stops with exit 3. If this happens, use the manifest and the files themselves to check what changed. The file now named `journal.jsonl` may belong to another program.

Cleanup also flushes the affected directories where supported. Windows and some network volumes cannot flush directories. No flush guarantees recovery after power loss.

### Recovering after an interruption

**If cleanup reports an unverified backup path**, keep sync paused. The folder or records there may belong to someone else. Locate the original backup folder and verify that the plan, journal and snapshots match this run before using them. Preserve any displaced records.

1. Pause syncing and close editors. Read the plan and the last saved outcomes in `manifest.json`. Check `journal.jsonl` for later actions, even for groups missing from `groups`. Ignore an incomplete final line. A skipped group can have backup records even if a snapshot disappeared or changed. A hard exit can occur between a move and its journal entry.
2. For each planned move or rename, inspect both `from` and `to`, even if the journal has no corresponding entry. A `keep-all` group may have some files under their old names and others under their new names, all in the source folder. A sync client can reuse a name or rename identical files. Avoid following links or opening special files.
3. Match `from` to the copy's `path`. Verify its `backup` under `files/` against the plan's SHA-256 with `Get-FileHash` in PowerShell, `sha256sum` on Linux or `shasum -a 256` on macOS. Compare it with the original under `originals/` and any current file. A different original may contain your newest work, even after a successful cleanup.
4. Preserve differing versions under fresh names for review. Restore the version you want without overwriting an existing entry. Keep the backup folder until you have checked the result.

If the backup folder and manifest still check out, a failed journal write can leave the last move only in the manifest. A failed manifest update can leave several groups only in the journal. Ctrl+C attempts to save completed and partial outcomes and reports any failure to save them.

### Synced folders

Pause the sync client and close editors before cleanup. Moving a file out of a synced folder can delete the cloud copy. A provider may expose a separate filesystem that cannot move files to your home folder. Choose a backup location on the same filesystem, preferably outside the synced area. If the provider cannot perform atomic moves without replacing files, cleanup cannot proceed there.

## Development

```sh
uv run pytest
uv run ruff check src tests scripts
uv run ruff format --check src tests scripts
uv run mypy src tests scripts
uv run coverage run -m pytest && uv run coverage report   # coverage, with the lines not run
git config core.hooksPath .githooks   # once per clone: lint and type gate on commit
```

GitHub Actions runs the same checks on every pull request and every push to `main`, with the tests on Linux, macOS and Windows under Python 3.12, 3.13 and 3.14, and keeps the test and coverage badges above up to date. The test badge counts successful test runs across the matrix, excluding skips. A failure in any job turns it red.

After changing what `check` or `clean` prints, run `uv run python scripts/make_demo.py` and inspect [the animated AVIF](docs/demo.avif) in a browser. Check the zooms in both directions and the return to the opening scene. The generator resolves its own temporary folder and runs a check, a dry run and a confirmed cleanup there. It shows excerpts of the output with `~/Notes` and a sample backup path in place of the temporary paths, even when they wrap across lines. The CLI still refuses paths through symlinks or Windows junctions.

`docs/design.md` explains why the tool works the way it does; `AGENTS.md` and `CODING_STANDARDS.md` hold the working rules for contributors and coding agents.
