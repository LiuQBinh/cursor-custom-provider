#!/usr/bin/env python3
"""Unit tests for OpenCode MCP tool rewrite and merged model ids."""
from __future__ import annotations

import json
import os
import sys
import unittest

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, SCRIPT_DIR)

from mcp_rewrite import (  # noqa: E402
    SSERestore,
    flatten_request,
    repair_input_items,
    restore_payload,
    restore_sse_block,
    split_mcp_name,
)


class McpRewriteTests(unittest.TestCase):
    def test_split_dot_and_dunder(self):
        self.assertEqual(split_mcp_name("mcp__cua_repl.js"), ("mcp__cua_repl", "js"))
        self.assertEqual(split_mcp_name("mcp__cua_repl__js"), ("mcp__cua_repl", "js"))
        self.assertIsNone(split_mcp_name("exec"))
        self.assertIsNone(split_mcp_name("shell"))

    def test_restore_flattened_mcp_call(self):
        payload = {
            "type": "function_call",
            "call_id": "call_1",
            "name": "mcp__cua_repl.js",
            "arguments": "{\"code\":\"1\"}",
        }
        restored = restore_payload(payload)
        self.assertEqual(restored["namespace"], "mcp__cua_repl")
        self.assertEqual(restored["name"], "js")
        self.assertEqual(restored["call_id"], "call_1")
        self.assertEqual(restored["arguments"], "{\"code\":\"1\"}")

    def test_restore_dunder_and_other_mcp_servers(self):
        payload = {"type": "response.output_item.done", "item": {
            "type": "function_call",
            "call_id": "call_2",
            "name": "mcp__codex_app__load_workspace_dependencies",
            "arguments": "{}",
        }}
        restored = restore_payload(payload)
        self.assertEqual(restored["item"]["namespace"], "mcp__codex_app")
        self.assertEqual(restored["item"]["name"], "load_workspace_dependencies")

    def test_does_not_rewrite_exec(self):
        payload = {"type": "function_call", "call_id": "call_3", "name": "exec", "arguments": "{}"}
        restored = restore_payload(payload)
        self.assertEqual(restored["name"], "exec")
        self.assertNotIn("namespace", restored)

    def test_flatten_namespace_tools_and_history(self):
        body = {
            "model": "opencode-go/muse-ember-1.1",
            "tools": [
                {"type": "function", "name": "exec", "parameters": {"type": "object"}},
                {
                    "type": "namespace",
                    "name": "mcp__cua_repl",
                    "tools": [{"type": "function", "name": "js", "parameters": {"type": "object"}}],
                },
            ],
            "input": [
                {"type": "function_call", "call_id": "call_9", "namespace": "mcp__cua_repl", "name": "js", "arguments": "{}"},
            ],
        }
        flat, mapping = flatten_request(body)
        names = [tool["name"] for tool in flat["tools"]]
        self.assertEqual(names, ["exec", "mcp__cua_repl.js"])
        self.assertEqual(flat["input"][0]["name"], "mcp__cua_repl.js")
        self.assertNotIn("namespace", flat["input"][0])
        restored = restore_payload({"type": "function_call", "name": "mcp__cua_repl.js", "call_id": "call_9"}, mapping)
        self.assertEqual(restored["namespace"], "mcp__cua_repl")
        self.assertEqual(restored["name"], "js")

    def test_sse_restore_preserves_event_order(self):
        events = [
            b'event: response.output_item.added\ndata: {"type":"response.output_item.added","item":{"type":"function_call","call_id":"c1","name":"mcp__cua_repl.js","arguments":""}}\n\n',
            b'event: response.function_call_arguments.delta\ndata: {"type":"response.function_call_arguments.delta","delta":"{\\"code\\":\\"1\\"}"}\n\n',
            b'event: response.output_item.done\ndata: {"type":"response.output_item.done","item":{"type":"function_call","call_id":"c1","name":"mcp__cua_repl.js","arguments":"{\\"code\\":\\"1\\"}"}}\n\n',
        ]
        stream = SSERestore()
        out = b"".join(stream.feed(chunk) for chunk in events) + stream.finish()
        text = out.decode("utf-8")
        self.assertIn('"namespace": "mcp__cua_repl"', text)
        self.assertIn('"name": "js"', text)
        self.assertLess(text.find("response.output_item.added"), text.find("response.function_call_arguments.delta"))
        self.assertLess(text.find("response.function_call_arguments.delta"), text.find("response.output_item.done"))
        self.assertNotIn("mcp__cua_repl.js", text)

    def test_sse_block_leaves_exec_alone(self):
        block = b'data: {"type":"function_call","name":"exec","call_id":"c4"}\n\n'
        self.assertEqual(restore_sse_block(block), block)

    def test_long_tool_names_are_aliased_and_restored(self):
        from mcp_rewrite import flatten_request, restore_payload
        long_ns = "mcp__codex_apps__codex_document_control"
        long_tool = "_execute_document_command"
        body = {
            "tools": [{
                "type": "namespace",
                "name": long_ns,
                "tools": [{"type": "function", "name": long_tool, "parameters": {"type": "object"}}],
            }]
        }
        flat, mapping = flatten_request(body)
        published = flat["tools"][0]["name"]
        self.assertLessEqual(len(published), 64)
        self.assertNotEqual(published, f"{long_ns}.{long_tool}")
        restored = restore_payload({"type": "function_call", "name": published, "call_id": "c9"}, mapping)
        self.assertEqual(restored["namespace"], long_ns)
        self.assertEqual(restored["name"], long_tool)

    def test_restore_ignores_non_string_type(self):
        payload = {"type": {"kind": "function_call"}, "name": "exec", "output": []}
        restored = restore_payload(payload)
        self.assertEqual(restored["name"], "exec")

    def test_repair_fills_missing_call_id_and_rewrites_orphan_output(self):
        items = [
            {"type": "function_call", "id": "fc_1", "name": "exec", "arguments": "{}"},
            {"type": "function_call_output", "output": "ok"},
            {"type": "function_call_output", "id": "fco_goal", "name": "goal_objective", "output": "ship it"},
        ]
        repaired = repair_input_items(items)
        self.assertEqual(repaired[0]["call_id"], "fc_1")
        self.assertEqual(repaired[1]["call_id"], "fc_1")
        self.assertEqual(repaired[2]["type"], "message")
        self.assertEqual(repaired[2]["role"], "user")
        self.assertIn("ship it", repaired[2]["content"][0]["text"])
        flat, _mapping = flatten_request({"input": items})
        self.assertEqual(flat["input"][0]["call_id"], "fc_1")
        self.assertEqual(flat["input"][1]["call_id"], "fc_1")
        self.assertEqual(flat["input"][2]["type"], "message")

    def test_restore_function_call_arguments_done(self):
        payload = {
            "type": "response.function_call_arguments.done",
            "name": "mcp__cua_repl.js",
            "arguments": "{}",
            "call_id": "call_5",
        }
        restored = restore_payload(payload)
        self.assertEqual(restored["namespace"], "mcp__cua_repl")
        self.assertEqual(restored["name"], "js")
        self.assertEqual(restored["call_id"], "call_5")


