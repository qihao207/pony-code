"""Utility helpers for LLM message serialization.

MEMO (meta keys):
  * ``_ts`` and ``_tool_name`` are INTERNAL ONLY annotations, consumed by the
    microcompact/budget layers (see src/context.py). They must never reach the
    provider wire format.
  * ``strip_meta()`` is the single stripping point. It is applied right before
    the payload is handed to OpenAI / Anthropic SDKs (send_message*), so any
    future client that appends a dict to message history must use the
    *MutablePush* / annotate helper below to guarantee the annotation is
    removable.

Rule enforced here: internal keys ALWAYS start with ``_``. No outgoing
message may contain them.
"""

import copy
from typing import Any

# Prefix that marks INTERNAL meta annotations (never sent to the provider).
_META_PREFIX = "_"

# Tool result formats.
#   OpenAI:  content is a string, tool name lost
#   Anthropic: content is a list of annotations / blocks + name known
_ANNO_KEY = "_tool_name"


def strip_meta(value: Any) -> Any:
    """Recursively remove every ``_``-prefixed key from message dicts.

    Handles:
      - OpenAI  {"role": "tool", "tool_call_id":..., "content": "..."}
      - Anthropic {"role": "user", "content": [ {"type":"tool_result", ...} ]}
    Leaves regular user text / assistant content untouched.
    """
    if isinstance(value, dict):
        return {
            k: strip_meta(v)
            for k, v in value.items()
            if not k.startswith(_META_PREFIX)
        }
    if isinstance(value, list):
        return [strip_meta(v) for v in value]
    return value


def annotate_tool_result(msg: dict[str, Any], tool_name: str) -> dict[str, Any]:
    """Attach ``_tool_name`` so budget/microcompact can identify the tool.

    The annotation goes on the *message* for OpenAI (``role: tool``) and on
    each *block* for Anthropic so the existing helper in context.py can read
    ``block.get(_tool_name)``.
    """
    msg = dict(msg)

    # If msg is a copy of the shared history object, never mutate in place.
    def _annotate_block(block: Any) -> Any:
        if isinstance(block, dict) and block.get("type") == "tool_result":
            block = dict(block)
            block[_ANNO_KEY] = tool_name
        return block

    if isinstance(msg.get("content"), list):
        msg["content"] = [_annotate_block(b) for b in msg["content"]]
    msg[_ANNO_KEY] = tool_name
    return msg
