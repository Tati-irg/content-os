from pathlib import Path
import base64
import hashlib
import tempfile
import unittest

from coordinator.core_v2 import CoreV2
from coordinator.director_bridge_v2 import (
    DirectorServiceV2, OAUTH_CLIENTS, mcp_dispatch, oauth_approve,
    oauth_exchange, oauth_register,
)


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
        listed = mcp_dispatch(self.service, self.token, {
            "jsonrpc": "2.0", "id": 2, "method": "tools/list",
        })
        self.assertEqual(
            {tool["name"] for tool in listed["result"]["tools"]},
            {"list_editorial_inbox", "list_content_items", "start_production_item",
             "revise_production_item", "record_gate_decision", "publish_authorized_item",
             "get_publication_status", "get_inbox_attachment",
             "get_content_os_capabilities"},
        )
        by_name = {tool["name"]: tool for tool in listed["result"]["tools"]}
        self.assertTrue(by_name["list_editorial_inbox"]["annotations"]["readOnlyHint"])
        self.assertFalse(by_name["start_production_item"]["annotations"]["readOnlyHint"])
        self.assertTrue(by_name["publish_authorized_item"]["annotations"]["destructiveHint"])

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

    def test_oauth_pkce_exchanges_bootstrap_for_separate_reader_token(self):
        redirect = "https://chatgpt.com/aip/callback"
        client = oauth_register({"redirect_uris": [redirect]})
        verifier = "v" * 64
        challenge = base64.urlsafe_b64encode(
            hashlib.sha256(verifier.encode()).digest()
        ).decode().rstrip("=")
        location = oauth_approve(self.service, {
            "client_id": [client["client_id"]], "redirect_uri": [redirect],
            "code_challenge": [challenge], "state": ["s"],
            "director_token": [self.token],
        })
        code = location.split("code=", 1)[1].split("&", 1)[0]
        result = oauth_exchange({
            "code": [code], "client_id": [client["client_id"]],
            "redirect_uri": [redirect], "code_verifier": [verifier],
        })
        self.assertNotEqual(result["access_token"], self.token)
        self.service.validate_reader(result["access_token"])
        OAUTH_CLIENTS.pop(client["client_id"], None)


if __name__ == "__main__":
    unittest.main()
