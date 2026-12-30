"""Flatten Codex namespace tools for OpenCode, then restore them for the Codex router.

Codex registers MCP tools as namespace + bare name, for example:
    namespace = "mcp__cua_repl"
    name = "js"

Some OpenCode models emit a single flattened name and omit namespace:
    name = "mcp__cua_repl.js"

Codex then rejects the call as unsupported. This module:
  * flattens namespace tools on the way into OpenCode
  * restores namespace + bare name on the way back to Codex
  * leaves ordinary tools such as exec unchanged
"""
from __future__ import annotations

import hashlib
import re
from typing import Any, Dict, Iterable, List, Optional, Tuple

MAX_TOOL_NAME = 64

MCP_DOT_RE = re.compile(r"^(mcp__[A-Za-z0-9_]+)\.(.+)$")
MCP_DUNDER_RE = re.compile(r"^(mcp__[A-Za-z0-9_]+)__(.+)$")
CALL_TYPES = {"function_call", "custom_tool_call", "function", "custom"}
CALL_ITEM_TYPES = {"function_call", "custom_tool_call"}
OUTPUT_ITEM_TYPES = {"function_call_output", "custom_tool_call_output"}


def flatten_name(namespace: Optional[str], name: str) -> str:
    if namespace:
        return f"{namespace}.{name}"
    return name


def wire_name(exposed: str, mapping: Dict[str, Tuple[Optional[str], str]], restore_ns: Optional[str], restore_name: str) -> str:
    """Publish a tool name OpenCode will accept, keeping a restore mapping for Codex."""
    mapping[exposed] = (restore_ns, restore_name)
    if len(exposed) <= MAX_TOOL_NAME:
        return exposed
    alias = "t_" + hashlib.sha1(exposed.encode("utf-8")).hexdigest()[:12]
    mapping[alias] = (restore_ns, restore_name)
    return alias


def split_mcp_name(name: str) -> Optional[Tuple[str, str]]:
    """Return (namespace, bare tool) for flattened MCP names, else None."""
    if not isinstance(name, str) or not name:
        return None
    match = MCP_DOT_RE.match(name)
    if match:
        return match.group(1), match.group(2)
    match = MCP_DUNDER_RE.match(name)
    if match:
        return match.group(1), match.group(2)
    return None


def restore_call_name(name: Any, namespace: Any = None, mapping: Optional[Dict[str, Tuple[str, str]]] = None):
    """Return (namespace, name) in the form Codex's router expects."""
    ns = namespace.strip() if isinstance(namespace, str) else ""
    bare = name if isinstance(name, str) else ""
    if ns and bare:
        return ns, bare
    if mapping and bare in mapping:
        mapped_ns, mapped_name = mapping[bare]
        return mapped_ns, mapped_name
    split = split_mcp_name(bare)
    if split:
        return split
    return (ns or None), bare


def _copy_function_tool(tool: dict, name: str, description_prefix: str = "") -> dict:
    out = dict(tool)
    out["type"] = tool.get("type") if tool.get("type") in ("function", "custom") else "function"
    out["name"] = name
    description = tool.get("description") if isinstance(tool.get("description"), str) else ""
    if description_prefix:
        description = description_prefix + (("\n\n" + description) if description else "")
    if description:
        out["description"] = description
    out.pop("tools", None)
    return out


