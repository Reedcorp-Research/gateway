"""SSE stream sanitizer per functional specification §3.4 and schemas §1.3/§3.2."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime

from .identity import AliasRegistry, name_allowed
from .manifests import LoadedManifests, ModelSpec

REFUSAL = "Tool calls in this response were denied by gateway policy."


@dataclass
class BufferedCall:
    index: int
    id: str | None = None
    name: str = ""
    args: str = ""

    def complete(self) -> bool:
        """True once the name is present and the arguments are valid JSON.

        An omitted or empty ``arguments`` field is complete and is emitted as
        ``"{}"``. Any non-empty string must parse as JSON.
        """
        if not self.name:
            return False
        if self.args == "":
            return True
        try:
            json.loads(self.args)
        except json.JSONDecodeError:
            return False
        return True


@dataclass
class SanitizedStream:
    """Buffers delta.tool_calls by index and id.

    A call whose name is not allowed is omitted. Other calls in the same response
    are kept. Malformed arguments still drop the response when nothing remains.
    """

    loaded: LoadedManifests
    spec: ModelSpec
    now: datetime
    restarted_at: datetime
    registry: AliasRegistry | None = None
    calls: dict[int, BufferedCall] = field(default_factory=dict)
    dropped_reasons: list[str] = field(default_factory=list)
    stripped_reasons: list[str] = field(default_factory=list)
    stripped_indexes: set[int] = field(default_factory=set)
    malformed_seen: bool = False
    emitted_refusal: bool = False
    decided: bool = False
    decision: str = "allow"

    def _denial_reason(self, name: str) -> str | None:
        effective = self.loaded.effective(self.spec, self.now, self.restarted_at)
        if not name_allowed(name, effective.tools, self.registry) or self.loaded.tool_is_denied(self.spec, name, self.registry):
            return f"tool_not_allowed:{name}"
        return None

    def feed(self, chunk_text: str) -> list[str]:
        """Return SSE lines to forward for one upstream chunk."""
        line = chunk_text.strip()
        if not line:
            return []
        if line == "data: [DONE]":
            # [DONE] ends the response that was streamed. It is not itself a tool call.
            return self.end_lines(chunk_text)
        if not line.startswith("data:"):
            return [chunk_text]
        try:
            payload = json.loads(line[5:].strip())
        except json.JSONDecodeError:
            return [chunk_text]

        choice = (payload.get("choices") or [{}])[0]
        delta = choice.get("delta") or {}
        tool_calls = delta.get("tool_calls")

        if not tool_calls:
            if self.calls and choice.get("finish_reason"):
                # The response was decided by tool calls, so the finish_reason chunk is
                # held until end_lines can emit the reassembled calls or the refusal.
                return []
            # §3.4: non-tool content passes through unchanged (text, thinking, usage).
            return [chunk_text]

        if not isinstance(tool_calls, list):
            self.dropped_reasons.append("malformed_arguments:")
            self.malformed_seen = True
            return []

        for call in tool_calls:
            if not isinstance(call, dict):
                self.dropped_reasons.append("malformed_arguments:")
                self.malformed_seen = True
                continue
            raw_index = call.get("index", 0)
            try:
                idx = int(raw_index)
            except (TypeError, ValueError):
                self.dropped_reasons.append("malformed_arguments:")
                self.malformed_seen = True
                continue
            buf = self.calls.setdefault(idx, BufferedCall(index=idx))
            if call.get("id"):
                buf.id = call["id"]
            if call.get("function", {}).get("name"):
                buf.name += call["function"]["name"]
            if call.get("function", {}).get("arguments"):
                buf.args += call["function"]["arguments"]
            # A call with accumulated arguments is checked immediately. A call
            # with a name but no arguments stays buffered until finalize, so a
            # partial name is never wrongly treated as complete.
            if buf.args and buf.complete() and buf.index not in self.stripped_indexes:
                self._close_call(buf)
        # Tool-call deltas are buffered; nothing is emitted until the whole response
        # has been decided, so a malformed call later in the response is still seen.
        if not self.decided:
            return []
        return []

    def _close_call(self, buf: BufferedCall) -> str | None:
        """Strip one completed call whose name is not allowed.

        Malformed accumulated arguments are recorded later, with a reason code that
        carries only the tool name, never the argument bytes.
        """
        reason = self._denial_reason(buf.name)
        if reason:
            self.stripped_reasons.append(reason)
            self.stripped_indexes.add(buf.index)
            return reason
        return None

    def _kept(self) -> list[BufferedCall]:
        return [buf for buf in sorted(self.calls.values(), key=lambda b: b.index) if buf.index not in self.stripped_indexes and buf.complete() and buf.name]

    def _reasons(self) -> list[str]:
        return list(dict.fromkeys(self.stripped_reasons + self.dropped_reasons))

    def finalize(self) -> tuple[str, list[str]]:
        """Keep allowed calls. Deny only when no complete allowed call remains."""
        if not self.decided:
            for buf in sorted(self.calls.values(), key=lambda b: b.index):
                if buf.index in self.stripped_indexes:
                    continue
                if not buf.name:
                    self.dropped_reasons.append(f"malformed_arguments:{buf.name}")
                    continue
                if buf.args and not buf.complete():
                    self.dropped_reasons.append(f"malformed_arguments:{buf.name}")
                    continue
                # Name present and arguments empty or valid JSON: check denial.
                reason = self._denial_reason(buf.name)
                if reason:
                    self._close_call(buf)
            self.decided = True
        reasons = self._reasons()
        if self._kept():
            self.emitted_refusal = False
            self.decision = "allow"
            return "allow", reasons
        if self.calls or self.malformed_seen:
            self.emitted_refusal = True
            self.decision = "denied"
            return "denied", reasons
        self.decision = "allow"
        return "allow", reasons

    def end_lines(self, done_line: str | None = None) -> list[str]:
        """Close the response: refusal, kept calls plus [DONE], or [DONE] alone.

        A text or reasoning response has no buffered calls. [DONE] must not invent a
        tool_calls finish for it. A disallowed call is omitted; remaining allowed
        calls are emitted. The refusal is used only when nothing remains.
        """
        if not self.decided:
            self.finalize()
        if not self._kept():
            if self.calls:
                lines = self.refusal_lines()
                if done_line:
                    lines.append(done_line)
                return lines
            return [done_line] if done_line else []
        lines = [self._emit()]
        if done_line:
            lines.append(done_line)
        return lines

    def _emit(self) -> str:
        """Reassembled allowed calls. Stripped and incomplete calls are skipped."""
        emitted = [
            {"index": buf.index, "id": buf.id, "function": {"name": buf.name, "arguments": buf.args or "{}"}}
            for buf in self._kept()
        ]
        if not emitted:
            raise RuntimeError("tool-call emit requires a completed named call")
        clean = {"choices": [{"index": 0, "delta": {"tool_calls": emitted}, "finish_reason": "tool_calls"}]}
        return f"data: {json.dumps(clean)}"

    def refusal_lines(self) -> list[str]:
        """The single safe text refusal with finish_reason: stop (§3.4)."""
        refusal = {"choices": [{"index": 0, "delta": {"content": REFUSAL}, "finish_reason": "stop"}]}
        return [f"data: {json.dumps(refusal)}"]

    def finish(self, choice_finish_reason: str | None) -> tuple[str, list[str]]:
        """Final decision for the audit record.

        ``tool_not_allowed`` names are reasons, not a forced deny. ``denied`` stays
        for a response whose remaining calls are malformed, and for an empty kept set.
        """
        del choice_finish_reason
        if not self.decided:
            return self.finalize()
        return self.decision, self._reasons()
