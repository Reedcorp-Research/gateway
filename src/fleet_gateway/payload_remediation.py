"""Payload remediation: parse, plan, and apply allow-list stripping.

Implements docs/virtus-ide-tool-gateway-payload-remediation-technical-specification.md.

The module exposes two pure functions, ``plan`` and ``apply``.  ``plan`` parses
messages and builds catalog items; it does not strip.  ``apply`` strips using a
pre-loaded policy; it does not touch the database.  The caller upserts catalog
items between the two calls.

No I/O is performed in either function.
"""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from dataclasses import dataclass, field
from typing import Any, Callable

from .identity import AliasRegistry, canonical_tool_id, known_schema_hash

# ---------------------------------------------------------------------------
# Recognized tag openers (case-sensitive, per the technical specification).
# ---------------------------------------------------------------------------

_TAG_OPENERS = (
    "<skills>",
    "<skill>",
    "<name>",
    "<description>",
    "<file>",
    "<instruction>",
    "<toolUseInstructions>",
    "<editFileInstructions>",
    "<notebookInstructions>",
)

_CLOSE_TAGS = {
    "skills": "</skills>",
    "skill": "</skill>",
    "name": "</name>",
    "description": "</description>",
    "file": "</file>",
    "toolUseInstructions": "</toolUseInstructions>",
    "editFileInstructions": "</editFileInstructions>",
    "notebookInstructions": "</notebookInstructions>",
    "instruction": "</instruction>",
}

_INSTRUCTIONAL_SECTIONS = ("toolUseInstructions", "editFileInstructions", "notebookInstructions")

# A fenced code block fence: a line whose first non-space characters are three
# or more backticks or three or more tildes.
_FENCE_RE = re.compile(r"^[ \t]*(?:`{3,}|~{3,})")

_WORD_RE = re.compile(r"\b[A-Za-z0-9_-]+\b")

_POLICY_LINE_SKILLS = "Only the skills listed in the remaining <skills> section may be used."
_POLICY_LINE_INSTRUCTIONAL = "Tool-use instructions omitted by gateway policy."


@dataclass
class SkillItem:
    """A skill seen during parsing, before stripping."""

    name: str
    name_norm: str
    description: str | None
    file_path: str | None
    sample_block: str


@dataclass
class ToolItem:
    """A tool seen during parsing, before stripping."""

    name: str
    name_norm: str
    description: str | None
    schema_hash: str
    origin: str  # tools_array | instructional | skill_embedded


@dataclass
class Plan:
    """The result of ``plan``: parsed regions and catalog items, before strip.

    ``messages`` holds the parsed (but not stripped) message views.
    ``original_tools`` carries the input tools array so ``apply`` can filter it.
    """

    messages: list[dict[str, Any]]
    original_tools: list[dict[str, Any]] | None
    catalog_items: list[SkillItem | ToolItem] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


