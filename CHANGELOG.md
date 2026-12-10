# Changelog

## Unreleased

- First version: `scan`, `check`, and `clean` commands that find numbered copies (`name (1).ext`, `name (2).ext`, ...) in a folder tree, check ten rules as green, yellow, or red, and keep the highest-numbered copy under the plain name with backups and a manifest.
- `scan`, `check`, and `clean` no longer crash when the copies in groups add up to 1 PiB or more (sparse files, for example): the total size is shown in TB, for example `1024.0 TB`.
- A file that contains a NUL byte is binary: rules 4, 5 and 8 no longer compare NUL-padded blocks as text, and `--diff` no longer prints their control characters.
- Empty copies and copies above 64 MiB no longer make rules 4 and 5 red as if they were binary: an empty copy counts as neither text nor binary, and a copy that is too large to compare is named in the detail of rules 4, 5 and 8, which never go red or yellow because of it. The `--json` report gives every copy a `kind`: `text`, `binary`, `empty` or `too large`.
- Rules 4 and 5 are now red when a binary copy is replaced by a text one, such as an HTML error page saved under a PDF's name, as they already were for text replaced by binary. Accepting the group still turns them yellow.
- `check` and `clean` no longer mix a copy's size and time from the scan with a hash and text read later: each copy's size and modification time are read again from the open file, and a copy that differs from the scan or changes while it is read is reported as changed during the check. Rule 9 is red and names it, rules 3 to 8 are n/a for that group, and it cannot be accepted, so `clean` refuses it or leaves it out with `--skip-flagged`. The `--json` report gives every copy a `changed_during_check` flag.
