# Coding Standards

Where a tool checks a rule, the tool wins; this file says why. `scripts/check` runs every tool, locally and in CI.

The rules cover the service in `src/` and its tests. `enclosure/` (the 3D model and its print scripts) is not deployed and is exempt: no lint, format or type checks.

## No comments

Code explains itself through names, small functions, types and tests. What a comment would say becomes a better name, an extracted function, a type or a test. Why a decision was made goes into the issue or PR.

Allowed, because a tool reads them:

- Tool directives with a rule code: `# noqa: E501`, `# type: ignore[attr-defined]`.
- Strings the service uses at runtime.

Not allowed: commented-out code (ruff `ERA`), `TODO`/`FIXME` (ruff `FIX`, open an issue instead), comments that retell a line, section headings inside a file.

Existing comments and docstrings go when the code around them is rewritten anyway, not in a sweep and not because something else in the file changed.

## Checks before every push

`scripts/check` runs `ruff format --check`, `ruff check`, `mypy` and `pytest`. CI runs the same script on every pull request and push. Locally, the pre-push hook runs it:

```sh
git config core.hooksPath .githooks
```

A rule is switched off only for one line, with its code, never for a whole file without a reason in the PR.

## Types everywhere

- `mypy --strict` on `src/`: every function has annotated parameters and return type.
- No bare `Any` (ruff `ANN401`). Data with a fixed shape is a `dataclass`, `TypedDict` or a model from `music_assistant_models`, not a `dict`.
- `type: ignore` only with a code (ruff `PGH003`).
- pyscard and evdev ship no types and are not installed in CI; mypy treats them as `Any` at the import, and the code wraps them so `Any` does not spread.

Tests are linted but not annotated (`ANN` is off for `tests/`) and not type-checked yet.

## Tests check modules, not single functions

- A test drives a module through its public interface and checks behaviour you could observe from outside. Internal helpers are tested through it.
- A refactoring that keeps behaviour must not break a test. If one breaks, it tested the implementation.
- Mock only at the edges of the system: Music Assistant, the NFC reader, the input device, the clock. Never mock this package's own modules. Files are real, in a temporary directory.
- Test names describe behaviour in the project's words (see below), e.g. `test_tag_lifted_and_replaced_within_debounce_changes_nothing`.
- Each acceptance criterion of an issue becomes at least one test.

## Words

The UI says **Figur**; code, API and files say **tag** (`tags.yaml`). Use the terms the README uses and do not invent synonyms.