@dataclass
class RemediationResult:
    """The result of ``apply``: stripped messages and tools."""

    messages: list[dict[str, Any]]
    tools: list[dict[str, Any]] | None
    stripped: list[dict[str, str]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    bytes_removed: dict[str, int] = field(default_factory=lambda: {"skills": 0, "tools": 0, "mcp": 0})


# ---------------------------------------------------------------------------
# Normalization helpers
# ---------------------------------------------------------------------------


def _normalize(s: str) -> str:
    """Unicode NFC, trim, lower-case."""
    return unicodedata.normalize("NFC", s).strip().lower()


def _schema_hash(params: Any) -> str:
    """SHA-256 of canonical JSON; empty string when not serializable."""
    try:
        canonical = json.dumps(params, sort_keys=True, separators=(",", ":")).encode()
    except (TypeError, ValueError):
        return ""
    return hashlib.sha256(canonical).hexdigest()


# ---------------------------------------------------------------------------
# Fence handling
# ---------------------------------------------------------------------------


def _strip_fenced_regions(content: str) -> tuple[str, list[tuple[int, int]]]:
    """Return content with fenced regions replaced by spaces, plus character-offset spans.

    Fences are not parseable regions; tags inside them are ignored.  Blank lines keep the
    result the same length as the original so the spans stay valid character offsets, which
    is what ``apply`` needs because it searches the original string.
    """
    lines = content.split("\n")
    in_fence = False
    fence_char = ""
    spans: list[tuple[int, int]] = []
    out_lines: list[str] = []
    line_offset = 0
    start_off = 0
    for line in lines:
        if not in_fence:
            match = _FENCE_RE.match(line)
            if match:
                in_fence = True
                fence_char = match.group(0).lstrip(" \t")[:1]
                start_off = line_offset
                out_lines.append(" " * len(line))
            else:
                out_lines.append(line)
        else:
            out_lines.append(" " * len(line))
            if line.lstrip(" \t").startswith(fence_char * 3):
                spans.append((start_off, line_offset + len(line)))
                in_fence = False
        line_offset += len(line) + 1
    if in_fence:
        spans.append((start_off, len(content)))
    return "\n".join(out_lines), spans


# ---------------------------------------------------------------------------
# Tag finding
# ---------------------------------------------------------------------------


def _find_tag(content: str, start: int) -> tuple[str, int, int] | None:
    """Find the next recognized tag opener at or after ``start``.

    Returns (tag_name, opener_start, opener_end) or None.  ``tag_name`` is the
    canonical name (e.g. ``skills``, ``instruction``).
    """
    best: tuple[int, str, int, int] | None = None  # (pos, name, start, end)

    for opener in _TAG_OPENERS:
        pos = content.find(opener, start)
        if pos == -1:
            continue
        end = pos + len(opener)
        name = opener.lstrip("<").rstrip(">")
        if " " in name:
            name = name.split()[0]
        if best is None or pos < best[0]:
            best = (pos, name, pos, end)

    if best is None:
        return None
    return best[1], best[2], best[3]


def _find_close(content: str, close_tag: str, start: int) -> int:
    """Find the next ``close_tag`` at or after ``start``.  Returns -1 if not found."""
    return content.find(close_tag, start)


# ---------------------------------------------------------------------------
# Preamble locator
# ---------------------------------------------------------------------------


def _locate_preamble(content: str, pattern: str | None) -> tuple[str, int, int] | None:
    """Locate the skill-loading preamble in ``content``.

    Returns (preamble_text, preamble_start, preamble_end) where preamble_end is
    the index immediately before the opening ``<skills>`` tag.  Returns None if
    the pattern does not compile, does not match, or there is no <skills> tag.
    """
    if pattern is None:
        return None

    try:
        regex = re.compile(pattern, re.DOTALL)
    except re.error:
        return None

    skills_pos = content.find("<skills>")
    if skills_pos == -1:
        return None

    # Search up to and including the <skills> tag so the lookahead in the
    # pattern can match. The match itself ends right before <skills>.
    search_region = content[: skills_pos + len("<skills>")]
    m = regex.search(search_region)
    if m is None:
        return None

    # The match must end immediately before the opening <skills> tag.
    if m.end() != skills_pos:
        return None

    return m.group(0), m.start(), m.end()


# ---------------------------------------------------------------------------
# Region parsing
# ---------------------------------------------------------------------------


def _parse_skills_region(content: str, opener_start: int, opener_end: int, warnings: list[str]) -> tuple[list[SkillItem], int, int, int]:
    """Parse a <skills> region starting at ``opener_end``.

    Returns (skills, region_start, region_end, next_search_pos).
    region_start is the index of the '<' of <skills>.  region_end is the index
    after '</skills>'.  next_search_pos is where to continue scanning.
    """
    region_start = opener_start  # the '<' position of <skills>
    close_pos = _find_close(content, "</skills>", opener_end)
    if close_pos == -1:
        # Unclosed <skills>: parse failure, delete through end of content.
        warnings.append("parse_region_failed")
        return [], region_start, len(content), len(content)

    # If there is another <skills> opener between this opener and the closer,
    # this is a false match (e.g. the policy line text "remaining <skills>").
    # Skip it.
    if content.find("<skills>", opener_end, close_pos) != -1:
        return [], opener_start, close_pos + len("</skills>"), close_pos + len("</skills>")

    close_end = close_pos + len("</skills>")
    inner = content[opener_end:close_pos]

    skills: list[SkillItem] = []
    pos = 0
    while pos < len(inner):
        skill_opener = inner.find("<skill>", pos)
        if skill_opener == -1:
            break
        skill_close = _find_close(inner, "</skill>", skill_opener + len("<skill>"))
        if skill_close == -1:
            # Unclosed <skill> inside <skills>: parse failure of outer region.
            warnings.append("parse_region_failed")
            return [], region_start, len(content), len(content)
        skill_block = inner[skill_opener : skill_close + len("</skill>")]
        name = _extract_tag_content(skill_block, "name")
        description = _extract_tag_content(skill_block, "description")
        file_path = _extract_tag_content(skill_block, "file")
        if name is not None:
            skills.append(
                SkillItem(
                    name=name,
                    name_norm=_normalize(name),
                    description=description,
                    file_path=file_path,
                    sample_block=skill_block,
                )
            )
        pos = skill_close + len("</skill>")

    return skills, region_start, close_end, close_end


def _extract_tag_content(block: str, tag: str) -> str | None:
    """Extract the text content of a single tag from a block."""
    opener = f"<{tag}>"
    closer = f"</{tag}>"
    start = block.find(opener)
    if start == -1:
        return None
    start += len(opener)
    end = block.find(closer, start)
    if end == -1:
        return None
    return block[start:end]


def _parse_instruction_region(content: str, opener_start: int, opener_end: int, warnings: list[str]) -> tuple[int, int, int]:
    """Parse an <instruction> region.

    Returns (region_start, region_end, next_search_pos).
    """
    region_start = opener_start  # the '<' of <instruction
    close_pos = _find_close(content, "</instruction>", opener_end)
    if close_pos == -1:
        warnings.append("parse_region_failed")
        return region_start, len(content), len(content)
    close_end = close_pos + len("</instruction>")
    return region_start, close_end, close_end


def _parse_instructional_section(content: str, tag_name: str, opener_start: int, opener_end: int, warnings: list[str]) -> tuple[int, int, int]:
    """Parse <toolUseInstructions>, <editFileInstructions>, or <notebookInstructions>.

    Returns (region_start, region_end, next_search_pos).
    """
    region_start = opener_start
    close_tag = f"</{tag_name}>"
    close_pos = _find_close(content, close_tag, opener_end)
    if close_pos == -1:
        warnings.append("parse_region_failed")
        return region_start, len(content), len(content)
    close_end = close_pos + len(close_tag)
    return region_start, close_end, close_end


# ---------------------------------------------------------------------------
# Tool-name extraction
# ---------------------------------------------------------------------------


def _extract_tool_names(
    text: str,
    known_tool_registry: list[str],
) -> list[str]:
    """Extract concrete tool names from text.

    Names are whole-word matches against the known-tool registry.
    """
    registry_ids = {canonical_tool_id(n) for n in known_tool_registry}
    found: set[str] = set()
    for m in _WORD_RE.finditer(text):
        word = m.group(0)
        if canonical_tool_id(word) in registry_ids:
            found.add(word)
    return sorted(found)


# ---------------------------------------------------------------------------
# plan
# ---------------------------------------------------------------------------


def plan(
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]] | None,
    known_tool_registry: list[str],
    preamble_locator_pattern: str | None,
) -> Plan:
    """Parse messages and build catalog items, before stripping.

    Does not perform I/O.  Does not strip.  Returns a Plan that the caller can
    use to upsert catalog items and then call ``apply``.
    """
    catalog_items: list[SkillItem | ToolItem] = []
    warnings: list[str] = []
    out_messages: list[dict[str, Any]] = []

    for msg in messages:
        new_msg = dict(msg)
        content = msg.get("content")
        role = msg.get("role")

        # Determine if this message qualifies for processing.
        qualifies = False
        if role == "system" and isinstance(content, str):
            qualifies = True
        elif isinstance(content, str):
            for opener in _TAG_OPENERS:
                if opener in content:
                    qualifies = True
                    break
        elif isinstance(content, list):
            for part in content:
                if isinstance(part, str):
                    for opener in _TAG_OPENERS:
                        if opener in part:
                            qualifies = True
                            break
                elif isinstance(part, dict) and part.get("type") == "text":
                    text = part.get("text", "")
                    if isinstance(text, str):
                        for opener in _TAG_OPENERS:
                            if opener in text:
                                qualifies = True
                                break
        if not qualifies:
            out_messages.append(new_msg)
            continue

        # Process string content.
        if isinstance(content, str):
            new_content, msg_warnings, msg_catalog = _process_string_content(
                content,
                known_tool_registry,
                preamble_locator_pattern,
            )
            warnings.extend(msg_warnings)
            catalog_items.extend(msg_catalog)
            new_msg["content"] = new_content
        elif isinstance(content, list):
            new_content = []
            for part in content:
                if isinstance(part, str):
                    new_part, pw, pc = _process_string_content(part, known_tool_registry, preamble_locator_pattern)
                    warnings.extend(pw)
                    catalog_items.extend(pc)
                    new_content.append(new_part)
                elif isinstance(part, dict) and part.get("type") == "text":
                    text = part.get("text", "")
                    if isinstance(text, str):
                        new_text, pw, pc = _process_string_content(text, known_tool_registry, preamble_locator_pattern)
                        warnings.extend(pw)
                        catalog_items.extend(pc)
                        new_part = dict(part)
                        new_part["text"] = new_text
                        new_content.append(new_part)
                    else:
                        new_content.append(part)
                else:
                    new_content.append(part)
            new_msg["content"] = new_content
        else:
            # Non-string, non-list content: leave unchanged, not a parse failure.
            pass

        out_messages.append(new_msg)

    # Also parse the tools array if present.
    if tools is not None:
        for tool in tools:
            func = tool.get("function") or {}
            name = func.get("name") or tool.get("name") or ""
            if not name:
                continue
            description = func.get("description")
            parameters = func.get("parameters")
            if parameters is None:
                parameters = tool.get("parameters")
            schema_hash = known_schema_hash(parameters)
            catalog_items.append(
                ToolItem(
                    name=name,
                    name_norm=canonical_tool_id(name),
                    description=description,
                    schema_hash=schema_hash,
                    origin="tools_array",
                )
            )

    return Plan(
        messages=out_messages,
        original_tools=tools,
        catalog_items=catalog_items,
        warnings=warnings,
    )