def flatten_tools(tools: Any, mapping: Optional[Dict[str, Tuple[str, str]]] = None) -> Tuple[Any, Dict[str, Tuple[str, str]]]:
    """Convert Codex namespace tools into flat function tools OpenCode models can call."""
    mapping = mapping if mapping is not None else {}
    if not isinstance(tools, list):
        return tools, mapping
    flat: List[Any] = []
    for tool in tools:
        if not isinstance(tool, dict):
            flat.append(tool)
            continue
        kind = tool.get("type")
        if kind == "namespace":
            ns = tool.get("name")
            members = tool.get("tools")
            ns_desc = tool.get("description") if isinstance(tool.get("description"), str) else ""
            if isinstance(ns, str) and ns and isinstance(members, list):
                for member in members:
                    if not isinstance(member, dict):
                        continue
                    bare = member.get("name")
                    if not isinstance(bare, str) or not bare:
                        continue
                    flat_name = flatten_name(ns, bare)
                    mapping[f"{ns}__{bare}"] = (ns, bare)
                    published = wire_name(flat_name, mapping, ns, bare)
                    flat.append(_copy_function_tool(member, published, ns_desc))
                continue
        ns = tool.get("namespace")
        name = tool.get("name")
        if isinstance(ns, str) and ns and isinstance(name, str) and name:
            flat_name = flatten_name(ns, name)
            published = wire_name(flat_name, mapping, ns, name)
            copied = dict(tool)
            copied["name"] = published
            copied.pop("namespace", None)
            flat.append(copied)
            continue
        if isinstance(name, str) and name:
            published = wire_name(name, mapping, None, name)
            if published != name:
                copied = dict(tool)
                copied["name"] = published
                flat.append(copied)
                continue
            mapping.setdefault(name, (None, name))
        flat.append(tool)
    return flat, mapping


def flatten_tool_choice(choice: Any, mapping: Dict[str, Tuple[str, str]]) -> Any:
    if not isinstance(choice, dict):
        return choice
    ns = choice.get("namespace")
    name = choice.get("name")
    if isinstance(ns, str) and ns and isinstance(name, str) and name:
        out = dict(choice)
        out["name"] = wire_name(flatten_name(ns, name), mapping, ns, name)
        out.pop("namespace", None)
        return out
    return choice


def flatten_call_item(item: Any, mapping: Dict[str, Tuple[str, str]]) -> Any:
    if not isinstance(item, dict):
        return item
    kind = item.get("type")
    if not ((isinstance(kind, str) and kind in CALL_TYPES) or (item.get("call_id") and item.get("name"))):
        return item
    ns = item.get("namespace")
    name = item.get("name")
    if isinstance(ns, str) and ns and isinstance(name, str) and name:
        out = dict(item)
        out["name"] = wire_name(flatten_name(ns, name), mapping, ns, name)
        out.pop("namespace", None)
        return out
    if isinstance(name, str) and len(name) > MAX_TOOL_NAME:
        out = dict(item)
        restored_ns, restored_name = mapping.get(name, (None, name))
        out["name"] = wire_name(name, mapping, restored_ns, restored_name)
        return out
    return item


