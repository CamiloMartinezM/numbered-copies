# Changelog

## Unreleased

- First version: `scan`, `check`, and `clean` commands that find numbered copies (`name (1).ext`, `name (2).ext`, ...) in a folder tree, check ten rules as green, yellow, or red, and keep the highest-numbered copy under the plain name with backups and a manifest.
- `scan`, `check`, and `clean` no longer crash when the copies in groups add up to 1 PiB or more (sparse files, for example): the total size is shown in TB, for example `1024.0 TB`.
- `clean --apply` writes `manifest.json` as soon as the backup folder exists, so a backup folder never lacks a manifest, even when the plan is empty or the run ends during the first group.
- `clean --apply` no longer stops a group when a file disappears or cannot be read while it looks for the kept copy after the deletions, for example because a sync client renamed it at that moment: that name counts as "not here" and the search goes on to the next one.
- `clean --apply` finds the kept copy after the deletions under any copy number of its group, not only under the numbers the group had, so a sync client that renumbers `x (2).md` into the free slot `x (1).md` no longer stops the run. Only a file with the kept copy's hash is renamed.
- `clean --apply` checks the backup folder before it asks for confirmation: a `--backup-dir` inside the scanned folder or already holding files is refused with exit 2 and no question, and one that names an existing file is refused with a message instead of a `NotADirectoryError` traceback. `apply_cleanup` raises `CleanupRefusedError` for a file path.
- `clean --apply` without `--yes` counts end of input at the confirmation question (standard input closed or redirected from an empty source) as "no": it prints "Cancelled; nothing was changed." and exits 1 instead of ending in an `EOFError` traceback.
