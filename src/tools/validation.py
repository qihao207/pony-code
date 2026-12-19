"""Validate model-controlled arguments before permissions or tool execution."""
from jsonschema import Draft202012Validator
from src.tools.base import ToolResult


def validate_call(tool, block):
    def invalid(message, code="INVALID_ARGUMENTS"):
        return ToolResult(message, True, error_code=code)
    if getattr(block, "parse_error", None):
        raw = getattr(block, "raw_arguments", None)
        preview = f"\nReceived arguments: {raw[:1000]}" if raw is not None else ""
        return invalid(block.parse_error + preview + '\nReturn a valid JSON object with double-quoted keys/strings, e.g. {"path":"."}. Do not use Python dict syntax or Markdown fences. No operation was executed.', "INVALID_JSON")
    if not isinstance(block.arguments, dict):
        return invalid("Tool arguments must be a JSON object")
    schema = getattr(tool, "input_schema", {"type": "object"})
    schema = dict(schema)
    if "properties" in schema:
        schema.setdefault("additionalProperties", False)
    try:
        Draft202012Validator.check_schema(schema)
        errors = list(Draft202012Validator(schema).iter_errors(block.arguments))
    except Exception as exc:
        return invalid(f"Invalid tool schema: {exc}", "INVALID_TOOL_SCHEMA")
    if errors:
        details = []
        for error in errors[:5]:
            path = ".".join(str(part) for part in error.absolute_path) or "$"
            details.append(f"{path}: {error.message}")
        return invalid("; ".join(details))
    return None
