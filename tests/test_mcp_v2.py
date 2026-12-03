from pathlib import Path
import tempfile
import unittest

from coordinator.core_v2 import CoreV2
from coordinator.director_bridge_v2 import DirectorServiceV2, mcp_dispatch


class MCPV2Test(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.core = CoreV2(self.root / "core.sqlite3")
        self.core.init()
        self.core.create_week("w", "2026-11-30")
        self.core.add_item("item", "w", "2026-12-03", 1, "post", "Test")
        self.core.save_inbox("inbox", "telegram", "1", "text", "Idea")
        self.service = DirectorServiceV2(self.core, self.root)
        self.token = self.core.issue_director_token(
            "reader", ["inbox:read", "items:read", "files:read"]
        )

    def tearDown(self):
        self.core.close()
        self.temp.cleanup()

    def test_initialize_and_tool_list_are_mcp_responses(self):
        initialized = mcp_dispatch(self.service, "", {
            "jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": "2025-06-18"},
        })
        self.assertEqual(initialized["result"]["serverInfo"]["name"], "content-os")
        listed = mcp_dispatch(self.service, "", {
            "jsonrpc": "2.0", "id": 2, "method": "tools/list",
        })
        self.assertEqual(
            {tool["name"] for tool in listed["result"]["tools"]},
            {"list_editorial_inbox", "list_content_items"},
        )
        self.assertTrue(all(x["annotations"]["readOnlyHint"] for x in listed["result"]["tools"]))

    def test_calls_require_token_and_return_structured_content(self):
        request = {
            "jsonrpc": "2.0", "id": 3, "method": "tools/call",
            "params": {"name": "list_editorial_inbox", "arguments": {}},
        }
        with self.assertRaisesRegex(ValueError, "invalid director token"):
            mcp_dispatch(self.service, "", request)
        response = mcp_dispatch(self.service, self.token, request)
        self.assertEqual(response["result"]["structuredContent"]["items"][0]["id"], "inbox")

    def test_write_tool_is_not_exposed_in_shadow_phase(self):
        with self.assertRaisesRegex(ValueError, "unknown MCP tool"):
            mcp_dispatch(self.service, self.token, {
                "jsonrpc": "2.0", "id": 4, "method": "tools/call",
                "params": {"name": "queue_publication", "arguments": {}},
            })


if __name__ == "__main__":
    unittest.main()