def _process_string_content(
    content: str,
    known_tool_registry: list[str],
    preamble_locator_pattern: str | None,
) -> tuple[str, list[str], list[SkillItem | ToolItem]]:
    """Process a single content string.

    Returns (processed_content, warnings, catalog_items).

    This function parses regions but does NOT strip based on allow-lists.
    Stripping happens in ``apply``.  It does extract catalog items and detect
    parse failures.
    """
    warnings: list[str] = []
    catalog_items: list[SkillItem | ToolItem] = []

    # Handle fenced code blocks: tags inside fences are ignored.
    content_no_fences, fence_spans = _strip_fenced_regions(content)

    # Locate the preamble (only up to the first <skills> tag).
    if "<skills>" in content_no_fences and _locate_preamble(content_no_fences, preamble_locator_pattern) is None:
        warnings.append("preamble_locator_miss")

    # Parse regions.
    regions: list[tuple[int, int, str, list[SkillItem]]] = []  # (start, end, type, skills)
    i = 0
    while i < len(content_no_fences):
        found = _find_tag(content_no_fences, i)
        if found is None:
            break
        tag_name, tag_start, tag_end = found

        # Skip if inside a fence (fenced regions are replaced with spaces, so
        # any tag found inside them is already neutralized).
        inside_fence = False
        for fs, fe in fence_spans:
            if tag_start >= fs and tag_start <= fe:
                inside_fence = True
                break
        if inside_fence:
            i = tag_end
            continue

        if tag_name == "skills":
            skills, region_start, region_end, next_pos = _parse_skills_region(content_no_fences, tag_start, tag_end, warnings)
            for skill in skills:
                catalog_items.append(skill)
            regions.append((region_start, region_end, "skills", skills))
            i = next_pos
        elif tag_name == "instruction":
            region_start, region_end, next_pos = _parse_instruction_region(content_no_fences, tag_start, tag_end, warnings)
            regions.append((region_start, region_end, "instruction", []))
            i = next_pos
        elif tag_name in _INSTRUCTIONAL_SECTIONS:
            region_start, region_end, next_pos = _parse_instructional_section(content_no_fences, tag_name, tag_start, tag_end, warnings)
            # Extract tool names from the block.
            block = content_no_fences[region_start:region_end]
            tool_names = _extract_tool_names(block, known_tool_registry)
            for tname in tool_names:
                catalog_items.append(
                    ToolItem(
                        name=tname,
                        name_norm=canonical_tool_id(tname),
                        description=None,
                        schema_hash="",
                        origin="instructional",
                    )
                )
            regions.append((region_start, region_end, tag_name, []))
            i = next_pos
        else:
            # <skill>, <name>, <description>, <file> outside a <skills> region:
            # treat as ordinary prose.
            i = tag_end

    # Return the content unchanged; apply() will do the stripping.  The parsed
    # regions are encoded in the warnings and catalog items.
    return content, warnings, catalog_items


