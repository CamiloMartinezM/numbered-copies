# AGENTS.md

Instructions for anyone, human or coding agent, who changes this repository.

## What this repository is

`numbered-copies` is a small command-line tool that finds numbered copies such as `name.ext`, `name (1).ext`, `name (2).ext` in any folder tree, checks whether the highest-numbered copy is clearly the one to keep, and can clean up the rest with backups. `README.md` describes the commands, the rules, and the cleanup procedure; `docs/design.md` explains why the tool works the way it does.

- `src/numbered_copies/files.py`: folder walking (`find_files`, `find_dirs`, `format_size_bytes`).
- `src/numbered_copies/copies.py`: copy-name parsing, groups, and file content.
- `src/numbered_copies/rules.py`: the ten rules, group and folder reports, accept files and trusted copies.
- `src/numbered_copies/fileops.py`: shared folder checks, regular-file reads and disk flushes.
- `src/numbered_copies/keep_all.py`: check the names of documents kept separately after review.
- `src/numbered_copies/cleanup.py`: cleanup plan, backups, manifest.
- `src/numbered_copies/merge.py`: merge one numbered folder into its plain sibling with verified snapshots of both trees.
- `src/numbered_copies/compare.py`: local vault comparison and recovery of reviewed notes.
- `src/numbered_copies/trash_exports.py`: local Remotely Save plan and Drive trash export readers.
- `src/numbered_copies/review_trash.py`: local evidence for missing and returning notes and one reviewed quarantine or restore.
- `src/numbered_copies/cli.py`: the `scan`, `check`, `clean`, `merge-folders`, `compare` and `review-trash` commands (cyclopts and rich).
- `scripts/make_demo.py`: draws `docs/demo.avif`, the animation at the top of README.md, from what `check` and `clean` print for a demo folder.
- `.github/workflows/ci.yml`: lint, types and the tests on Linux, macOS and Windows under Python 3.12 to 3.14, with combined coverage and the badges.

## Safety

- `scan` and `check` are read-only and may run on any folder.
- `clean --apply` moves older originals to the backup folder and renames kept copies. For a reviewed `keep-all` group, it renames every numbered file in place. Run it only on throwaway folders, or on a real folder whose owner has approved that exact folder and those options. Moving a file out of a synced folder can delete the cloud copy.
- `compare` is read-only by default. `compare --apply` moves the selected vault notes into the backup folder and installs their kept copies. Use the same approval precautions as for `clean --apply` and keep sync paused throughout recovery.
- `review-trash` previews by default. Applying moves one live vault or mirror note into the backup folder or installs a copy at a missing vault path. Apply the `clean --apply` precautions to both trees, the exact selection, digest, supplied evidence and backup folder. Keep sync paused through recovery. Never infer approval from a plan. Use only local files and synthetic exports for tests. Keep private plans, note paths, hashes and Drive IDs out of the repository.
- `merge-folders` previews by default. With `--apply` it moves files into the plain sibling and removes empty source folders. Apply the `clean --apply` approval precautions to both trees and the backup folder. Keep sync paused through recovery and review the resulting groups with `check`.
- Tests build their folders in `tmp_path`; never point a test at a real folder.

## Environment

- Run Python and pytest through uv from the repository root, for example `uv run pytest tests/test_rules.py`; `uv run` builds `.venv` from `uv.lock` on first use. Change dependencies with `uv add` or `uv remove`, which update `pyproject.toml` and `uv.lock` together.
- Run the tool itself with `uv run numbered-copies <command> <folder>`.
- Every user-visible change gets an entry under `## Unreleased` in `CHANGELOG.md`.

## Coding standards

Read `CODING_STANDARDS.md` before writing or reviewing code or tests.

## Validation

After a change, review the diff against `CODING_STANDARDS.md`, then run:

- the tests that cover the changed behavior, and the whole suite before finishing (`uv run pytest`);
- `uv run ruff check src tests scripts`, `uv run ruff format --check src tests scripts`, and `uv run mypy src tests scripts`;
- a read-only `check` on a sample folder when output or rules changed.

`tests/test_cli_golden.py` compares what `scan`, `check` and `clean` print with the expected files in `tests/golden`. When an output change is intended, rewrite those files by running that test once with the environment variable `UPDATE_GOLDEN=1` (`UPDATE_GOLDEN=1 uv run pytest tests/test_cli_golden.py`; in PowerShell set `$env:UPDATE_GOLDEN = "1"` first and remove it afterwards), then review their diff like any other change.

When what `check` or `clean` print changes, draw the README animation again with `uv run python scripts/make_demo.py` and inspect `docs/demo.avif`, including the zooms and transitions, before committing it.

CI (`.github/workflows/ci.yml`) runs the checks above on every pull request and every push to `main`. On `main` it also rewrites the `badges` branch, which holds only the test and coverage badges that README.md shows; never base work on that branch.

The commit hook `.githooks/pre-commit` runs `ruff check`, `ruff format --check` and `mypy` on staged Python files and blocks the commit on failure; enable it once per clone with `git config core.hooksPath .githooks`.

## Git workflow

- Work on a `feature/<topic>` or `fix/<topic>` branch cut from `main`, and merge it back with `git merge --no-ff <branch>` or a pull request.
- Reference the issue a change fixes in the commit message or pull request.

## Vocabulary

Use the terms of `docs/design.md` consistently: *plain file* (`name.ext`), *copy N* (`name (N).ext`), *group* (a plain file and its copies in one folder), *ladder* (the copy numbers present), *kept copy* (the highest-numbered copy), and *clear*, *warned*, *flagged* for a group with no yellow or red, yellow but no red, or any red result.

## Agent skills

### Issue tracker

Issues live in GitHub Issues for `CamiloMartinezM/numbered-copies`, managed with the `gh` CLI. See `docs/agents/issue-tracker.md`.

### Triage labels

The five default triage labels, each under its own name: `needs-triage`, `needs-info`, `ready-for-agent`, `ready-for-human`, `wontfix`. See `docs/agents/triage-labels.md`.

### Domain docs

Single-context: `GLOSSARY.md` and `docs/adr/` at the repo root, both created when first needed. Until then the Vocabulary table in `docs/design.md` is the glossary. See `docs/agents/domain.md`.
