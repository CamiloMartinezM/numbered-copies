# Coding standards

These rules apply to code and tests in this repository. A review checks the change against every one of them.

## Code

- This is a small command-line tool, not a production application or framework. Write the simplest Python that solves the current task, in a form a collaborator can read and change: plain functions, top-to-bottom scripts, a few well-named helpers, literal dictionaries or lists for small configurations, shallow nesting, clear variable names, and one-use or file-specific logic kept inline.
- Add an abstraction, a helper or more generality (reusable, extensible, framework-like, enterprise-style or production-grade code, parser utilities for simple inputs, one-off error-handling layers) only for a concrete benefit the task shows, such as clearer code, a simpler implementation or genuine reuse across Python files, and keep it no broader than that evidence supports.
- Prefer obvious code to clever code unless the clever version has a clear performance or correctness advantage.
- Rename an interface that nothing has been released against outright, without deprecated aliases, migration shims or dual-name support.
- For each new Python feature, organize new and substantially modified modules for top-down comprehension when practical: module docstring; `from __future__` imports; standard-library, third-party, then local imports; `__all__`; module logger; constants; types, protocols, enums, and dataclasses; custom exceptions; public classes; public API functions; private `_helpers`; `main()`; and the `if __name__ == "__main__":` guard. Move an item earlier when a definition-time dependency requires it.
- Within classes, prefer class attributes, `__init__`, alternative constructors, static methods, properties, public methods, protected/private methods, then less-central special methods. Keep related special methods near the public behavior they support when that reads more clearly.
- Use one leading underscore for module-private helpers and ordinarily for class internals. Reserve double-leading underscores for intentional name mangling. Define double-sided “dunder” methods only when they are Python-defined special methods, and define no module attribute in dunder form except `__all__` and `__version__`.
- Every function, including private, nested and local helpers, has a Google-style docstring: one line for a genuinely simple function, otherwise `Args:`, `Returns:` and `Raises:` sections, plus `Examples:` or `Notes:` when they provide useful context.
- Avoid `# noqa`; fix the underlying lint issue when practical.
- When a change alters a contract (a function signature, return value, option name, rule number or file format such as the JSON report, the accept file or the manifest), grep for every consumer and check each one against the new contract.
- An all-or-nothing guard, such as a check that every copy was read or that every group passed, covers every input it promises to cover.

## Tests

- Test stable behavior rather than incidental argument lists, exact configuration paths, or implementation details likely to change.
- Keep tests proportional to risk and focused on functionality or user-visible behavior. Do not add tests whose main purpose is to assert that files, configuration keys, or static values exist unless that contract is itself the feature under test.
- Create synthetic fixtures in `tmp_path` or `tests/` for folders, files, and similar inputs rather than depending on real folders or unrelated committed artifacts.
- A test that fakes a framework or the file system, such as a stand-in for `os.remove`, is backed by a test that runs the real code on a tiny folder.
