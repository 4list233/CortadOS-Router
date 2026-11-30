"""Fake-only text bridge acceptance tests."""
import json
import unittest
from cortados_router.provider import text_tools as t


TOOLS = [{"name": "read", "description": "Read", "input_schema": {
    "type": "object", "required": ["path"], "properties": {"path": {"type": "string"}}}}]


class TextToolsTests(unittest.TestCase):
    def test_text(self):
        self.assertEqual(t.parse_reply('{"text":"ok","tool_calls":[]}', []),
                         ([{"type": "text", "text": "ok"}], "end_turn"))

    def test_bad_replies(self):
        for reply in ["", "oops", "[]", "{}", '{"text":1,"tool_calls":[]}',
                      '{"text":"","tool_calls":{}}', '{"text":"","tool_calls":[]}',
                      '{"text":"x","tool_calls":[],"extra":0}']:
            with self.subTest(reply=reply), self.assertRaises(t.ReplyFormatError):
                t.parse_reply(reply, TOOLS)
