# Changelog

## Unreleased

- First version: `scan`, `check`, and `clean` commands that find numbered copies (`name (1).ext`, `name (2).ext`, ...) in a folder tree, check ten rules as green, yellow, or red, and keep the highest-numbered copy under the plain name with backups and a manifest.
- `scan`, `check`, and `clean` no longer crash when the copies in groups add up to 1 PiB or more (sparse files, for example): the total size is shown in TB, for example `1024.0 TB`.
- Sizes that round up to 1024 of a unit are shown in the next unit up, so a total just below 1 MiB reads `1.0 MB` instead of `1024.0 KB`; the same holds for GB and TB.
- The tool now installs and runs on Python 3.13 and later, not only on 3.12; the tests, ruff and mypy pass on 3.12, 3.13 and 3.14.
- The group tables of `scan`, `check`, and `clean` show each copy's full modification time, seconds included, instead of cutting it to the first 16 characters. A time before 1970 keeps its ` UTC` marker, and a time that cannot be represented shows its whole `... ns since 1970` text.
- `scan`'s Newest column lists every copy that has the newest modification time, for example `(1), (2)` or `plain, (2)`, instead of showing only the highest-numbered one of a tie.
- `check` rejects a `--json` or `--write-flagged` path that is a folder or whose parent folder does not exist before it reads any copy: it names the option and the path and exits 2, instead of ending in a traceback after the whole check.
- `scan` and `check` name the numbered folders (never cleaned) and the folders that could not be listed, relative to the scanned folder under the summary, instead of only counting them in rule 10 or, for `scan`, not mentioning them. A long list ends with "and N more"; `check --json` keeps the full lists.
- `scan` exits 1 when a folder could not be listed, because groups may be missing from its list, and 0 otherwise. Numbered folders alone do not change its exit code.
- The yellow verdict line of `check` and `clean` suggests `--include-warned` only when warned groups exist that the cleanup would leave out. When only rule 1 or 10 is yellow, it says the warning is about the folder and names the rule, for example `warnings about the folder only (rule 10)`.

- Rule 7 is red, instead of yellow, when copies with different content share the newest time and every one of them is smaller than the largest copy, because whichever of them is the newest version, it is smaller. It stays yellow when a tied copy is as large as the largest copy.
- Accept files keep each path exactly as written, so a group whose path starts or ends with a space is matched again by `--accept`. An entry is the fingerprint, exactly two spaces, and the path; whitespace before the fingerprint is still ignored.
- Groups that fail rule 9 (an unreadable copy, an empty `(max)`, nested copies) can never be accepted, and the tool no longer offers them: `check --write-flagged` writes them as comments only, with their reasons and a note, and reports how many of the written groups cannot be accepted; an entry added by hand does not accept such a group, and `check --accept` names it. The refusal of `clean` suggests `--accept` only when a flagged group can be accepted, and counts the flagged groups that fail rule 9.
- Groups inside numbered folders, such as `Projects (1)/f.md` and `Projects (1)/f (1).md`, are warned instead of clear, so `clean` leaves them alone unless `--include-warned` is given: rule 10 now gives each group inside a numbered folder below the scanned folder a yellow result naming that folder, also in the rule counts and the `--json` report. The scanned folder itself does not count.
