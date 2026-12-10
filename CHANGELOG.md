# Changelog

## Unreleased

- First version: `scan`, `check`, and `clean` commands that find numbered copies (`name (1).ext`, `name (2).ext`, ...) in a folder tree, check ten rules as green, yellow, or red, and keep the highest-numbered copy under the plain name with backups and a manifest.
- `scan`, `check`, and `clean` no longer crash when the copies in groups add up to 1 PiB or more (sparse files, for example): the total size is shown in TB, for example `1024.0 TB`.
- Sizes that round up to 1024 of a unit are shown in the next unit up, so a total just below 1 MiB reads `1.0 MB` instead of `1024.0 KB`; the same holds for GB and TB.
- The tool now installs and runs on Python 3.13 and later, not only on 3.12; the tests, ruff and mypy pass on 3.12, 3.13 and 3.14.