_FAIL_TAGS = ("skills", "toolUseInstructions", "editFileInstructions", "notebookInstructions", "instruction")
_FAIL_LINE = "Tool-use instructions omitted by gateway policy."


def fail_closed_reduce(messages: list[dict[str, Any]] | None, tools: list[dict[str, Any]] | None) -> RemediationResult:
    """Strip recognized instruction spans without calling plan. tools=None means do not send tools."""
    stripped: list[dict[str, str]] = []
    out: list[dict[str, Any]] = []
    for msg in messages or []:
        if not isinstance(msg, dict):
            continue
        content = msg.get("content")
        role = msg.get("role")
        text = content if isinstance(content, str) else ""
        interesting = role == "system" or any(f"<{tag}" in text for tag in _FAIL_TAGS)
        if not interesting or not text:
            out.append(dict(msg))
            continue
        new = text
        for tag in _FAIL_TAGS:
            pattern = re.compile(rf"<{tag}\b[^>]*>.*?</{tag}>", re.DOTALL | re.IGNORECASE)
            while True:
                match = pattern.search(new)
                if match is None:
                    open_only = re.search(rf"<{tag}\b[^>]*>", new, re.IGNORECASE)
                    if open_only is None:
                        break
                    stripped.append({"surface": tag, "name": "", "reason": "error"})
                    new = new[: open_only.start()] + _FAIL_LINE + new[open_only.end() :]
                    break
                stripped.append({"surface": tag, "name": "", "reason": "error"})
                new = new[: match.start()] + _FAIL_LINE + new[match.end() :]
        copied = dict(msg)
        copied["content"] = new
        out.append(copied)
    return RemediationResult(messages=out, tools=None, stripped=stripped, warnings=["strip_pass_failed"])


