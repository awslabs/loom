"""Format a gated tool call's input for the human who approves it.

The approver must see exactly what will run. The input is sent in full, as
indented JSON, up to ``APPROVAL_INPUT_MAX_BYTES``. Anything larger is cut
and flagged as truncated, and the approval hook refuses to run it whatever
the answer, because nobody has seen all of it.

Invisible format characters (zero-width and bidirectional controls) are
shown as ``\\uXXXX`` escapes so they can't hide or reorder text in the
approval dialog.

Kept identical in ``agents/strands_agent``, ``agents/adk_agent`` and
``backend/app/services`` (each is packaged separately).
"""

import json
import unicodedata
from typing import Any

APPROVAL_INPUT_MAX_BYTES = 32 * 1024


def _reveal_invisible(text: str) -> str:
    out: list[str] = []
    for ch in text:
        if unicodedata.category(ch) == "Cf":
            code = ord(ch)
            out.append(f"\\u{code:04x}" if code <= 0xFFFF else f"\\U{code:08x}")
        else:
            out.append(ch)
    return "".join(out)


def format_tool_input(tool_input: Any) -> dict[str, Any]:
    """Return the approval-request fields for a tool call's input.

    Keys: ``tool_input_summary`` (the text to show), ``tool_input_size``
    (UTF-8 bytes of the full formatted input) and ``tool_input_truncated``.
    """
    if tool_input is None or tool_input == "" or tool_input == {} or tool_input == []:
        text = ""
    elif isinstance(tool_input, str):
        text = tool_input
    else:
        text = json.dumps(tool_input, indent=2, ensure_ascii=False, default=str)
    text = _reveal_invisible(text)
    encoded = text.encode("utf-8")
    truncated = len(encoded) > APPROVAL_INPUT_MAX_BYTES
    if truncated:
        text = encoded[:APPROVAL_INPUT_MAX_BYTES].decode("utf-8", errors="ignore")
    return {
        "tool_input_summary": text,
        "tool_input_size": len(encoded),
        "tool_input_truncated": truncated,
    }
