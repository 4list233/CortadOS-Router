"""Connector broker (#76): what the stage 2a and 2b modules must agree on with each other and with the round 6 design.

Static checks over the sources and docs/CONNECTOR-BROKER.md; nothing is started and no path outside the repo is read.
"""
import ast
import glob
import json
import os
import re
import unittest

from cortados_router.broker import audit, paths, sockets

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BROKER = os.path.join(REPO, "cortados_router", "broker")
ERRORS = {"AdapterError", "ExecutorError", "SocketError", "ManifestError", "AuditError", "HelperRefused",
          "TokenError", "PolicyError", "RuleError", "BrokerError"}     # the last four: stage 2c


def read(*parts):
    with open(os.path.join(REPO, *parts), encoding="utf-8") as f:
        return f.read()


def raised_reasons(path):
    """The literal reason of every fixed-reason error a module constructs (`"code:" + name` gives `code`)."""
    out = set()
    for node in ast.walk(ast.parse(read(path))):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in ERRORS and node.args):
            continue
        for part in ast.walk(node.args[0]):
            if isinstance(part, ast.Constant) and isinstance(part.value, str):
                code = part.value.partition(":")[0]
                if re.fullmatch(r"[a-z][a-z-]*(?:[_-][a-z0-9]+)+", code):
                    out.add(code)
    return out


def sources():
    found = glob.glob(os.path.join(BROKER, "**", "*.py"), recursive=True)
    return sorted(os.path.relpath(p, REPO) for p in found)


class Contract(unittest.TestCase):
    def test_every_reason_is_in_the_design(self):
        doc = read("docs", "CONNECTOR-BROKER.md")
        section = doc[doc.index("## 12. Failure modes"):doc.index("## 13. Stages")]
        listed = set(re.findall(r"`([a-z][a-z0-9_-]+)(?::[^`]*)?`", section))
        for path in sources():
            with self.subTest(path):
                self.assertEqual(raised_reasons(path) - listed, set())

    def test_every_upstream_failure_can_be_audited(self):
        """A dispatched call whose failure reason the audit schema refuses could never record its outcome."""
        seen = set()
        for path in sources():
            if os.sep + "adapters" + os.sep in path or path.endswith("gh_read_executor.py"):
                seen |= raised_reasons(path)
        self.assertGreater(len(seen), 15)
        named = {r for r in seen if r in ("not-signed-in",)}
        for reason in sorted(seen):
            with self.subTest(reason):
                value = reason + ":gmail" if reason in named else reason
                self.assertTrue(audit._fields_ok("call_outcome", dict(
                    task_id="t20261202174352-39d6cd04", call_id="a" * 32, decision="failed", reason=value)))

    def test_one_directory_and_group_per_socket(self):
        specs = paths.SOCKETS
        self.assertEqual(set(specs), {"mint", "owner", "start", "gh_read", "checkpoint"})
        self.assertEqual(len({s.directory for s in specs.values()}), len(specs))
        self.assertEqual(len({s.group for s in specs.values()}), len(specs))
        row = {"mint": ("cortadosbroker", "cortadosmint", "cortadosrunner"),
               "owner": ("cortadosbroker", "cortadosadmin", "cortadosadmin"),
               "start": ("cortadosrunner", "cortadossubmit", "owner"),
               "gh_read": ("owner", "cortadosghread", "cortadosbroker"),
               "checkpoint": ("root", "cortadosbroker", "cortadosbroker")}
        doc = read("docs", "CONNECTOR-BROKER.md")
        table = doc[doc.index("### 4.3 The sockets"):doc.index("## 5. Policy")]
        for kind, spec in specs.items():
            with self.subTest(kind):
                self.assertEqual((spec.owner, spec.group, spec.peer), row[kind])
                self.assertIn("`%s/%s`" % (spec.directory, spec.name), table)
                owner = "<owner>" if spec.owner == "owner" else spec.owner
                self.assertIn("`%s:%s` 0750" % (owner, spec.group), table)
        # No principal but the two ends of a socket is in a position to reach it.
        self.assertNotEqual(specs["mint"].peer, specs["owner"].peer)

    def test_example_switch_is_off_and_names_the_design_path(self):
        switch = json.loads(read("tables", "connector-broker.example.json"))
        self.assertIs(switch["enabled"], False)
        spec = paths.SOCKETS["start"]
        self.assertEqual(switch["start_socket"], spec.directory + "/" + spec.name)

    def test_nothing_is_wired_into_the_router(self):
        """Stages 2a and 2b ship as a library: no provider, child-task, hook or script code imports the broker."""
        hits = []
        files = [p for base in ("cortados_router", "scripts", "bin", "integrations")
                 for p in glob.glob(os.path.join(REPO, base, "**", "*"), recursive=True) if os.path.isfile(p)]
        self.assertGreater(len(files), 50)
        for path in files:
            if path.startswith(BROKER + os.sep) or not path.endswith((".py", ".sh", ".json", ".plist")):
                continue
            with open(path, encoding="utf-8", errors="replace") as f:
                if re.search(r"cortados_router[./]broker|from \.+ ?import broker|import_module\(.*broker|"
                             r"from \.+broker", f.read()):
                    hits.append(os.path.relpath(path, REPO))
        self.assertEqual(hits, [])

    def test_no_operation_returns_a_stored_value(self):
        for schema in (sockets.MINT_SCHEMA, sockets.OWNER_SCHEMA, sockets.GH_READ_SCHEMA):
            for op in schema:
                self.assertNotRegex(op, r"secret_(get|show|export|read)|release|env")


if __name__ == "__main__":
    unittest.main()