# ---------------------------------------------------------------------------
# apply
# ---------------------------------------------------------------------------


def apply(
    plan: Plan,
    skill_allowlist: list[str],
    tool_allowlist: list[str],
    tool_is_denied: Callable[[str, str], bool],
    skill_hard_deny: set[str] | None = None,
    preamble_locator_pattern: str | None = None,
    known_tool_registry: list[str] | None = None,
    registry: AliasRegistry | None = None,
) -> RemediationResult:
    """Apply allow-list stripping to a Plan.

    Does not perform I/O.  Does not upsert catalog items.  Returns a
    RemediationResult with stripped messages and tools.

    ``known_tool_registry`` is needed to extract concrete tool names from
    instructional sections so that the keep/strip decision can be made.

    ``skill_hard_deny`` is the global hard-deny skill set; matching names are
    dropped even when present on the model skill allowlist. Skill identifiers are
    not subject to hard-deny, so the chat path passes None.
    """
    from .identity import allowed_ids

    # Marker matching is the exact NAME from the grammar, so the skill allowlist is
    # compared as written and both paths accept or remove the same spelling.
    skill_allowed = set(skill_allowlist)
    skill_denied = set(skill_hard_deny or set())
    tool_allowed = allowed_ids(tool_allowlist, registry)
    known_registry = known_tool_registry or []

    result_messages: list[dict[str, Any]] = []
    stripped: list[dict[str, str]] = []
    warnings: list[str] = list(plan.warnings)
    bytes_removed = {"skills": 0, "tools": 0, "mcp": 0}

    for msg in plan.messages:
        new_msg = dict(msg)
        content = msg.get("content")
        if isinstance(content, str):
            new_content, msg_stripped, msg_bytes = _strip_string_content(
                content,
                skill_allowed,
                skill_denied,
                tool_allowed,
                tool_is_denied,
                preamble_locator_pattern,
                known_registry,
                registry,
            )
            stripped.extend(msg_stripped)
            for k, v in msg_bytes.items():
                bytes_removed[k] += v
            new_msg["content"] = new_content
        elif isinstance(content, list):
            new_content = []
            for part in content:
                if isinstance(part, str):
                    new_part, pstripped, pbytes = _strip_string_content(
                        part,
                        skill_allowed,
                        skill_denied,
                        tool_allowed,
                        tool_is_denied,
                        preamble_locator_pattern,
                        known_registry,
                        registry,
                    )
                    stripped.extend(pstripped)
                    for k, v in pbytes.items():
                        bytes_removed[k] += v
                    new_content.append(new_part)
                elif isinstance(part, dict) and part.get("type") == "text":
                    text = part.get("text", "")
                    if isinstance(text, str):
                        new_text, pstripped, pbytes = _strip_string_content(
                            text,
                            skill_allowed,
                            skill_denied,
                            tool_allowed,
                            tool_is_denied,
                            preamble_locator_pattern,
                            known_registry,
                            registry,
                        )
                        stripped.extend(pstripped)
                        for k, v in pbytes.items():
                            bytes_removed[k] += v
                        new_part = dict(part)
                        new_part["text"] = new_text
                        new_content.append(new_part)
                    else:
                        new_content.append(part)
                else:
                    new_content.append(part)
            new_msg["content"] = new_content
        result_messages.append(new_msg)

    # Filter the tools array if present.
    result_tools: list[dict[str, Any]] | None = None
    if plan.original_tools is not None:
        result_tools = []
        for tool in plan.original_tools:
            func = tool.get("function") or {}
            name = func.get("name") or tool.get("name") or ""
            if not name:
                continue
            name_norm = canonical_tool_id(name, registry)
            if name_norm not in tool_allowed:
                stripped.append({"surface": "tools_array", "name": name, "reason": "allow-list"})
                bytes_removed["tools"] += 1
                if name_norm.startswith("mcp_") or name.startswith("mcp_"):
                    bytes_removed["mcp"] += len(name)
                continue
            if tool_is_denied(name_norm, name):
                stripped.append({"surface": "tools_array", "name": name, "reason": "allow-list"})
                bytes_removed["tools"] += 1
                if name_norm.startswith("mcp_") or name.startswith("mcp_"):
                    bytes_removed["mcp"] += len(name)
                continue
            result_tools.append(tool)

    return RemediationResult(
        messages=result_messages,
        tools=result_tools,
        stripped=stripped,
        warnings=warnings,
        bytes_removed=bytes_removed,
    )


