"""Payload remediation tests: parser, stripper, idempotency (test plan §Unit)."""

import re

from fleet_gateway.payload_remediation import apply, plan


def _make_system_message(content: str) -> dict:
    return {"role": "system", "content": content}


def test_well_formed_skills_extracts_both() -> None:
    msg = _make_system_message(
        "BLOCKING REQUIREMENT: use only these.\n"
        "<skills>\n"
        "<skill><name>exa-search</name><description>search</description><file>x.py</file></skill>\n"
        "<skill><name>file-edit</name><description>edit</description></skill>\n"
        "</skills>\n"
    )
    planned = plan(
        [msg], None,
        known_tool_registry=["read_file"],
        preamble_locator_pattern="BLOCKING REQUIREMENT:.*?(?=<skills>)",
    )
    skills = [c for c in planned.catalog_items if c.__class__.__name__ == "SkillItem"]
    assert len(skills) == 2
    names = {s.name for s in skills}
    assert names == {"exa-search", "file-edit"}
    assert skills[0].file_path == "x.py" or skills[1].file_path == "x.py"


def test_tags_inside_fences_ignored() -> None:
    msg = _make_system_message(
        "```\n<skills>\n<skill><name>should-not-appear</name></skill>\n</skills>\n```\n"
    )
    planned = plan(
        [msg], None,
        known_tool_registry=[],
        preamble_locator_pattern=None,
    )
    assert len(planned.catalog_items) == 0
    # Content unchanged (no recognized tags outside fences).
    assert planned.messages[0]["content"] == msg["content"]


def test_unclosed_skills_is_parse_failure() -> None:
    msg = _make_system_message(
        "BLOCKING REQUIREMENT: x\n<skills>\n<skill><name>exa-search</name></skill>\n"
    )
    planned = plan(
        [msg], None,
        known_tool_registry=["read_file"],
        preamble_locator_pattern="BLOCKING REQUIREMENT:.*?(?=<skills>)",
    )
    assert "parse_region_failed" in planned.warnings


def test_message_with_no_tags_unchanged() -> None:
    msg = _make_system_message("just a normal user message")
    planned = plan(
        [msg], None,
        known_tool_registry=["read_file"],
        preamble_locator_pattern=None,
    )
    assert planned.messages[0]["content"] == "just a normal user message"
    assert len(planned.catalog_items) == 0


def test_empty_skill_allowlist_removes_all_skills_and_replaces_preamble() -> None:
    msg = _make_system_message(
        "BLOCKING REQUIREMENT: use only these.\n"
        "<skills>\n"
        "<skill><name>exa-search</name><description>search</description></skill>\n"
        "<skill><name>file-edit</name><description>edit</description></skill>\n"
        "</skills>\n"
    )
    planned = plan(
        [msg], None,
        known_tool_registry=["read_file"],
        preamble_locator_pattern="BLOCKING REQUIREMENT:.*?(?=<skills>)",
    )
    result = apply(
        planned,
        skill_allowlist=[],
        tool_allowlist=[],
        tool_is_denied=lambda n, o: False,
        preamble_locator_pattern="BLOCKING REQUIREMENT:.*?(?=<skills>)",
        known_tool_registry=["read_file"],
    )
    content = result.messages[0]["content"]
    # The policy line contains "<skills>" as text, but there must be no
    # actual <skills>...</skills> container.
    assert not re.search(r"<skills>.*?</skills>", content, re.DOTALL)
    assert "Only the skills listed in the remaining <skills> section may be used." in content
    assert any(s["surface"] == "skill_preamble" for s in result.stripped)


def test_partial_allowlist_keeps_allowed_drops_other() -> None:
    msg = _make_system_message(
        "BLOCKING REQUIREMENT: use only these.\n"
        "<skills>\n"
        "<skill><name>exa-search</name><description>search</description></skill>\n"
        "<skill><name>file-edit</name><description>edit</description></skill>\n"
        "</skills>\n"
    )
    planned = plan(
        [msg], None,
        known_tool_registry=["read_file"],
        preamble_locator_pattern="BLOCKING REQUIREMENT:.*?(?=<skills>)",
    )
    result = apply(
        planned,
        skill_allowlist=["exa-search"],
        tool_allowlist=[],
        tool_is_denied=lambda n, o: False,
        preamble_locator_pattern="BLOCKING REQUIREMENT:.*?(?=<skills>)",
        known_tool_registry=["read_file"],
    )
    content = result.messages[0]["content"]
    assert "exa-search" in content
    assert "file-edit" not in content
    assert "<skills>" in content


