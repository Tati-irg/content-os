import unittest

from coordinator.entrypoint import selected_script


class EntrypointTest(unittest.TestCase):
    def test_default_is_legacy(self):
        self.assertEqual(selected_script({}), "railway_start.py")

    def test_v2_requires_both_selector_and_live_lock(self):
        with self.assertRaisesRegex(ValueError, "LIVE"):
            selected_script({"CONTENT_OS_CORE_VERSION": "2"})
        self.assertEqual(selected_script({"CONTENT_OS_CORE_VERSION": "2",
                                          "CONTENT_OS_V2_LIVE": "YES"}),
                         "railway_start_v2.py")

    def test_unknown_version_fails_closed(self):
        with self.assertRaisesRegex(ValueError, "unsupported"):
            selected_script({"CONTENT_OS_CORE_VERSION": "newest"})


if __name__ == "__main__":
    unittest.main()
