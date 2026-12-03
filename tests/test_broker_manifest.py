"""Stage 2b closed manifest contract; no live configuration."""
import copy
import unittest
from cortados_router.broker import manifest
from cortados_router import connectors


def sample():
    return {"version": 2, "servers": [{"name": "mail", "adapter": "mcp_http",
        "url": "https://example.invalid/mcp", "kind": "email", "confirm": "always",
        "tools": [{"name": "send", "class": "outward", "targets": ["to"]}]}]}


def local(**env):
    return {"version": 2, "servers": [{"name": "local", "adapter": "mcp_stdio", "kind": "other",
            "command": "/usr/bin/python3", "env": env, "tools": []}]}


class ManifestTests(unittest.TestCase):
    def test_projection(self):
        value = sample()
        self.assertEqual(connectors.validate_manifest(manifest.project_v1(value))["version"], 1)
        result = manifest.validate_manifest(value)
        result["servers"].clear()
        self.assertEqual(len(value["servers"]), 1)

    def test_confirm_always(self):
        for kind in ("email", "slack", "google-drive"):
            for confirm in (None, "outward", "never"):
                value = sample()
                value["servers"][0]["kind"] = kind
                if confirm is None:
                    del value["servers"][0]["confirm"]
                else:
                    value["servers"][0]["confirm"] = confirm
                with self.subTest(kind=kind, confirm=confirm), self.assertRaises(manifest.ManifestError) as caught:
                    manifest.validate_manifest(value)
                self.assertEqual(str(caught.exception), "confirm_required:mail")
            value = sample()
            value["servers"][0]["kind"] = kind
            manifest.validate_manifest(value)

    def test_kind_is_a_required_closed_list(self):
        """Round 6, 5.5: a missing or free-text kind would let an email or Drive server skip the confirm rule."""
        for kind in (None, "drive", "gmail", "Email", "", 1, ["email"]):
            for confirm in (True, False):
                value = sample()
                if not confirm:
                    del value["servers"][0]["confirm"]
                if kind is None:
                    del value["servers"][0]["kind"]
                else:
                    value["servers"][0]["kind"] = kind
                with self.subTest(kind=kind, confirm=confirm), self.assertRaises(manifest.ManifestError):
                    manifest.validate_manifest(value)
        for kind in ("calendar", "notes", "issue-tracker", "other"):
            value = sample()
            value["servers"][0]["kind"] = kind
            manifest.validate_manifest(value)
            del value["servers"][0]["confirm"]
            manifest.validate_manifest(value)

    def test_targets_on_write_and_outward_only(self):
        for cls, ok in (("write", True), ("outward", True), ("read", False)):
            value = sample()
            value["servers"][0]["tools"][0]["class"] = cls
            with self.subTest(cls):
                if ok:
                    manifest.validate_manifest(value)
                else:
                    with self.assertRaises(manifest.ManifestError):
                        manifest.validate_manifest(value)

    def test_closed_and_risk(self):
        for field, value in (("unknown", 1), ("risk", "spend"), ("targets", "to"), ("target_fields", ["to"])):
            data = sample()
            data["servers"][0]["tools"][0][field] = value
            if field == "risk":
                data["servers"][0]["tools"][0].pop("targets")
                data["servers"][0]["tools"][0]["class"] = "read"
            with self.subTest(field=field), self.assertRaises(manifest.ManifestError):
                manifest.validate_manifest(data)

    def test_secret_names_only(self):
        manifest.validate_manifest(local(TOKEN="@secret:notion/token"))
        for ref in ("literal-canary-secret", "@secret:../token", "@secret:", "@secret:a\nvalue", "@secret:a",
                    "@secret:a/b/c", "@secret:A/b", "@secret:a/../b", "@secret:a/b\n"):
            with self.subTest(ref=ref), self.assertRaises(manifest.ManifestError) as caught:
                manifest.validate_manifest(local(TOKEN=ref))
            self.assertNotIn(ref, str(caught.exception))

    def test_no_github_credential_for_any_server(self):
        """The owner's existing gh login is the only GitHub path: no PAT is handed to a broker-run server."""
        for name in ("GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN", "GITHUB_PAT",
                     "GITHUB_PERSONAL_ACCESS_TOKEN", "GH_HOST", "GH_CONFIG_DIR", "github_token"):
            with self.subTest(name), self.assertRaises(manifest.ManifestError):
                manifest.validate_manifest(local(**{name: "@secret:notion/token"}))
        with self.assertRaises(manifest.ManifestError):     # 8.2: there is no github profile
            manifest.validate_manifest(local(API_KEY="@secret:github/token"))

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
