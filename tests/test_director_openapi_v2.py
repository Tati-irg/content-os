import unittest

from coordinator.director_bridge_v2 import openapi_schema


class DirectorOpenAPIV2Test(unittest.TestCase):
    def test_schema_has_absolute_server_and_unique_operations(self):
        schema = openapi_schema("https://content.example/")
        self.assertEqual(schema["servers"][0]["url"], "https://content.example")
        operations = []
        for path in schema["paths"].values():
            operations.extend(value["operationId"] for value in path.values())
        self.assertEqual(len(operations), len(set(operations)))
        self.assertIn("directorBearer", schema["components"]["securitySchemes"])


if __name__ == "__main__":
    unittest.main()
