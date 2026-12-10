# Changelog

## Unreleased

- First version: `scan`, `check`, and `clean` commands that find numbered copies (`name (1).ext`, `name (2).ext`, ...) in a folder tree, check ten rules as green, yellow, or red, and keep the highest-numbered copy under the plain name with backups and a manifest.
- `scan`, `check`, and `clean` no longer crash when the copies in groups add up to 1 PiB or more (sparse files, for example): the total size is shown in TB, for example `1024.0 TB`.
- The group tables of `scan`, `check`, and `clean` show each copy's full modification time, seconds included, instead of cutting it to the first 16 characters. A time before 1970 keeps its ` UTC` marker, and a time that cannot be represented shows its whole `... ns since 1970` text.
