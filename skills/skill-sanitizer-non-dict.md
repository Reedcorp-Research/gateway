# Skill: sanitizer-non-dict

Scope: Issue 2 only. One purpose: make `SanitizedStream.feed` handle non-list `tool_calls` and non-dict call entries without raising.

## Files and exact locations

- `src/fleet_gateway/sanitizer.py`
  - `SanitizedStream` dataclass: add `malformed_seen: bool = False` field
  - `feed()`: before `for call in tool_calls`, add:
    - `if not isinstance(tool_calls, list): self.dropped_reasons.append("malformed_arguments:"); self.malformed_seen = True; return []`
    - inside loop: `if not isinstance(call, dict): self.dropped_reasons.append("malformed_arguments:"); self.malformed_seen = True; continue`
  - `finalize()`: change `if self.calls:` to `if self.calls or self.malformed_seen:` so a response whose only call is malformed returns `denied`

## Do not touch

- Do not change the refusal or `[DONE]` handling.
- Do not change `_close_call` or `_kept`.

## Expected test

- `tests/test_sanitizer.py::test_non_dict_tool_delta_does_not_raise` — feed `data: {"choices":[{"delta":{"tool_calls":["bad"]}}]}` then `data: [DONE]`; assert no exception, last line is `data: [DONE]`, `finish` returns `denied` with a `malformed_arguments:` reason
- `uv run pytest` and `uv run ruff check src tests` pass