def test_allowlist_contains_all_skills_leaves_unchanged_no_preamble_replace() -> None:
    msg = _make_system_message(
        "BLOCKING REQUIREMENT: use only these.\n"
        "<skills>\n"
        "<skill><name>exa-search</name><description>search</description></skill>\n"
        "</skills>\n"
    )
    planned = plan(
        [msg], None,
        known_tool_registry=["read_file"],
        preamble_locator_pattern="BLOCKING REQUIREMENT:.*?(?=<skills>)",
    )
    result = apply(
        planned,
        skill_allowlist=["exa-search"],
        tool_allowlist=[],
        tool_is_denied=lambda n, o: False,
        preamble_locator_pattern="BLOCKING REQUIREMENT:.*?(?=<skills>)",
        known_tool_registry=["read_file"],
    )
    content = result.messages[0]["content"]
    assert "exa-search" in content
    assert "Only the skills listed" not in content


def test_exact_skill_match_does_not_fold_case() -> None:
    msg = _make_system_message(
        "<skills>\n<skill><name>Exa-Search</name></skill>\n</skills>\n"
    )
    planned = plan(
        [msg], None,
        known_tool_registry=["read_file"],
        preamble_locator_pattern=None,
    )
    folded = apply(
        planned,
        skill_allowlist=["exa-search"],
        tool_allowlist=[],
        tool_is_denied=lambda n, o: False,
        preamble_locator_pattern=None,
        known_tool_registry=["read_file"],
    )
    assert "Exa-Search" not in folded.messages[0]["content"]

    exact = apply(
        planned,
        skill_allowlist=["Exa-Search"],
        tool_allowlist=[],
        tool_is_denied=lambda n, o: False,
        preamble_locator_pattern=None,
        known_tool_registry=["read_file"],
    )
    assert "Exa-Search" in exact.messages[0]["content"]


def test_empty_tool_allowlist_replaces_instructional_sections() -> None:
    msg = _make_system_message(
        "<notebookInstructions>\n- use read_file\n- use run_in_terminal\n</notebookInstructions>\n"
    )
    planned = plan(
        [msg], None,
        known_tool_registry=["read_file", "run_in_terminal"],
        preamble_locator_pattern=None,
    )
    result = apply(
        planned,
        skill_allowlist=[],
        tool_allowlist=[],
        tool_is_denied=lambda n, o: False,
        preamble_locator_pattern=None,
        known_tool_registry=["read_file", "run_in_terminal"],
    )
    content = result.messages[0]["content"]
    assert content.strip() == "Tool-use instructions omitted by gateway policy."


def test_name_level_redaction_removes_disallowed_bullet() -> None:
    msg = _make_system_message(
        "<notebookInstructions>\n- use read_file\n- use run_in_terminal\n</notebookInstructions>\n"
    )
    planned = plan(
        [msg], None,
        known_tool_registry=["read_file", "run_in_terminal"],
        preamble_locator_pattern=None,
    )
    result = apply(
        planned,
        skill_allowlist=[],
        tool_allowlist=["read_file"],
        tool_is_denied=lambda n, o: False,
        preamble_locator_pattern=None,
        known_tool_registry=["read_file", "run_in_terminal"],
    )
    content = result.messages[0]["content"]
    assert "read_file" in content
    assert "run_in_terminal" not in content


def test_sentence_with_both_allowed_and_disallowed_removed() -> None:
    msg = _make_system_message(
        "<notebookInstructions>\nYou can read_file and run_in_terminal here.\n</notebookInstructions>\n"
    )
    planned = plan(
        [msg], None,
        known_tool_registry=["read_file", "run_in_terminal"],
        preamble_locator_pattern=None,
    )
    result = apply(
        planned,
        skill_allowlist=[],
        tool_allowlist=["read_file"],
        tool_is_denied=lambda n, o: False,
        preamble_locator_pattern=None,
        known_tool_registry=["read_file", "run_in_terminal"],
    )
    content = result.messages[0]["content"]
    assert "read_file" not in content
    assert "run_in_terminal" not in content


def test_read_does_not_match_read_file() -> None:
    msg = _make_system_message(
        "<notebookInstructions>\nread the file\n</notebookInstructions>\n"
    )
    planned = plan(
        [msg], None,
        known_tool_registry=["read_file"],
        preamble_locator_pattern=None,
    )
    result = apply(
        planned,
        skill_allowlist=[],
        tool_allowlist=["read_file"],
        tool_is_denied=lambda n, o: False,
        preamble_locator_pattern=None,
        known_tool_registry=["read_file"],
    )
    content = result.messages[0]["content"]
    assert "read the file" in content