def _strip_string_content(
    content: str,
    skill_allowed: set[str],
    skill_denied: set[str],
    tool_allowed: set[str],
    tool_is_denied: Callable[[str, str], bool],
    preamble_locator_pattern: str | None,
    known_tool_registry: list[str],
    registry: AliasRegistry | None = None,
) -> tuple[str, list[dict[str, str]], dict[str, int]]:
    """Strip a single content string based on allow-lists.

    Returns (stripped_content, stripped_items, bytes_removed).
    """
    stripped: list[dict[str, str]] = []
    bytes_removed = {"skills": 0, "tools": 0, "mcp": 0}

    # Parse regions again (apply re-parses since plan only captured catalog items).
    _, fence_spans = _strip_fenced_regions(content)

    # Locate preamble (only up to the first <skills> tag).
    preamble = _locate_preamble(content, preamble_locator_pattern)
    preamble_span: tuple[int, int] | None = None
    if preamble is not None:
        preamble_span = (preamble[1], preamble[2])

    # Parse regions in order.
    regions: list[tuple[int, int, str, list[SkillItem]]] = []
    i = 0
    while i < len(content):
        found = _find_tag(content, i)
        if found is None:
            break
        tag_name, tag_start, tag_end = found

        # Skip if inside a fence.
        inside_fence = False
        for fs, fe in fence_spans:
            if tag_start >= fs and tag_start <= fe:
                inside_fence = True
                break
        if inside_fence:
            i = tag_end
            continue

        if tag_name == "skills":
            skills, region_start, region_end, next_pos = _parse_skills_region(content, tag_start, tag_end, warnings := [])
            regions.append((region_start, region_end, "skills", skills))
            i = next_pos
        elif tag_name == "instruction":
            region_start, region_end, next_pos = _parse_instruction_region(content, tag_start, tag_end, warnings := [])
            regions.append((region_start, region_end, "instruction", []))
            i = next_pos
        elif tag_name in _INSTRUCTIONAL_SECTIONS:
            region_start, region_end, next_pos = _parse_instructional_section(content, tag_name, tag_start, tag_end, warnings := [])
            regions.append((region_start, region_end, tag_name, []))
            i = next_pos
        else:
            i = tag_end

    # Build replacement operations: (start, end, replacement_text).
    replacements: list[tuple[int, int, str]] = []

    # Process skills regions.
    skills_removed = False
    for region_start, region_end, rtype, skills in regions:
        if rtype != "skills":
            continue
        kept = [s for s in skills if s.name in skill_allowed and s.name not in skill_denied]
        if not kept and skills:
            # No skills remain: remove the entire <skills> container.
            replacements.append((region_start, region_end, ""))
            stripped.append({"surface": "skills", "name": "", "reason": "allow-list"})
            bytes_removed["skills"] += region_end - region_start
            skills_removed = True
        else:
            # Remove individual disallowed <skill> blocks, keep the container.
            for skill in skills:
                if skill.name in skill_allowed and skill.name not in skill_denied:
                    continue
                skills_removed = True
                stripped.append({"surface": "skill", "name": skill.name, "reason": "allow-list"})
                bytes_removed["skills"] += len(skill.sample_block)
                # Remove the skill block plus any trailing newline.
                # Find the skill block span in the original content.
                block_start = content.find(skill.sample_block, region_start, region_end)
                if block_start == -1:
                    continue
                block_end = block_start + len(skill.sample_block)
                after = block_end
                if after < len(content) and content[after] == "\n":
                    after += 1
                replacements.append((block_start, after, ""))

    # Handle preamble replacement.
    if skills_removed and preamble_span is not None:
        preamble_start, preamble_end = preamble_span
        replacements.append((preamble_start, preamble_end, _POLICY_LINE_SKILLS + "\n"))
        stripped.append({"surface": "skill_preamble", "name": "", "reason": "allow-list"})
        bytes_removed["skills"] += preamble_end - preamble_start

    # Process instructional sections and instruction blocks.
    for region_start, region_end, rtype, _skills in regions:
        if rtype == "instruction":
            block = content[region_start:region_end]
            after = region_end
            if after < len(content) and content[after] == "\n":
                after += 1
            replacements.append((region_start, after, _POLICY_LINE_INSTRUCTIONAL + "\n"))
            stripped.append({"surface": "instruction", "name": "", "reason": "allow-list"})
            bytes_removed["tools"] += region_end - region_start
        elif rtype in _INSTRUCTIONAL_SECTIONS:
            block = content[region_start:region_end]
            if not tool_allowed:
                # Empty tool allow-list: replace entire block with policy line.
                after = region_end
                if after < len(content) and content[after] == "\n":
                    after += 1
                replacements.append((region_start, after, _POLICY_LINE_INSTRUCTIONAL + "\n"))
                stripped.append({"surface": "tool_section", "name": rtype, "reason": "allow-list"})
                bytes_removed["tools"] += region_end - region_start
            else:
                # Name-level redaction inside the block.
                new_block, block_stripped, block_bytes = _redact_instructional_block(block, tool_allowed, tool_is_denied, known_tool_registry, registry)
                stripped.extend(block_stripped)
                for k, v in block_bytes.items():
                    bytes_removed[k] += v
                if new_block != block:
                    after = region_end
                    if after < len(content) and content[after] == "\n":
                        after += 1
                    replacements.append((region_start, after, new_block))

    # Apply replacements in reverse order to preserve positions.
    result = content
    for start, end, replacement in sorted(replacements, key=lambda x: x[0], reverse=True):
        result = result[:start] + replacement + result[end:]

    return result, stripped, bytes_removed