def _nonempty_str(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _output_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        parts = []
        for item in value:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                text = item.get("text")
                if isinstance(text, str):
                    parts.append(text)
                else:
                    parts.append(_output_text(item.get("content")))
        return "\n".join(part for part in parts if part)
    if isinstance(value, dict):
        for key in ("text", "content", "output", "body"):
            if key in value:
                text = _output_text(value.get(key))
                if text:
                    return text
    if value is None:
        return ""
    return str(value)


def _standalone_output_message(item: dict) -> dict:
    name = _nonempty_str(item.get("name"))
    namespace = _nonempty_str(item.get("namespace"))
    label = ".".join(part for part in (namespace, name) if part) or "tool"
    text = _output_text(item.get("output"))
    body = f"[{label}]\n{text}" if text else f"[{label}]"
    return {
        "type": "message",
        "role": "user",
        "content": [{"type": "input_text", "text": body}],
    }


def repair_input_items(items: Any) -> Any:
    """Make Codex history acceptable to strict Responses providers.

    OpenCode rejects any function_call / function_call_output that lacks call_id.
    Codex sometimes emits a call with only id, or a standalone output with no
    matching call. Fill pairable ids and turn unpaired outputs into user messages.
    """
    if not isinstance(items, list):
        return items
    repaired: List[Any] = []
    pending: List[str] = []
    minted = 0
    for item in items:
        if not isinstance(item, dict):
            repaired.append(item)
            continue
        kind = item.get("type")
        if kind in CALL_ITEM_TYPES:
            copied = dict(item)
            call_id = _nonempty_str(copied.get("call_id")) or _nonempty_str(copied.get("id"))
            if not call_id:
                minted += 1
                call_id = f"call_repaired_{minted}"
            copied["call_id"] = call_id
            pending.append(call_id)
            repaired.append(copied)
            continue
        if kind in OUTPUT_ITEM_TYPES:
            call_id = _nonempty_str(item.get("call_id"))
            if call_id:
                if call_id in pending:
                    pending.remove(call_id)
                repaired.append(item)
                continue
            if pending:
                copied = dict(item)
                copied["call_id"] = pending.pop(0)
                repaired.append(copied)
                continue
            repaired.append(_standalone_output_message(item))
            continue
        repaired.append(item)
    return repaired


def repair_request_input(body: dict) -> dict:
    if not isinstance(body, dict) or "input" not in body:
        return body
    out = dict(body)
    out["input"] = repair_input_items(body.get("input"))
    return out


def flatten_request(body: dict) -> Tuple[dict, Dict[str, Tuple[str, str]]]:
    """Flatten tools and historical tool calls before forwarding to OpenCode."""
    mapping: Dict[str, Tuple[str, str]] = {}
    out = repair_request_input(dict(body))
    if "tools" in out:
        out["tools"], mapping = flatten_tools(out.get("tools"), mapping)
    if "tool_choice" in out:
        out["tool_choice"] = flatten_tool_choice(out.get("tool_choice"), mapping)
    items = out.get("input")
    if isinstance(items, list):
        rewritten = []
        for item in items:
            if isinstance(item, dict) and item.get("type") == "additional_tools":
                copied = dict(item)
                copied["tools"], mapping = flatten_tools(item.get("tools"), mapping)
                rewritten.append(copied)
            elif isinstance(item, dict) and item.get("type") == "tool_search_output":
                copied = dict(item)
                copied["tools"], mapping = flatten_tools(item.get("tools"), mapping)
                rewritten.append(copied)
            else:
                rewritten.append(flatten_call_item(item, mapping))
        out["input"] = rewritten
    messages = out.get("messages")
    if isinstance(messages, list):
        new_messages = []
        for message in messages:
            if not isinstance(message, dict):
                new_messages.append(message)
                continue
            copied = dict(message)
            tool_calls = copied.get("tool_calls")
            if isinstance(tool_calls, list):
                new_calls = []
                for call in tool_calls:
                    if not isinstance(call, dict):
                        new_calls.append(call)
                        continue
                    call_copy = dict(call)
                    function = call_copy.get("function")
                    if isinstance(function, dict):
                        function = dict(function)
                        ns, name = function.get("namespace"), function.get("name")
                        if isinstance(ns, str) and ns and isinstance(name, str) and name:
                            function["name"] = wire_name(flatten_name(ns, name), mapping, ns, name)
                            function.pop("namespace", None)
                        elif isinstance(name, str) and len(name) > MAX_TOOL_NAME:
                            restored_ns, restored_name = mapping.get(name, (None, name))
                            function["name"] = wire_name(name, mapping, restored_ns, restored_name)
                        call_copy["function"] = function
                    new_calls.append(call_copy)
                copied["tool_calls"] = new_calls
            new_messages.append(copied)
        out["messages"] = new_messages
    return out, mapping


def restore_call_item(item: Any, mapping: Optional[Dict[str, Tuple[str, str]]] = None) -> Any:
    if not isinstance(item, dict):
        return item
    kind = item.get("type")
    looks_like_call = (
        (isinstance(kind, str) and kind in CALL_TYPES)
        or (item.get("call_id") and "name" in item)
        or (isinstance(kind, str) and "function_call" in kind and "name" in item)
        or (isinstance(item.get("name"), str) and split_mcp_name(item.get("name")) and not item.get("namespace"))
    )
    if not looks_like_call:
        function = item.get("function")
        if isinstance(function, dict) and "name" in function:
            copied = dict(item)
            restored = dict(function)
            ns, name = restore_call_name(function.get("name"), function.get("namespace"), mapping)
            restored["name"] = name
            if ns:
                restored["namespace"] = ns
            elif "namespace" in restored and not restored.get("namespace"):
                restored.pop("namespace", None)
            copied["function"] = restored
            return copied
        return item
    ns, name = restore_call_name(item.get("name"), item.get("namespace"), mapping)
    if ns == item.get("namespace") and name == item.get("name"):
        return item
    out = dict(item)
    out["name"] = name
    if ns:
        out["namespace"] = ns
    else:
        out.pop("namespace", None)
    return out


def restore_payload(obj: Any, mapping: Optional[Dict[str, Tuple[str, str]]] = None) -> Any:
    """Walk a Responses or chat payload and restore Codex namespace tool calls."""
    if isinstance(obj, list):
        return [restore_payload(item, mapping) for item in obj]
    if not isinstance(obj, dict):
        return obj
    restored = restore_call_item(obj, mapping)
    out = {}
    for key, value in restored.items():
        if key in ("item", "response", "function", "delta", "message"):
            out[key] = restore_payload(value, mapping)
        elif key in ("output", "tool_calls", "choices", "items"):
            out[key] = restore_payload(value, mapping)
        else:
            out[key] = value if not isinstance(value, (dict, list)) else restore_payload(value, mapping)
    # restore_call_item may have already rewritten this object; keep those fields
    if restored is not obj:
        if "name" in restored:
            out["name"] = restored["name"]
        if "namespace" in restored:
            out["namespace"] = restored["namespace"]
        elif "namespace" in out and not out.get("namespace"):
            out.pop("namespace", None)
    return out


def restore_sse_block(block: bytes, mapping: Optional[Dict[str, Tuple[str, str]]] = None) -> bytes:
    """Rewrite one SSE event block, preserving event order and non-JSON lines."""
    if not block:
        return block
    newline = b"\r\n" if b"\r\n" in block else b"\n"
    text = block.decode("utf-8", "replace")
    lines = text.splitlines()
    changed = False
    new_lines = []
    data_lines = []
    data_indexes = []
    for idx, line in enumerate(lines):
        if line.startswith("data:"):
            data_lines.append(line[5:].lstrip())
            data_indexes.append(idx)
        new_lines.append(line)
    if not data_lines:
        return block
    payload = "\n".join(data_lines)
    if payload.strip() == "[DONE]":
        return block
    try:
        import json
        obj = json.loads(payload)
    except Exception:
        return block
    rewritten = restore_payload(obj, mapping)
    if rewritten == obj:
        return block
    encoded = json.dumps(rewritten, ensure_ascii=False)
    first = True
    for idx in data_indexes:
        if first:
            new_lines[idx] = "data: " + encoded
            first = False
        else:
            new_lines[idx] = None
            changed = True
    changed = True
    rebuilt = newline.decode("ascii").join(line for line in new_lines if line is not None)
    if text.endswith("\n") or text.endswith("\r\n"):
        rebuilt += newline.decode("ascii")
    return rebuilt.encode("utf-8") if changed else block


class SSERestore:
    """Buffer an SSE byte stream and restore tool-call names event by event."""

    def __init__(self, mapping: Optional[Dict[str, Tuple[str, str]]] = None):
        self.buf = b""
        self.mapping = mapping or {}

    def feed(self, chunk: bytes) -> bytes:
        self.buf += chunk
        out = bytearray()
        while True:
            sep = b"\r\n\r\n" if b"\r\n\r\n" in self.buf else b"\n\n" if b"\n\n" in self.buf else None
            if not sep:
                break
            idx = self.buf.find(sep)
            block = self.buf[: idx + len(sep)]
            self.buf = self.buf[idx + len(sep) :]
            out += restore_sse_block(block, self.mapping)
        return bytes(out)

    def finish(self) -> bytes:
        if not self.buf:
            return b""
        leftover = restore_sse_block(self.buf, self.mapping)
        self.buf = b""
        return leftover
