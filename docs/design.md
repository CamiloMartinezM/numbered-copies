# Design

This document explains why `numbered-copies` works the way it does. `README.md` describes how to use it.

## Problem

Sync clients sometimes leave several versions of one file side by side as `name.ext`, `name (1).ext`, `name (2).ext`. A common source is a client that uploads a new same-name file to cloud storage instead of updating the existing one: some services, Google Drive among them, allow several files with the same name in one folder, and their desktop clients show them locally with numbers. The highest number is usually the latest version, but not always. A later version can be smaller because text was deleted, and numbered names can belong to unrelated documents. Deleting the wrong copy loses work, so the tool checks before it changes anything.

## Goals

- Find every group of numbered copies in a folder tree, deterministically: the same folder state always gives the same groups, results, and report.
- Check a fixed set of rules and show each as green (fine), yellow (a warning), or red (do not proceed), with counts and the groups that fail.
- Identify vault notes matching older mirror copies and restore individually reviewed possible reverts from a local mirror before cleanup.
- Review local evidence for returning or missing notes and quarantine or restore one exact file after an explicit decision.
- Bring a selected numbered folder into its plain sibling while preserving every file for separate review.
- By default, keep the highest-numbered copy under the plain name. Include clear groups, groups the user approves and content differences backed by a trusted local copy the user explicitly selects. Keep every document separately when a review requests it.
- Preserve every verified snapshot and every moved original. Record enough information to recover both after an interruption, and stop if a moved file differs or a record cannot be written.

## Non-goals

- Synchronizing folders, merging edits, inferring deletion intent or the user's intended version, or recovering files from system trash or remote services.
- Automatically merging folders during scanning, checking or cleanup.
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

Browsers write the number before a compound extension (`archive (1).tar.gz`) and some sync clients before the last one (`archive.tar (1).gz`). Both are copy 1 of `archive.tar.gz`, and one folder can hold both, so they join one group under that plain name and the kept copy is renamed to it. If both spellings carry the same number, two files share a slot and rule 9 is red. `Group.all_copies` includes metadata for every name in number and name order. `Group.copies` selects the first name for each number for content checks. Additional names contribute to displayed counts and sizes but have no content results. Only the four extensions above count, so `v1.2 (1).txt` and `report (1).final.pdf` are read as they always were.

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
| 8 | No missing lines or differing binary or oversized content | yellow | A missing occurrence of a repeated line can be a loss. With no text comparison, two unrelated files can still have the same size and plausible times. |
| 9 | Every copy is readable and unchanged during the check, `(max)` is not empty, no group is nested in another, and no two files share a copy number | red, never acceptable | Without these, no decision is safe |
| 10 | Every folder was listed and none is named like a copy | yellow, for the folder and for each group inside a numbered folder | An unlistable folder makes the report incomplete. A numbered folder may duplicate its plain sibling. Cleanup leaves the folder in place and cleans the warned groups inside only when asked |

Rules 4 and 5 count characters in UTF-8 text up to 64 MiB. A NUL byte or invalid UTF-8 makes a file binary. Both directions of a change between text and binary are red. A text error page saved under the name of a binary document is as suspect as a note replaced with unreadable bytes. Empty and oversized copies have no character comparison. An empty kept copy still fails rule 9.

Rule 8 compares nonblank text lines as multisets. It reports each older copy's shortfall and sums the largest shortfall for each distinct line. Moving a line preserves it, editing it loses the original, and repeated lines such as code fences count separately. For nonempty pairs involving a binary or oversized copy, the same rule compares the SHA-256 hashes already computed for every copy. A difference adds a warning alongside any line loss details. Equal hashes add nothing. If no text comparison or differing hashes remain, rule 8 is n/a.

The scan records each group entry's size and modification time without following file symlinks or reading content. `check` and `clean` use the same regular-file reader as `compare`. It checks that the open descriptor identifies the entry inspected before opening. The group check also verifies that the name still identifies that file after reading. It reads at most one byte beyond the initial size so a growing file cannot prolong the read indefinitely.

An unreadable copy, a replacement during opening or reading, or a size or modification time that differs from the scan or changes during the read makes rule 9 red. The check discards that copy's hash and text and leaves rules 3 to 8 n/a for the group. A fresh `check` judges the new state.

For Python callers, use `GroupReport.results` and `GroupReport.verdict` for the decision made by `check_folder`. It keeps hashes, kinds and character counts but releases decoded text after each group. With `diff=True` it retains text only for warned and flagged groups whose kept copy was decoded.

`evaluate_group` judges rules 2 to 9 from the supplied `read_content` results. It never rereads files. When rules 3 to 8 run, every copy of kind `"text"` must still have its decoded string, even if that string is empty. A missing string raises `ValueError` because skipping that copy could turn a flagged group clear. Empty files, binary files and oversized files need no decoded string.

With `root` supplied, `evaluate_group` also applies rule 10 to the group. It warns once for the outermost numbered folder below that root. `check_folder` passes the scanned folder and `compare` passes the mirror root.

`is_numbered_folder_name` supplies both the folder list and rule 10. The whole-name check accepts a positive copy number without leading zeros at the very end, even after dots or an embedded line feed. A trailing line feed after the number disqualifies that suffix. The file parser also recognizes older forms such as `Report (1).pdf` and `archive (1).tar.gz`.

