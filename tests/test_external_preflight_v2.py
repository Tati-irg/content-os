import unittest

from coordinator.external_preflight_v2 import run


class Meta:
    def get(self, path, **fields):
        if path == "/page":
            return {"id": "page", "name": "Page", "instagram_business_account": {"id": "ig"}}
        return {"id": "ig", "username": "account"}


class Telegram:
    def call(self, method, payload):
        if method == "getMe": return {"id": 7, "username": "bot"}
        return {"id": "channel", "title": "Channel"}


class ExternalPreflightV2Test(unittest.TestCase):
    def test_all_checks_are_read_only_and_identity_bound(self):
        result = run(Meta(), Telegram(), "page", "ig", "channel")
        self.assertTrue(result["ready"])
        self.assertTrue(all(x["ok"] for x in result["checks"]))

    def test_mismatched_destination_fails(self):
        result = run(Meta(), Telegram(), "page", "wrong", "elsewhere")
        self.assertFalse(result["ready"])


if __name__ == "__main__":
    unittest.main()