def test_tool_names_outside_instructional_not_redacted() -> None:
    msg = _make_system_message(
        "You can use run_in_terminal anywhere.\n"
    )
    planned = plan(
        [msg], None,
        known_tool_registry=["run_in_terminal"],
        preamble_locator_pattern=None,
    )
    result = apply(
        planned,
        skill_allowlist=[],
        tool_allowlist=[],
        tool_is_denied=lambda n, o: False,
        preamble_locator_pattern=None,
        known_tool_registry=["run_in_terminal"],
    )
    content = result.messages[0]["content"]
    assert "run_in_terminal" in content


def test_tools_array_filters_disallowed() -> None:
    tools = [
        {"function": {"name": "read_file", "description": "read", "parameters": {}}},
        {"function": {"name": "run_in_terminal", "description": "run", "parameters": {}}},
    ]
    msg = _make_system_message("normal message")
    planned = plan(
        [msg], tools,
        known_tool_registry=["read_file", "run_in_terminal"],
        preamble_locator_pattern=None,
    )
    result = apply(
        planned,
        skill_allowlist=[],
        tool_allowlist=["read_file"],
        tool_is_denied=lambda n, o: False,
        preamble_locator_pattern=None,
        known_tool_registry=["read_file", "run_in_terminal"],
    )
    assert result.tools is not None
    assert len(result.tools) == 1
    assert result.tools[0]["function"]["name"] == "read_file"


def test_idempotency() -> None:
    msg = _make_system_message(
        "BLOCKING REQUIREMENT: use only these.\n"
        "<skills>\n"
        "<skill><name>exa-search</name><description>search</description></skill>\n"
        "<skill><name>file-edit</name><description>edit</description></skill>\n"
        "</skills>\n"
    )
    tools = [{"function": {"name": "read_file", "description": "r", "parameters": {}}}]
    planned = plan(
        [msg], tools,
        known_tool_registry=["read_file"],
        preamble_locator_pattern="BLOCKING REQUIREMENT:.*?(?=<skills>)",
    )
    result1 = apply(
        planned,
        skill_allowlist=["exa-search"],
        tool_allowlist=["read_file"],
        tool_is_denied=lambda n, o: False,
        preamble_locator_pattern="BLOCKING REQUIREMENT:.*?(?=<skills>)",
        known_tool_registry=["read_file"],
    )
    planned2 = plan(
        [dict(result1.messages[0])], None,
        known_tool_registry=["read_file"],
        preamble_locator_pattern="BLOCKING REQUIREMENT:.*?(?=<skills>)",
    )
    result2 = apply(
        planned2,
        skill_allowlist=["exa-search"],
        tool_allowlist=["read_file"],
        tool_is_denied=lambda n, o: False,
        preamble_locator_pattern="BLOCKING REQUIREMENT:.*?(?=<skills>)",
        known_tool_registry=["read_file"],
    )
    assert result1.messages[0]["content"] == result2.messages[0]["content"]


def test_fenced_skills_block_is_not_stripped() -> None:
    msg = _make_system_message(
        "```\n<skills>\n<skill><name>exa-search</name></skill>\n</skills>\n```\n"
    )
    planned = plan([msg], None, known_tool_registry=[], preamble_locator_pattern=None)
    result = apply(
        planned,
        skill_allowlist=[],
        tool_allowlist=[],
        tool_is_denied=lambda n, o: False,
        preamble_locator_pattern=None,
        known_tool_registry=[],
    )
    # Tags inside fences are not parseable regions, so nothing is removed.
    assert result.messages[0]["content"] == msg["content"]
    assert result.stripped == []


def test_instruction_block_is_replaced_on_the_normal_path() -> None:
    msg = _make_system_message("<instruction>\nfollow the plan\n</instruction>\n")
    planned = plan([msg], None, known_tool_registry=[], preamble_locator_pattern=None)
    result = apply(
        planned,
        skill_allowlist=[],
        tool_allowlist=[],
        tool_is_denied=lambda n, o: False,
        preamble_locator_pattern=None,
        known_tool_registry=[],
    )
    content = result.messages[0]["content"]
    assert "<instruction>" not in content
    assert content == "Tool-use instructions omitted by gateway policy.\n"
    assert any(s["surface"] == "instruction" for s in result.stripped)


def test_allowlisted_name_denied_by_callback_is_removed_from_block() -> None:
    msg = _make_system_message(
        "<toolUseInstructions>\n- use read_file\n- use grep_search\n</toolUseInstructions>\n"
    )
    planned = plan([msg], None, known_tool_registry=["read_file", "grep_search"], preamble_locator_pattern=None)
    result = apply(
        planned,
        skill_allowlist=[],
        tool_allowlist=["read_file", "grep_search"],
        tool_is_denied=lambda n, o: o == "read_file",
        preamble_locator_pattern=None,
        known_tool_registry=["read_file", "grep_search"],
    )
    content = result.messages[0]["content"]
    assert "read_file" not in content
    assert "grep_search" in content
