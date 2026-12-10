# Changelog

## Unreleased

- First version: `scan`, `check`, and `clean` commands that find numbered copies (`name (1).ext`, `name (2).ext`, ...) in a folder tree, check ten rules as green, yellow, or red, and keep the highest-numbered copy under the plain name with backups and a manifest.
- `scan`, `check`, and `clean` no longer crash when the copies in groups add up to 1 PiB or more (sparse files, for example): the total size is shown in TB, for example `1024.0 TB`.
- The group tables of `scan`, `check`, and `clean` show each copy's full modification time, seconds included, instead of cutting it to the first 16 characters. A time before 1970 keeps its ` UTC` marker, and a time that cannot be represented shows its whole `... ns since 1970` text.
- `scan`'s Newest column lists every copy that has the newest modification time, for example `(1), (2)` or `plain, (2)`, instead of showing only the highest-numbered one of a tie.
- `check` rejects a `--json` or `--write-flagged` path that is a folder or whose parent folder does not exist before it reads any copy: it names the option and the path and exits 2, instead of ending in a traceback after the whole check.
- `scan` and `check` name the numbered folders (never cleaned) and the folders that could not be listed, relative to the scanned folder under the summary, instead of only counting them in rule 10 or, for `scan`, not mentioning them. A long list ends with "and N more"; `check --json` keeps the full lists.
- `scan` exits 1 when a folder could not be listed, because groups may be missing from its list, and 0 otherwise. Numbered folders alone do not change its exit code.
- The yellow verdict line of `check` and `clean` suggests `--include-warned` only when warned groups exist that the cleanup would leave out. When only rule 1 or 10 is yellow, it says the warning is about the folder and names the rule, for example `warnings about the folder only (rule 10)`.
