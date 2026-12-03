"""Stage 2b closed manifest contract; no live configuration."""
import copy
import unittest
from cortados_router.broker import manifest
from cortados_router import connectors


def sample():
    return {"version": 2, "servers": [{"name": "mail", "adapter": "mcp_http",
        "url": "https://example.invalid/mcp", "kind": "email", "confirm": "always",
        "tools": [{"name": "send", "class": "outward", "target_fields": ["to"]}]}]}


class ManifestTests(unittest.TestCase):
    def test_projection(self):
        value = sample()
        self.assertEqual(connectors.validate_manifest(manifest.project_v1(value))["version"], 1)
        result = manifest.validate_manifest(value)
        result["servers"].clear()
        self.assertEqual(len(value["servers"]), 1)

    def test_confirm_always(self):
        for kind in ("email", "slack", "drive"):
            for confirm in (None, "outward"):
                value = sample()
                value["servers"][0]["kind"] = kind
                if confirm is None:
                    del value["servers"][0]["confirm"]
                else:
                    value["servers"][0]["confirm"] = confirm
                with self.subTest(kind=kind, confirm=confirm), self.assertRaises(manifest.ManifestError):
                    manifest.validate_manifest(value)

    def test_closed_and_risk(self):
        for field, value in (("unknown", 1), ("risk", "spend"), ("target_fields", "to")):
            data = sample()
            data["servers"][0]["tools"][0][field] = value
            if field == "risk":
                data["servers"][0]["tools"][0]["class"] = "read"
            with self.subTest(field=field), self.assertRaises(manifest.ManifestError):
                manifest.validate_manifest(data)

    def test_secret_names_only(self):
        for ref in ("literal-canary-secret", "@secret:../token", "@secret:", "@secret:a\nvalue"):
            data = {"version": 2, "servers": [{"name": "local", "adapter": "mcp_stdio",
                "command": "/usr/bin/python3", "env": {"TOKEN": ref}, "tools": []}]}
            with self.subTest(ref=ref), self.assertRaises(manifest.ManifestError) as caught:
                manifest.validate_manifest(data)
            self.assertNotIn(ref, str(caught.exception))

    def test_http_credentials_and_non_https(self):
        for url in ("http://example.invalid", "https://user:canary@example.invalid", "https://example.invalid/#x"):
            data = sample()
            data["servers"][0]["url"] = url
            with self.subTest(url=url), self.assertRaises(manifest.ManifestError):
                manifest.validate_manifest(data)

    def test_duplicate_servers_and_tools(self):
        data = sample()
        data["servers"].append(copy.deepcopy(data["servers"][0]))
        with self.assertRaises(manifest.ManifestError):
            manifest.validate_manifest(data)
        data = sample()
        data["servers"][0]["tools"] *= 2
        with self.assertRaises(manifest.ManifestError):
            manifest.validate_manifest(data)