class CodexRouteTests(unittest.TestCase):
    def test_codex_prefix_is_stripped(self):
        from codex_provider import codex_api_path
        self.assertEqual(codex_api_path("/codex/v1/models"), "/v1/models")
        self.assertEqual(codex_api_path("/codex/v1/responses"), "/v1/responses")
        self.assertIsNone(codex_api_path("/v1/models"))
        self.assertIsNone(codex_api_path("/"))
        self.assertIsNone(codex_api_path("/codexplorer"))


class CatalogLabelTests(unittest.TestCase):
    def test_display_labels(self):
        from catalog_adapter import catalog_entry
        basalt = catalog_entry({"id": "mistral", "owned_by": "basalt", "name": "[Basalt] mistral"}, 1)
        opencode = catalog_entry({
            "id": "opencode-go/muse-ember-1.1",
            "owned_by": "opencode-go",
            "name": "[OpenCode] Muse Ember 1.1",
            "capabilities": {"reasoning": {"supported": True, "effort": ["minimal", "low", "medium", "high", "xhigh", "max"]}},
        }, 2)
        self.assertTrue(basalt["display_name"].startswith("[Basalt]"))
        self.assertTrue(opencode["display_name"].startswith("[OpenCode]"))
        self.assertEqual(opencode["slug"], "opencode-go/muse-ember-1.1")
        self.assertEqual(opencode["default_reasoning_level"], "medium")
        self.assertEqual([row["effort"] for row in opencode["supported_reasoning_levels"]], ["minimal", "low", "medium", "high", "xhigh", "max"])


class ReasoningNormalizeTests(unittest.TestCase):
    def test_none_maps_to_minimal_for_ember(self):
        import codex_provider
        with codex_provider._id_lock:
            codex_provider._opencode_efforts["muse-ember-1.1"] = ["minimal", "low", "medium", "high", "xhigh", "max"]
        body = codex_provider.normalize_opencode_reasoning(
            {"model": "muse-ember-1.1", "reasoning": {"effort": "none", "summary": "auto"}},
            "muse-ember-1.1",
        )
        self.assertEqual(body["reasoning"]["effort"], "minimal")
        self.assertEqual(body["reasoning"]["summary"], "auto")
        flat = codex_provider.normalize_opencode_reasoning(
            {"model": "muse-ember-1.1", "reasoning_effort": "none"},
            "muse-ember-1.1",
        )
        self.assertEqual(flat["reasoning_effort"], "minimal")


if __name__ == "__main__":
    unittest.main()
