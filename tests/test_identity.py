"""Canonical tool identity: spelling, missing schema, and allow-list match."""

from fleet_gateway.identity import AliasRegistry, bare_id, canonical_tool_id, known_schema_hash, prefix_variant
from fleet_gateway.toolfilter import filter_tools


class _Loaded:
    def __init__(self, tools, registry=None):
        self.tools = tools
        self.registry = registry
        self.hard_deny_names = []
        self.hard_deny_prefixes = []

    def effective(self, spec, now, restarted_at):
        return self

    def tool_is_denied(self, spec, name, registry=None):
        return False


def test_canonical_folds_case_and_separators():
    assert bare_id("mcp_pylance_mcp_s_pylanceAnalyze") == bare_id("mcp-pylance-mcp-s-pylance-analyze")


def test_missing_parameters_are_not_a_hash():
    assert known_schema_hash(None) == ""
    assert known_schema_hash({"type": "object"}) != ""


def test_prefix_variant_requires_same_function_token():
    assert prefix_variant("mcp.context7.query.docs", "mcp.context72.query.docs")
    assert not prefix_variant("mcp.pylance.analyze", "mcp.pylance.lsp")


def test_filter_keeps_spelling_variant_without_renaming():
    loaded = _Loaded(["read_file"])
    tools = [{"type": "function", "function": {"name": "ReadFile", "parameters": {"type": "object"}}}]
    kept, reasons = filter_tools(loaded, None, tools, None, None)
    assert reasons == []
    assert kept[0]["function"]["name"] == "ReadFile"


def test_learned_alias_matches_allowlist():
    registry = AliasRegistry()
    registry.remember("mcp_context72_query-docs", bare_id("mcp_context7_query-docs"))
    loaded = _Loaded(["mcp_context7_query-docs"], registry)
    tools = [{"type": "function", "function": {"name": "mcp_context72_query-docs"}}]
    kept, reasons = filter_tools(loaded, None, tools, None, None, registry)
    assert reasons == []
    assert kept[0]["function"]["name"] == "mcp_context72_query-docs"
    assert canonical_tool_id("mcp_context72_query-docs", registry) == bare_id("mcp_context7_query-docs")
