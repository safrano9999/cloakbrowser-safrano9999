from cloakbrowser_bridge.models import (
    SchemaConflictError,
    UpstreamToolSpec,
    add_engine_parameter,
    merge_tool_catalog,
)


def spec(name: str, schema: dict) -> UpstreamToolSpec:
    return UpstreamToolSpec(name, name, schema)


def test_merge_keeps_one_name_and_optional_engine():
    merged = merge_tool_catalog(
        [spec("browser_navigate", {"type": "object", "properties": {"url": {"type": "string"}}})],
        [spec("browser_navigate", {"type": "object", "properties": {"url": {"type": "string"}}})],
    )
    assert list(merged) == ["browser_navigate"]
    assert merged["browser_navigate"].input_schema["properties"]["engine"]["enum"] == [
        "latest",
        "146",
    ]
    assert "engine" not in merged["browser_navigate"].input_schema.get("required", [])
    assert "browser_session_id" in merged["browser_navigate"].input_schema["properties"]
    assert "browser_session_id" not in merged["browser_navigate"].input_schema.get("required", [])


def test_merge_allows_engine_only_tool_from_one_backend():
    merged = merge_tool_catalog([spec("only_latest", {"type": "object"})], [])
    assert set(merged) == {"only_latest"}


def test_merge_rejects_conflicting_schema():
    left = [spec("same", {"type": "object", "properties": {"url": {"type": "string"}}})]
    right = [spec("same", {"type": "object", "properties": {"url": {"type": "integer"}}})]
    try:
        merge_tool_catalog(left, right)
    except SchemaConflictError:
        pass
    else:
        raise AssertionError("schema conflict was silently accepted")


def test_engine_parameter_is_optional_even_when_schema_has_other_required_fields():
    schema = add_engine_parameter(
        {"type": "object", "properties": {"url": {"type": "string"}}, "required": ["url"]}
    )
    assert schema["required"] == ["url"]