Rule 10 judges the folder as a whole and also gives each group whose folder is a numbered folder below the scanned folder, or lies inside one, a yellow result naming the outermost such folder. The scanned folder itself never counts, even if its own name looks numbered. Those groups are warned, so `clean` leaves them out without `--include-warned`, accepted or not: a review of a group's files does not cover the folder it lies in. The rule's counts, in the rules table and in the `--json` report, add the folder's own result to one result for each such group.

The folder verdict is the worst result. `check` exits with 0, 1, or 2 for green, yellow, or red, so scripts can stop on red. Rule 10 only counts numbered and unlistable folders in the rules table, so `scan` and `check` also name them, under the summary. `scan` has no rules, and a folder it cannot list leaves groups out of its list without a sign in the table, so it exits 1 then; numbered folders alone do not change its exit code.

Checking a streaming drive can take minutes, so `check` validates every report path before the scan. It compares resolved paths and file identities to keep the reports separate from each other and from `--accept`. Existing nonempty reports must match the requested format. A reusable flagged file begins with the generated header and has only comments and blank lines.

A reusable JSON report needs a `tool` value of the form `numbered-copies X.Y.Z`. The cleanup manifest shares this marker, so its `backup_dir` field excludes it. The check also verifies field types in the scan metadata, rule summaries and counts, folder and group results, path lists, groups and copies. Rule titles and explanations can change wording. Early reports can omit `lone_files`, group `acceptance` and the copy fields `kind` and `changed_during_check`. Matching the format cannot establish the file's origin or protect extra fields from replacement.

New reports use exclusive creation. Before updating an existing report the command checks the open file's identity, size and modification time against the pre-scan values. This catches many concurrent changes. It does not lock the file against other writers. When both reports are requested, JSON is written first. A failed write exits 2 immediately and leaves any completed report in place.

## Independent evidence

A shorter revision may be intentional. A local note matching an older version could itself be an intentional edit, so the possible revert reported by `compare` never authorizes cleanup. With `--trust-from`, the user chooses an independent local tree of intended versions. Only the exact relative plain path can supply evidence for a group. The user must verify the source and pause sync. The tool cannot establish provenance or lock either tree.

The scan and trust roots must be disjoint. The same ancestor and identity checks used for vault recovery reject links, junctions and overlapping roots. The CLI checks the roots before scanning. For Python callers, `check_folder(scan, trust_from=trusted)` makes the trusted path absolute and checks both roots before reading any group, even for an empty scan. It raises `fileops.TrustFromError` (a `ValueError`) if it cannot verify separation. Cleanup repeats the checks with the backup path before reserving it.

Reports and backup folders must stay outside the trusted tree even when no group matches. Existing report files with multiple links are unsafe to overwrite. For each candidate, every relative component must have exactly one matching spelling under case folding and that spelling must be exact. The evidence must be a regular file with one link, independent of the group. The check hashes the open file and verifies that the name still identifies it and that its size and time stayed stable. An uncertain read gives no approval.

Manual review takes precedence. Automatic acceptance requires green rules 2, 6 and 9, a relative path free of line separators and a strictly newer kept copy. The exact path lookup preserves literal backslashes on Linux and macOS. Rule 6 alone allows a time tie with identical bytes. A trusted match can settle only results from rules 3, 4, 5, 7 and 8. Red content results become yellow and the original details stay visible. Rule 10 still applies. The JSON report and initial manifest plan carry the same `acceptance` record with the method and, for `trust-from`, the path and SHA-256. After the backups and journal are flushed, cleanup verifies the trusted bytes again and reconstructs the group to catch changes in membership, nesting or metadata. A failed recheck skips the group before any move.

## Review and acceptance

A group that remains red needs a person to look at it. `check --write-flagged FILE` lists the red results for every flagged group. An eligible group gets a commented entry `# <fingerprint>  <relative path>`. After the user removes the leading `# `, `--accept FILE` treats that group's red results for rules 2 to 7 as yellow. Other groups get only an explanation. The summary counts each omission once, giving priority to rule 9 failures, then line separators, then literal backslashes in relative paths.

