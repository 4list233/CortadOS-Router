"""Shared fixtures for the connector broker's stage 2c tests (#76): a real audit log on throwaway state, a manifest
covering every kind and class, fake adapters. Nothing here opens a connector, a socket outside a temp dir or the network.
"""
import copy
import json
import os

from cortados_router.broker import audit
from tests.test_connector_broker_audit import TASK, UID, BrokerAuditBase

TASK2 = "t20261202174352-39d6cd05"
RUNNER_UID, ADMIN_UID, OWNER_UID, BROKER_UID = 601, 602, 501, UID
RUNNER = {"role": "runner", "uid": RUNNER_UID}
ADMIN = {"role": "owner", "uid": ADMIN_UID}
TAILNET_IP = "100.101.102.103"
PEER_IP = "100.90.1.2"


def tool(name, cls, risk=None, targets=None):
    entry = {"name": name, "class": cls}
    if risk:
        entry["risk"] = risk
    if targets:
        entry["targets"] = list(targets)
    return entry


MANIFEST = {"version": 2, "servers": [
    {"name": "gmail", "adapter": "mcp_http", "kind": "email", "confirm": "always", "url": "https://mail.example.invalid/mcp",
     "tools": [tool("read_inbox", "read"), tool("draft", "write", targets=["to"]),
               tool("send", "outward", targets=["to"]), tool("delete", "outward", "destructive"),
               tool("buy", "outward", "spend", targets=["item"])]},
    {"name": "slack", "adapter": "mcp_http", "kind": "slack", "confirm": "always", "url": "https://slack.example.invalid/mcp",
     "tools": [tool("read_channel", "read"), tool("post_message", "outward", targets=["channel"]),
               tool("edit_message", "write", targets=["channel"]), tool("react", "write")]},
    {"name": "drive", "adapter": "mcp_http", "kind": "google-drive", "confirm": "always",
     "url": "https://drive.example.invalid/mcp",
     "tools": [tool("list_files", "read"), tool("upload", "write", targets=["folder_id"])]},
    {"name": "tracker", "adapter": "mcp_http", "kind": "other", "confirm": "always",
     "url": "https://tracker.example.invalid/mcp",
     "tools": [tool("get", "read"), tool("update", "write", targets=["id"])]},
    {"name": "notes", "adapter": "mcp_http", "kind": "notes", "content": "owner", "url": "https://notes.example.invalid/mcp",
     "tools": [tool("list", "read"), tool("update", "write"), tool("publish", "outward", targets=["page"])]},
    {"name": "calendar", "adapter": "mcp_http", "kind": "calendar", "url": "https://cal.example.invalid/mcp",
     "tools": [tool("events", "read"), tool("add", "write")]},
]}


def manifest():
    return copy.deepcopy(MANIFEST)


class FakeUpstream:
    """One (server, task) upstream; records every message it is sent."""

    def __init__(self, server, task_id, sent, results):
        self.server, self.task_id, self.sent, self.results = server, task_id, sent, results
        self.revoked = False

    def request(self, message):
        self.sent.append((self.server, self.task_id, copy.deepcopy(message)))
        method = message.get("method")
        if method == "initialize":
            return {"jsonrpc": "2.0", "id": message.get("id"), "result": {"protocolVersion": "2025-06-18",
                                                                          "capabilities": {"tools": {}}}}
        if "id" not in message:
            return None
        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": message["id"], "result": {"tools": [{"name": "read_inbox"}]}}
        result = self.results.get((self.server, message.get("params", {}).get("name")))
        if isinstance(result, Exception):
            raise result
        return {"jsonrpc": "2.0", "id": message["id"],
                "result": result or {"content": [{"type": "text", "text": "done"}]}}

    def revoke(self):
        self.revoked = True


class FakeAdapters:
    def __init__(self):
        self.sent, self.results, self.made = [], {}, []

    def __call__(self, entry, task_id):
        upstream = FakeUpstream(entry["name"], task_id, self.sent, self.results)
        self.made.append(upstream)
        return upstream

    def calls(self):
        return [(s, t, m["params"]["name"], m["params"].get("arguments"))
                for s, t, m in self.sent if m.get("method") == "tools/call"]


class Stage2cBase(BrokerAuditBase):
    """A started audit log on throwaway state; `self.log`."""

    def setUp(self):
        super().setUp()
        self.init()
        self.log = self.start()

    def audit_text(self):
        out = b""
        for name in sorted(os.listdir(self.audit_dir())):
            if name.endswith(".jsonl"):
                with open(os.path.join(self.audit_dir(), name), "rb") as f:
                    out += f.read()
        return out.decode("utf-8")

    def events_of(self, event, **match):
        return [r for r in self.records() if r["event"] == event and all(r.get(k) == v for k, v in match.items())]

    def mint_request(self, task=TASK, servers=("gmail",), life=3600.0, **kw):
        req = {"op": "mint", "task_id": task, "tier": "owner-unattended", "servers": list(servers),
               "expires_at": self.clock.wall() + life, "origin": "owner", "listener": "relay"}
        req.update(kw)
        return req


def dumps(value):
    return json.dumps(value, sort_keys=True)


__all__ = ["TASK", "TASK2", "RUNNER", "ADMIN", "RUNNER_UID", "ADMIN_UID", "OWNER_UID", "BROKER_UID", "TAILNET_IP",
           "PEER_IP", "MANIFEST", "manifest", "FakeAdapters", "Stage2cBase", "audit", "dumps"]
