# Changelog

## Unreleased

- First version: `scan`, `check`, and `clean` commands that find numbered copies (`name (1).ext`, `name (2).ext`, ...) in a folder tree, check ten rules as green, yellow, or red, and keep the highest-numbered copy under the plain name with backups and a manifest.
- `scan`, `check`, and `clean` no longer crash when the copies in groups add up to 1 PiB or more (sparse files, for example): the total size is shown in TB, for example `1024.0 TB`.
- Names that differ only in case, such as `a.md`, `a (1).md` and `A (2).md`, are now one group on every platform, so the highest copy is found across all spellings and `Notes.md` with `notes (1).md` is no longer missed. Rule 2 is red when the files spell the plain name differently (a reviewed group can still be accepted), and rule 9 is red when two files claim one copy number.
- Copy numbers before `.tar.gz`, `.tar.bz2`, `.tar.xz` and `.tar.zst` are recognised: `archive (1).tar.gz` is copy 1 of `archive.tar.gz`. It joins the group of `archive.tar (1).gz`, the form that already worked, and the kept copy is renamed to `archive.tar.gz`. Rule 9 is red when both spellings carry the same number.
- Nested copies are now detected by name: `a.md`, `a (1).md`, `a (2) (1).md` and `a (2) (2).md` make both groups red under rule 9 even though `a (2).md` is missing, instead of leaving a new group behind after a cleanup. `Budget (2019).md` with `Budget (2019) (1).md` is still an ordinary group.
- `scan` and `check` now list lone numbered files, such as a single `notes (1).md` with no plain file and no other copy, under a "Lone numbered files" heading after the summary, and `check --json` has them as `lone_files`. Only numbers below 1000 are listed, so year-like names such as `Holiday (2001).md` stay out. The list never changes the verdict or the exit code, and `clean` never touches these files.