def _word_denied(
    word: str,
    tool_allowed: set[str],
    tool_is_denied: Callable[[str, str], bool],
    known_tool_registry: list[str],
    registry: AliasRegistry | None,
) -> bool:
    """A registry word is removed when absent from the allow-list or the callback denies it."""
    cid = canonical_tool_id(word, registry)
    known = {canonical_tool_id(n, registry) for n in known_tool_registry}
    return cid in known and (cid not in tool_allowed or tool_is_denied(cid, word))


def _redact_instructional_block(
    block: str,
    tool_allowed: set[str],
    tool_is_denied: Callable[[str, str], bool],
    known_tool_registry: list[str],
    registry: AliasRegistry | None = None,
) -> tuple[str, list[dict[str, str]], dict[str, int]]:
    """Name-level redaction inside an instructional block.

    Split interior on newlines.  Remove bullet lines or sentences containing
    disallowed registry names.  If nothing remains, replace with policy line.
    """
    stripped: list[dict[str, str]] = []
    bytes_removed = {"skills": 0, "tools": 0, "mcp": 0}

    # Extract the inner content between the opening and closing tags.
    # Find the first ">" after the opening tag.
    open_gt = block.find(">")
    if open_gt == -1:
        return block, stripped, bytes_removed
    inner_start = open_gt + 1
    close_tag = None
    # Determine the closing tag from the block.
    for tag_name in _INSTRUCTIONAL_SECTIONS:
        ct = f"</{tag_name}>"
        if ct in block:
            close_tag = ct
            break
    if close_tag is None:
        return block, stripped, bytes_removed
    close_pos = block.find(close_tag)
    if close_pos == -1:
        return block, stripped, bytes_removed

    inner = block[inner_start:close_pos]
    lines = inner.split("\n")
    new_lines: list[str] = []

    for line in lines:
        is_bullet = bool(re.match(r"^[ \t]*(?:[-*]|\d+\.)[ \t]+", line))
        if is_bullet:
            # Check if the bullet line contains a disallowed registry name.
            disallowed = False
            for m in _WORD_RE.finditer(line):
                word = m.group(0)
                if _word_denied(word, tool_allowed, tool_is_denied, known_tool_registry, registry):
                    disallowed = True
                    break
            if disallowed:
                stripped.append({"surface": "tool_section", "name": "", "reason": "allow-list"})
                bytes_removed["tools"] += len(line)
                for m in _WORD_RE.finditer(line):
                    word = m.group(0)
                    if _word_denied(word, tool_allowed, tool_is_denied, known_tool_registry, registry):
                        cid = canonical_tool_id(word, registry)
                        if cid.startswith("mcp_") or word.startswith("mcp_"):
                            bytes_removed["mcp"] += len(word)
                continue
            new_lines.append(line)
        else:
            # Split into sentences on . ! ? followed by space or end of line.
            parts = _split_sentences(line)
            kept_parts: list[str] = []
            for part, terminator in parts:
                disallowed = False
                for m in _WORD_RE.finditer(part):
                    word = m.group(0)
                    if _word_denied(word, tool_allowed, tool_is_denied, known_tool_registry, registry):
                        disallowed = True
                        break
                if disallowed:
                    stripped.append({"surface": "tool_section", "name": "", "reason": "allow-list"})
                    bytes_removed["tools"] += len(part) + len(terminator)
                    for m in _WORD_RE.finditer(part):
                        word = m.group(0)
                        if _word_denied(word, tool_allowed, tool_is_denied, known_tool_registry, registry):
                            cid = canonical_tool_id(word, registry)
                            if cid.startswith("mcp_") or word.startswith("mcp_"):
                                bytes_removed["mcp"] += len(word)
                    continue
                kept_parts.append(part + terminator)
            if kept_parts:
                new_lines.append(" ".join(kept_parts))
            # else: line becomes empty, delete it.

    if not new_lines or all(not ln.strip() for ln in new_lines):
        # Block is empty after redaction: replace with policy line.
        new_inner = _POLICY_LINE_INSTRUCTIONAL
    else:
        new_inner = "\n".join(new_lines)

    # Reconstruct the block.
    tag_open = block[: open_gt + 1]
    tag_close = close_tag
    new_block = tag_open + new_inner + tag_close

    return new_block, stripped, bytes_removed


def _split_sentences(line: str) -> list[tuple[str, str]]:
    """Split a line into (sentence, terminator) pairs.

    A sentence ends at . ! or ? only when that character is followed by a
    space or is at the end of the line.
    """
    if not line:
        return []
    parts: list[tuple[str, str]] = []
    start = 0
    i = 0
    while i < len(line):
        ch = line[i]
        if ch in ".!?":
            if i + 1 >= len(line) or line[i + 1] == " ":
                parts.append((line[start : i + 1], ch))
                start = i + 2 if i + 1 < len(line) and line[i + 1] == " " else i + 1
                i = start
                continue
        i += 1
    if start < len(line):
        parts.append((line[start:], ""))
    return parts
