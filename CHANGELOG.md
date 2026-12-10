# Changelog

## Unreleased

- First version: `scan`, `check`, and `clean` commands that find numbered copies (`name (1).ext`, `name (2).ext`, ...) in a folder tree, check ten rules as green, yellow, or red, and keep the highest-numbered copy under the plain name with backups and a manifest.
- `scan`, `check`, and `clean` no longer crash when the copies in groups add up to 1 PiB or more (sparse files, for example): the total size is shown in TB, for example `1024.0 TB`.
- Rule 7 is red, instead of yellow, when copies with different content share the newest time and every one of them is smaller than the largest copy, because whichever of them is the newest version, it is smaller. It stays yellow when a tied copy is as large as the largest copy.
- Accept files keep each path exactly as written, so a group whose path starts or ends with a space is matched again by `--accept`. An entry is the fingerprint, exactly two spaces, and the path; whitespace before the fingerprint is still ignored.
