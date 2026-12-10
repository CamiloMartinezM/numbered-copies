# Changelog

## Unreleased

- First version: `scan`, `check`, and `clean` commands that find numbered copies (`name (1).ext`, `name (2).ext`, ...) in a folder tree, check ten rules as green, yellow, or red, and keep the highest-numbered copy under the plain name with backups and a manifest.
- `scan`, `check`, and `clean` no longer crash when the copies in groups add up to 1 PiB or more (sparse files, for example): the total size is shown in TB, for example `1024.0 TB`.
- Rule 7 is red, instead of yellow, when copies with different content share the newest time and every one of them is smaller than the largest copy, because whichever of them is the newest version, it is smaller. It stays yellow when a tied copy is as large as the largest copy.
- Accept files keep each path exactly as written, so a group whose path starts or ends with a space is matched again by `--accept`. An entry is the fingerprint, exactly two spaces, and the path; whitespace before the fingerprint is still ignored.
- Groups that fail rule 9 (an unreadable copy, an empty `(max)`, nested copies) can never be accepted, and the tool no longer offers them: `check --write-flagged` writes them as comments only, with their reasons and a note, and reports how many of the written groups cannot be accepted; an entry added by hand does not accept such a group, and `check --accept` names it. The refusal of `clean` suggests `--accept` only when a flagged group can be accepted, and counts the flagged groups that fail rule 9.
- Groups inside numbered folders, such as `Projects (1)/f.md` and `Projects (1)/f (1).md`, are warned instead of clear, so `clean` leaves them alone unless `--include-warned` is given: rule 10 now gives each group inside a numbered folder below the scanned folder a yellow result naming that folder, also in the rule counts and the `--json` report. The scanned folder itself does not count.
