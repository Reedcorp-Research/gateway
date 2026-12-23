# Skill template: copy this for each new task

# Skill: <short-name>

Scope: <one issue or one behavior only>. One purpose.

## Files and exact locations

- `path/to/file.py`
  - Line ~N: <exact change>
  - ...

## Do not touch

- <what must not change>

## Expected test

- `tests/...::test_name` — <exact assertion>
- `uv run pytest` and `uv run ruff check src tests` pass