- Entries start commented out, so an unedited file accepts nothing.
- The fingerprint is a hash over every copy number and its content hash. If the group changes after the review, for example when a new copy appears, the acceptance lapses and the tool reports it.
- An entry is the fingerprint, exactly two spaces (as the tool writes it), and the path to the end of the line, kept exactly as written, so a path that starts or ends with a space still matches its group. Whitespace before the fingerprint is ignored, so removing only the `#` works.
- Generated paths use `/`. Windows also accepts `\` as a separator. Linux and macOS allow a literal file named `sub\a.md` alongside `sub/a.md`. Both groups can have the same fingerprint, and either may disappear before cleanup. The reader therefore rejects a backslash in any active ordinary or `keep-all` path before scanning, even with `--skip-flagged`. Generate a fresh review with `check --write-flagged`. The `sub/a.md` entry can only approve the nested group.
- A line ends only at a line feed; a carriage return right before it is dropped, so a file saved with Windows line ends reads the same. Other characters that `str.splitlines()` would end a line at (U+2028, U+2029, U+0085, a form feed and a few control characters) belong to their line. A file name can hold such a character, and a reader that split there could read an uncommented entry out of a name, so `--write-flagged` never writes one: in the comments it shows an escape such as `\u2028`, and a group whose path holds one is written as comments only, with a note, and has no entry, because an editor could reflow it into separate entries. The reader preserves exact paths, including a terminal carriage return without a line feed. `check_folder` never applies an acceptance to a relative path containing a line separator, even when the fingerprint matches. A freshly written file reads back with no entries.
- A review can prefix the fingerprint with `keep-all `. Duplicate decisions for the same path and malformed entries are errors.
- An entry written by hand for a group that fails rule 9 does not accept it: the group stays flagged and unaccepted, and `check` names its path as not acceptable, as it names stale entries. `clean` refuses while a group is flagged, and its refusal suggests `--accept` only when some flagged group can be accepted; it also counts the flagged groups that fail rule 9.

### Keeping separate documents

The line `keep-all <fingerprint>  <relative path>` binds the same copy numbers and content hashes as an ordinary review. The group may have a plain file or only numbered files. The tool leaves an existing plain file in place. It never infers this decision from content or asks for destination paths.

Ignoring an expired keep-all decision could let a clear group or trusted match lose a document from the source folder. The check therefore accounts for every requested path before considering independent evidence. A missing group, mismatched fingerprint, rule 9 failure or ineligible path invalidates the request. A valid decision still applies if only timestamps changed. The rule 10 restriction on numbered folders and the incomplete-scan block still apply.

The copy parser supplies the spelling for each new name. Put ` - N` before the extension, retaining dotfiles and recognized compound archive extensions. Both `a (2).tar.gz` and `a.tar (2).gz` yield `a - 2.tar.gz`. The destination must be unnumbered. Compare all proposed names with each other and with other groups' plain names. A future plain name can itself be a numbered file, so reserve the plain name it would join as well.

Check the folder listing for casefolded and canonically equivalent names and for numbered siblings, including numbers too large for the lone-file list. A free name could otherwise become the plain file of a new group. A separate lookup without following links catches occupied aliases missing from the listing. An unsafe name refuses the entire plan before cleanup. These checks cover local names only. Pause sync and other writers throughout review and cleanup.

## Merging one numbered folder

`merge-folders` uses the same `plain_folder_name` parser as rule 10. Only an explicit numbered source and its exact, unambiguous plain sibling qualify. The command rejects derived `.` and `..` names and a sibling that is itself numbered. It checks ancestors before resolving paths and reads every ordinary file, including destination-only files. Links, junctions, hard links, special files, device changes and incomplete observations block planning.

Preview and apply reject duplicate copy slots and nested groups in the combined immediate listing of every new folder and every destination folder that gains a file or subfolder directly. Even an unrelated file or an empty new subfolder triggers both checks. Evaluate each child independently. A missing or empty source counterpart and changes confined to existing children leave the parent's listing unchanged. Pre-existing conflicts there can remain for review with `check`. Both trees still participate in full inspection, hashing, backup and revalidation.

For each pair of corresponding folders, reserve both listings before assigning new names. Compare spellings with case folding and canonical Unicode normalization. Also look up proposed paths directly to catch aliases absent from the listing. Matching subfolders combine, including empty ones. A file and folder cannot share a name. For an exact plain file collision, try positive numbers in order, preserving the extension used by the copy parser. Reserve copy slots under either archive spelling and check that each generated name parses back to the intended plain name and number. A collision between already numbered files requires manual review. Neither timestamps nor identical bytes decide a winner. A separate `check` judges the resulting groups.

Preview and apply use the same order. Create folders first. Within each folder, move files that keep their names before moving files to generated copy names. NTFS cannot assign an occupied name as a short name for a generated copy. Preview makes no probe files and does not predict aliases from spelling. A new folder or a file moved under its original name can still acquire an alias that takes a later target. Exclusive folder creation, a fresh lookup before each move and an atomic no-replace rename prevent reuse. A late conflict stops the merge for manual recovery.

Applying requires confirmation and an external backup folder on the same filesystem. An exclusive, flushed `manifest.json` records both roots, folders to `create` and `remove`, and every file's original `path`, planned `to`, `backup` and `sha256`. Unchanged files have the same original and final path. Snapshots under `files/` retain both root names. Verify the snapshots and manifest and repeat the plan before the first folder change. Recheck names, identities and contents around the same no-replace moves used for cleanup. Remove empty source folders child first with `rmdir`, verify the completed destination and check that the numbered folder has not reappeared.

The manifest describes intent throughout. An interrupted merge may have moved only some files. Inspect both paths, preserve late edits and compare hashes before manual recovery. Each move is atomic and the batch has no rollback. No locks protect the trees. Editors and sync clients must stay paused, and the local result gives no guarantee about later cloud or vault synchronization.

## Vault comparison and recovery

Run `compare VAULT MIRROR` while the mirror still has the numbered copies. The vault side supplies individual Markdown notes, including notes that form no group there. The mirror side uses the same group builder as `scan`. Each side is indexed by the casefolded relative path of the note or plain file. Keeping all entries for each key exposes collisions across folders. An exact vault spelling is required for `--restore` so matching cannot silently redirect a selection. Neither tree includes `.trash`. The walk inspects directory entries without following links and the reader opens only regular files.

SHA-256 equality to the kept copy takes priority over an identical older copy. An older match alone cannot distinguish a sync revert from a deliberate edit. A differing note counts as newer only when its modification time exceeds every mirror time. Clock skew and coarse timestamps make this a hint. Every other difference is divergent. Neither kind of difference authorizes a restore.

The command refuses an incomplete scan or a selection outside the eligible possible reverts. Nested groups and shared copy numbers are ambiguous. A red result on any group rule blocks restore, including an empty kept copy or a newer sibling. Explicit selection acknowledges warnings. Each run compares the files again and binds its plan to the observed metadata and hashes.

Recovery uses the same exclusive snapshot and no-replace operations as cleanup. The mirror can be on another filesystem because the kept bytes are staged in the backup folder on the vault's filesystem. A flushed manifest describes all planned paths and both hashes before any note moves. After preparing every snapshot and staged file, the command repeats the comparison and checks the requested paths against the reviewed plan. It rechecks each mirror group on both sides of moving the vault original, verifies the moved original and staged file, then installs and verifies the staged bytes. Preserving the original separately from the snapshot protects late writes through open handles.

The link count check covers every selected vault note and staged file before the first move. A vault note can already be a hard link to an older mirror file. Retaining that note would leave the mirror and original sharing edits. The read-only mirror files need no such check because staging writes the kept bytes to a new file.

Each snapshot is checked against the reviewed vault note's size and each staged replacement against the kept copy's size. The verifier hashes that many bytes in chunks and probes for one extra byte. Early EOF, an extra byte or a different SHA-256 stops the restore. This limit applies to each check after copying, before the first move and before moving each note. The staged file gets one final check before installation. Copying from the source still runs to EOF. The manifest check reads at most the serialized plan's length plus one byte.

Each rename is atomic. The pair leaves a gap in which another program can take the vault name. Failures stop the batch and leave the recovery files for inspection. Automatic rollback could overwrite a concurrent edit. The command assumes stable folder trees and paused writers, with no locks or control over sync clients.

## Local trash review

`compare` needs a mirror group to identify an older version. A deletion can leave just a plain file, a lone numbered survivor or no live file at all. `review-trash` therefore inventories individual Markdown notes on both sides. It reads `VAULT/.trash` separately. It excludes other trash folders and the Obsidian configuration and Remotely Save debug folders from live notes. Any unsafe entry or incomplete observation in the scan stops review before a missing note can be inferred.

Collect evidence by relative plain path, including the folder. Preserve every exact spelling and digest. Case folding and canonical Unicode normalization expose ambiguous spellings. A numbered name below 1000 can be a survivor of the plain name. Larger numbers may be years and require evidence at the literal name. Even identical bytes never justify acting on another file.

Remotely Save 0.5.25 [exports proposed changes](https://github.com/CamiloMartinezM/remotely-save/blob/34db181af002f8d71ea0a87e7965abc57b294914/src/debugMode.ts#L32-L69) and [records them before execution](https://github.com/CamiloMartinezM/remotely-save/blob/34db181af002f8d71ea0a87e7965abc57b294914/pro/src/sync.ts#L2033-L2050). Read the entire Google Drive plan export. Sort plans by integer `generateTime` in milliseconds.

Check the export structure even for dry runs. Read `/$@meta` separately. Every other entry must be an object with an exact key match and a nonempty string decision. A key ending in `/` identifies a folder. If it carries one of the two file deletions or four pulls below, refuse the entire export regardless of `change`. Dropping the entry could hide a conflict, and stripping the slash would guess which file was meant. Ignore folder operations and other unrecognized decisions without requiring `change`.

A dry file deletion or pull needs `change: true`, but its path is only a display label. Escape nonprintable characters and list the proposal as ignored before grouping the evidence. A dry plan for `a (1) (2).md` would otherwise create a group named `a (1).md` and make a real copy of that name appear nested.

Only non-dry plans contribute spellings, deletion directions and pull times to a finding. For these deletions and pulls, reject unsafe basenames before skipping non-Markdown files. Require literal, relative Markdown paths outside the protected folders. Silently dropping an invalid note path could hide conflicting evidence and allow an action.

| Decision | Interpretation |
|---|---|
| `local_is_deleted_thus_also_delete_remote` | Local missing, planned remote removal. A same-folder survivor or return is eligible for individual quarantine review. |
| `remote_is_deleted_thus_also_delete_local` | Remote missing, planned local removal. A missing vault path may be a loss. |
| `remote_is_created_then_pull`, `remote_is_modified_then_pull`, `conflict_created_then_keep_remote`, `conflict_modified_then_keep_remote` | [Planned file download](https://github.com/CamiloMartinezM/remotely-save/blob/34db181af002f8d71ea0a87e7965abc57b294914/pro/src/sync.ts#L1537-L1549). A later planned pull requires a strictly greater `generateTime` than the removal plan for the exact same path. |

These observations cannot prove an operation, a particular plugin failure or the user's intent. A local trash file may reflect an intentional deletion. An explicit restore can use that exact file even without a history export. A plan that saw the local note missing blocks restore. Opposite directions, simultaneous conflicting decisions, ambiguous names, multiple Drive IDs mapped to one path or a checksum contradicting the corresponding trash file block both actions for that finding.

Drive names and parent IDs give no reliable vault path. Keep unmapped rows separate. Only a reviewer-supplied path with an exact basename connects a row to a note. The [Drive file fields](https://developers.google.com/workspace/drive/api/reference/rest/v3/files) may omit the trash time. Neither time nor metadata supplies recoverable bytes. A download must be an independent local file matching the unique annotated row's SHA-256 and the explicit digest.

The selection must exactly match a displayed path and full digest. Applying saves and flushes an exclusive manifest and a verified snapshot of that source. Restoration stages a second copy, preserving the original. Repeat the inventory and export checks and verify recovery files before changing the live tree. Create any planned missing vault parents exclusively, then make one no-replace move, flush the affected directories and check the moved identity and bytes. Quarantine retains the actual original separately so late writes can survive. The manifest describes intent even after interruption. Inspect both paths, snapshots and hashes before manual recovery. No lock prevents a concurrent change or controls what happens when sync resumes.

## Google Drive for desktop experiment

On 18 December 2026 we tested [87b141c](https://github.com/CamiloMartinezM/numbered-copies/commit/87b141cd2983d6d530dfeec2e57ab944ecc3aea6) on Windows 11 with Google Drive for desktop 134.0.1.0, using streamed My Drive ([#56](https://github.com/CamiloMartinezM/numbered-copies/issues/56)). **One live note reverted after cleanup exited 0.** Local file identity and SHA-256 checks cannot tell which cloud file will hold those bytes after sync.

We matched the desktop and API accounts and created a private test folder. Each of seven groups started with three synthetic Markdown files uploaded in order A, B and C under the same name. Each had two revisions. We recorded the IDs, parents, names, times, checksums and revision IDs. For distinct contents the plain file, copy 1 and copy 2 matched A, B and C respectively. With identical bytes only the timestamps distinguished the uploads. A hash alone could not establish identity.

We kept independent local copies. The streamed volume and the local NTFS disk were different filesystems. Cleanup refused the off-volume backup with exit 2 before creating it. For the remaining tests we used a separate sibling backup inside the disposable Drive folder. We previewed each decision, paused sync for cleanup, checked the local result and resumed sync. We compared the original IDs through the API at the first observed “Up to date” status and again later.

| Trial | While sync was paused | After sync resumed |
|---|---|---|
| Three distinct versions, twice | Both runs exited 0. The plain file held copy 2's bytes and local file ID. | A held the newest bytes in the source. B and C moved to the backup. C held the oldest bytes. |
| Three identical files | Exit 0. The plain file retained copy 2's local ID. | A remained in the source. B and C moved to the backup. The contents were indistinguishable. |
| Middle file trashed through the API, twice | Copy 2 kept its number. Rule 2 flagged the gap. After explicit review both runs exited 0 with the newest bytes in place. | A remained in the source. It held the newest bytes once and the oldest bytes once. C held the oldest bytes in the backup both times. |
| Three distinct documents with `keep-all`, twice | Both runs stopped with exit 3 after the first rename. In the repeat the modification time changed while the local ID and hash stayed the same. | All three IDs and contents remained in the source. Only copy 1 had its new name. |

Both observations agreed on the original IDs, parents, hashes and revision IDs. The API still listed all 42 pre-cleanup revisions. All 19 snapshots verified, including the newest version of the reverted note. A link to C could now lead to an older version in the backup. Removing the backup could therefore remove access to the very history the user wanted to keep.

These trials measured moves within a streamed volume. They cannot establish what happens with a mirrored folder, a move out of Drive, a different client version or another provider. The API confirmed the two requested trash operations. The connector did not expose a per-file trash flag, so we also checked live folder listings and followed the original IDs. See [#89](https://github.com/CamiloMartinezM/numbered-copies/issues/89) for the identity and reversion problem and [#90](https://github.com/CamiloMartinezM/numbered-copies/issues/90) for the partial `keep-all` renames.

## Cleanup

On Windows, `clean --apply` checks the source volume before scanning. `apply_cleanup` repeats the check before reserving a backup to protect direct callers and catch a mount change during confirmation. A match blocks both ordinary cleanup and reviewed `keep-all` renames. The CLI exits 2 with no override. This check applies only to cleanup. Dry runs and other commands skip it.

The check resolves the folder path, then asks Windows for the containing volume with `GetVolumePathNameW` and its label and filesystem with `GetVolumeInformationW`. The volume in the [experiment](#google-drive-for-desktop-experiment) reported the label `Google Drive`, filesystem `FAT32` and a link count of zero on the volume root. All three must match, regardless of drive letter or folder names. If a required lookup fails, cleanup refuses separately without printing the path or assuming a provider. Other configurations may report different values, and an unrelated volume could share the signature. Passing the check gives no assurance about sync.

If even one folder could not be listed, the scan may have missed groups. Rule 10 stays yellow and the verdict explains that cleanup is blocked. A dry run shows the partial plan and exits 1 unless a flagged group already prevents planning (exit 2). `clean --apply` checks the list of unreadable folders before planning and exits 2 if the list has any entries, even if there are no groups. This prevents confirmation, backups and changes to other groups. Neither accepting nor skipping groups can make a scan complete.

For Python callers, `scan_folder` makes the root absolute at scan time without resolving links. It reads the root's identity with `lstat` before and after the walk. On POSIX the pair `(st_dev, st_ino)` identifies a device and inode. On Windows it identifies a volume and file ID. Both readings must agree and identify an ordinary folder. A failed lookup, link, junction, zero in either field or change during the walk leaves `ScanResult.root_identity` as `None`. This conservative rule can exclude a filesystem that legitimately uses zero. Scans, checks and previews still work.

`plan_cleanup` carries that identity into `CleanupPlan` alongside the absolute path, completeness, trusted folder and group selections. `clean --apply` checks the identity before confirmation or reporting an empty selection. `apply_cleanup` requires a complete scan, the same absolute path spelling and a matching identity. It rechecks the identity immediately before reserving the backup. A mismatch or missing identity raises `CleanupRefusedError` even with no groups selected. A direct call with a verified, complete empty plan still writes its manifest.

These are checks at specific times. The scan holds no directory handle. A filesystem that reuses identifiers or reports the same pair for different folders can hide a replacement. A writer can also change the folder between checks or after the final check. On Windows 11 with NTFS and Python 3.12 to 3.14, replacing the root with a matching tree blocked both empty and nonempty plans before backup. Unchanged roots produced the empty manifest or completed the selected group. These local trials did not cover POSIX or network filesystems.

`clean` runs the same check, prints the plan, and changes nothing without `--apply`. It cleans clear and accepted groups by default; warned groups need `--include-warned`, because a warning should be acknowledged, and so does an accepted group inside a numbered folder, because an acceptance covers a group's red results and not where the group lies. One function, `needs_include_warned`, decides this for both the plan and the yellow verdict line. A folder warning (rule 1 or 10) is no group to include, so the yellow verdict line suggests the option only when warned groups exist that the cleanup would leave out, and otherwise says the warning is about the folder. A flagged group stops the whole cleanup unless `--skip-flagged` leaves flagged groups out. When standard input is closed or empty, the confirmation question gets the answer "no" rather than a crash, so a script that forgets `--yes` changes nothing.

### Why keep the originals

A hash check describes bytes already read. An editor can still write or replace the file before the next system call. Deleting by path at that point risks losing the only copy of the newer bytes. A second check after moving the file can detect a change, but a writer with an open handle can write even later. Keeping the original under a separate name preserves those writes. The tradeoff is space for the original as well as a verified snapshot.

Renaming a hard link leaves the file accessible through its other names. After preparing the backups, cleanup checks every source in the group before the first move. This includes the kept copy for ordinary cleanup and only the numbered files for `keep-all`. Cleanup and restore also check each actual source and its destination on either side of the move, including a kept copy found under a new number. They require `lstat().st_nlink == 1` so a name outside the scanned trees counts too. This depends on the filesystem's link counts and cannot lock out concurrent changes. The snapshots under `files/` are written independently, even when two source paths share a file.

Both the moves into `originals/` and the final rename use the same atomic operation that refuses replacement. Windows provides it through `os.rename`. Linux uses `renameat2` with `RENAME_NOREPLACE` and macOS uses `renamex_np` with `RENAME_EXCL`, both through `ctypes`. A plain POSIX rename could overwrite an arrival. Copying or linking and then unlinking the source could remove a replacement. If the native operation is unavailable or fails, there is no fallback.

### Choosing the backup folder

The backup folder must be outside the scanned folder, empty or missing, and on the same filesystem. Before confirmation and again before reservation, `check_backup_dir` compares the scanned root's device with that of the nearest existing backup ancestor, including the backup folder itself. It rejects a dangling link, a file in the way or an inaccessible folder. It uses `stat` directly because `Path.exists` can hide errors. A group can lie on a mount below the root, so its folder's device is checked separately. Even matching device numbers do not guarantee that a rename can cross a mount boundary. An actual `EXDEV` leaves the source in place.

The default name, `<folder name>-<YYYYmmdd-HHMMSS>`, gets `-2`, `-3`, ... if already taken. Two runs can still pass the checks together. Each tries to create a missing folder exclusively, then creates `manifest.json` exclusively even in a pre-existing empty folder. Only one run wins. Parent creation happens separately so a failure there is reported accurately. A reservation error or failed first manifest write refuses the run with exit 2. A failed first write can leave the empty claim behind.

### Applying a group

The first three steps are common to both decisions. Steps 4 to 6 describe ordinary cleanup.

1. Check every copy against its recorded size, modification time and SHA-256. Check permissions and locks before making any backup. If the group has no plain file, check that the plain name is free without following links. Any error except a missing name skips the group.
2. Starting with the kept copy, create a snapshot of each file exclusively under `files/`, preserving the relative path. This protects verified backups against aliases such as NTFS short names. Flush each snapshot before checking its hash. Prepare the separate `originals/` tree and flush the folders and verified backup records.
3. After the journal flush, recheck every snapshot against its reviewed size and SHA-256. Finish this pass before rechecking any live copy or destination. List the folder for additional copies under any number. Skip on a change, an extra file or a listing error. Ignore names that have vanished and real directories named like numbered copies. A folder holding the plain name, a junction or a symlink counts as occupied even if its target is missing. A case-only rename counts as the same file when the previous spelling is absent and `os.path.samefile` confirms its identity. Two listed hard links count separately.
4. Move older originals from the highest number down to the plain file. This keeps the plain name stable for as long as possible when a sync client renumbers siblings. Check each file immediately before moving it. Record the move, flush the affected folders and check the moved file against the same size, time and hash. A mismatch stops the run before another change. A reappearing source name also stops the run unless the kept copy has moved there.
5. List the folder again to check for nesting under rule 9. Try the kept copy's hash at its own path, then at the plain name. Only if neither matches, search that listing for other numbers and try them in ascending order. If the sync client already gave the kept copy the plain name, record that. Otherwise check the plain name again and use the exclusive rename. A failed rename leaves the kept copy numbered unless the client already moved it to the plain name.
6. Verify that only the plain name remains and holds the kept copy's contents. A case change is allowed under the same conditions as in step 3. Report any remaining extra name and stop.

The extra pass reads each valid snapshot once more. It hashes up to the reviewed size in chunks and probes for one extra byte. A missing or unreadable snapshot, early EOF, growth or a different digest skips the group before any move or rename. The journal retains the initial backup records. A writer can still change a snapshot after it was read, so verify its hash again before recovery.

Each rule 9 recheck uses a fresh listing after the backup journal flush and after each move or rename. Before reading metadata, match names with the same parser and case folding as the scan. A name can belong to the planned group, its parent or a child. For example, `x (2) (1).md` can belong to a child of `x.md` even when `x (2).md` is missing. Keep the original group's names in the nesting check as they move out of the folder. An unreadable related entry still blocks cleanup, while `xylograph.png` needs no lookup for `x.md`.

On Windows, `lstat` identifies a junction as a directory without following it. Like the scan, cleanup excludes these directories when looking for parent and child groups, including during `--trust-from` and `keep-all` rechecks. A junction still occupies the group's own plain name, a copy number or a reserved destination. Mirror recovery keeps the stricter listing used by `compare`, which includes unsafe names when rebuilding the reviewed group.

For `keep-all`, rebuild the group after the backup and journal flush, then check every destination again. Rename the numbered files in ascending order using the same exclusive operation. Each rename gets a journal entry before the directory flush and verification. Check the exact names after each rename, verify the renamed file and recheck all final contents, including any plain file. A failure after a rename stops the run, even though no file went into `originals/`. Each individual rename is atomic. The group can be partially renamed and automatic rollback could overwrite a later edit.

When backing up or verifying a copy, cleanup reads only regular files. It checks the entry without following the last link and checks the open descriptor before reading. POSIX opens use `O_NOFOLLOW` and `O_NONBLOCK` so a link or FIFO substituted during the open cannot redirect or block it. Windows opens the entry itself with `FILE_FLAG_OPEN_REPARSE_POINT`.

### Cost of searching other copy numbers

For [#124](https://github.com/CamiloMartinezM/numbered-copies/issues/124), each disposable group had a plain Markdown file and a newer copy 1 with one extra line. In both versions, each group needed three fresh listings. Steps 3 and 6 checked membership independently. Step 5 checked nesting and used the same listing to look for other numbers. No listing crossed a write.

| Layout | Names listed in steps 3 and 6 | Names listed in step 5 | Names parsed for other numbers, before → after | Time spent on that parsing before | Total apply time, before → after |
| --- | ---: | ---: | ---: | ---: | ---: |
| 100 groups in one folder | 30,000 | 14,950 | 14,950 → 0 | 35 ms | 2.68 → 2.52 s |
| 100 groups in separate subfolders | 300 | 100 | 100 → 0 | 0.8 ms | 2.59 → 2.46 s |
| 100 groups and 2,000 other files in one folder | 430,000 | 214,950 | 214,950 → 0 | 434 ms | 4.69 → 4.00 s |
| 500 groups in one folder | 750,000 | 374,750 | 374,750 → 0 | 843 ms | 16.31 → 14.46 s |

Times are medians of three local runs on Windows with Python 3.12.14, timing `apply_cleanup` including backups and journal flushes. Disk timings varied, so the parsing column gives a better estimate of the work saved. In a separate ten-group run that moved each kept copy to copy 7, both versions parsed all 145 names in step 5. All runs verified the final files, snapshots and retained originals by SHA-256 and checked the manifest and journal against the recorded actions.

### Matching names in fresh listings

Every copy name contains a space followed by `(`, whether the number comes before the last extension or the full archive suffix. In [#196](https://github.com/CamiloMartinezM/numbered-copies/issues/196), `parse_copy_name` gained an early return for names without that pair. This avoids both regular expressions and the suffix lookup while keeping the matching rule in one place. Steps 3 and 6 still check plain names separately.

| One folder | Calls to `_copy_names` | Names reaching the first regex, before → after | Matching time, before → after | Whole command, before → after |
| --- | ---: | ---: | ---: | ---: |
| 1 group | 2 | 3 → 1 | 5.67 → 2.64 µs | 0.378 → 0.380 s |
| 5 groups and 20 pictures | 10 | 275 → 25 | 556 → 72 µs | 0.492 → 0.500 s |
| 100 groups and 2,000 pictures | 200 | 430,000 → 10,000 | 853 → 39 ms | 5.34 → 4.22 s |

Each group had a plain Markdown file and a newer copy 1 with one extra line. Matching times cover only `_copy_names` in steps 3 and 6, replaying the recorded names and group keys. Whole commands ran `uv run numbered-copies clean` with `--apply --yes` and an explicit backup folder on fresh inputs, including startup and disk flushes.

Times are medians on Windows 11 with Python 3.12.14, alternating which version ran first. Matching and the busy-folder command each used eight pairs of runs. Each small-folder command used 32 pairs. The command finished sooner in all eight busy-folder pairs. In the small folders, matching saved less than a millisecond and the command medians rose slightly.

Both versions made 300 fresh listings and 300 rule 9 checks in the busy folder. In a separate run, moving each of ten kept copies to copy 7 forced the step 5 search. Both versions found all ten across the same 145 names. Live files, snapshots and moved originals matched by SHA-256. Manifests and journals matched after accounting for the temporary paths and start times.

### Recording and recovering changes

The initial manifest describes every group before the first move. Each `copies` entry includes the scanned path, size, modification time, SHA-256 and planned snapshot path. The ordered `move` list maps each older source to its destination under `originals/`. Ordinary groups record the kept copy and target separately. For `keep-all`, the move list is empty and the ordered `rename` list gives each numbered source and destination in the same folder. Even if the process dies immediately after a change, both candidate locations and the independent snapshot are known.

Writing the complete plan and all earlier outcomes after each group would make the total bytes written grow quadratically. Cleanup replaces the initial manifest after the first group so a problem saving outcomes surfaces early. It writes the remaining outcomes together when the run finishes, stops early or handles an interruption. If the first group is also the last, one update covers both. The final manifest has the same keys and contains every outcome in plan order.

Cleanup remembers the reserved directory and takes the identity of the exclusive `manifest.json` claim from its open handle. Before snapshots, journal writes, moves and renames, it checks that the directory is the same and that the manifest is still the expected regular file with one link, the same size and the same modification time. A different ordinary directory fails even if both records moved with it.

Each save creates `manifest.json.tmp` exclusively. After `fsync`, cleanup rewinds the same handle and compares the file with the serialized bytes. It reads at most the serialized length plus one byte to detect growth. A mismatch or read failure leaves the empty claim or the previous manifest in place.

After closing the temporary file, cleanup rechecks the directory, the destination and the temporary file before replacement. It also checks the destination's SHA-256 against the bytes last published, initially the empty claim. Only a successful replacement advances the expected identity to that of the open temporary file. The same checks apply to interrupted saves. If the journal fails, cleanup can still save the group's outcome in a verified manifest. If the folder or manifest cannot be verified, the command warns against relying on the requested path.

Cleanup keeps descriptors for the folder and records until the run ends on POSIX to prevent inode reuse. It closes handles between writes on Windows to allow renames. These checks hold only at the time of each read. A writer can still change the temporary file after verification. Cleanup avoids rereading the entire plan for every group, so an in-place edit preserving size and modification time may go undetected until the next publication. Each manifest digest check reads at most the expected length plus one byte.

Cleanup creates the journal exclusively with the first batch of verified backups. An empty plan leaves only the manifest. Later opens append without creating a missing file. Before writing, cleanup checks that the open descriptor and the directory entry both identify the original regular file with one link. It checks the entry again after flushing and before each move or rename. These identity checks cannot detect edits to the same journal file.

The journal records the verified backups together before the group-wide recheck. A skipped group can have backup records without any move. Each successful move gets a `from` and `to` record before verification, with no claim about the moved bytes. The expected hash is in the plan and the backup record. The rename is also recorded immediately. A hard exit may leave groups only in the journal and the last action missing or incomplete. Inspect the paths in the plan as well as the records. Both formats use JSON escapes for non-ASCII characters, including unpaired surrogates in filesystem names.

Snapshots use `os.fsync` on the same binary handle used to write the file. This preserves a final Ctrl+Z byte and lets Windows flush the snapshot even after it inherits a read-only attribute. Where supported, directory flushes cover newly created folders through the first existing parent, the journal folder and the source and destination of each move. Windows lacks directory flush support. An unsupported directory flush is tolerated, while an I/O failure aborts that step. Flushes cannot guarantee recovery after power loss.

A failure before the group's first move gives `skipped` and the run normally continues. After a successful move, a failure gives `stopped` and the run ends. A lost reservation or journal failure always ends the run with the same distinction for the group. A failed manifest update also ends the run and preserves the outcome. In these cases `CleanupStoppedError` carries the outcomes and the command exits 3. Ctrl+C attempts to save completed and partial outcomes before re-raising the interrupt. The command prints any note about a failed save and exits 130.

### Permission checks

On POSIX, the group's folder needs write and search permission. Read-only files in a writable folder can move. Windows checks the read-only attribute of every file including the kept copy. It also probes each with `CreateFileW` requesting `DELETE` access and all sharing modes, then immediately closes the handle. This identifies a program that denies delete sharing, including Python's normal `open`. A trial rename could trigger syncing and might fail to undo. A program can still acquire a lock after the probe, so the real move must handle failure too.

## Walking the folder

The scan collects file names and subfolder names from the same directory listing. Separate walks could report a newly created folder without scanning its files. The scan records numbered folders from their parent's listing, so a numbered folder can also appear among the folders that could not be listed.

The walk uses paths as given and prunes excluded folders, symlinked folders and Windows junctions before recording subfolder names or descending. Python's `os.walk` alone can still enter junctions with `followlinks=False`. Skipped subtrees are outside the scan and do not count as listing errors.

## Implementation

- Python 3.12 or later, managed with uv; `cyclopts` for the command line and `rich` for output.
- `src/numbered_copies/` contains `files.py` (folder walking), `fileops.py` (shared filesystem checks, reads and flushes), `copies.py` (name parsing, groups, file content), `rules.py` (rules, reports, manual and trusted acceptance), `keep_all.py` (destination checks), `cleanup.py` (plan, backups, manifest, journal), `merge.py` (explicit folder merge), `compare.py` (vault comparison and reviewed restores), `trash_exports.py` (local export readers), `review_trash.py` (trash review and individual decisions) and `cli.py` (commands).
- Tests build their folders in `tmp_path` and never touch real folders; `ruff`, `ruff format`, and strict `mypy` gate every change.
