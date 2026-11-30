"""Unit tests for the anthropic-api lane executor (cortados_router/provider/anthropic_proxy.py). No live API: the
upstream is a fake opener. serve() does no accounting now — it returns the captured usage for the caller to settle."""
import http.client
import io
import json
import threading
import time
import unittest
import urllib.error
from unittest import mock

from cortados_router.provider import anthropic_proxy as ap


class FakeResp:
    def __init__(self, *, body=b"", chunks=None, read_exc=None, raise_after_chunks=None, close_exc=None):
        self._body, self._chunks = body, chunks
        self._read_exc, self._raise_after_chunks, self._close_exc = read_exc, raise_after_chunks, close_exc
    def __enter__(self):
        return self
    def __exit__(self, *a):
        return False
    def read(self):
        if self._read_exc is not None:
            raise self._read_exc
        return self._body
    def __iter__(self):
        for c in (self._chunks or []):
            yield c
        if self._raise_after_chunks is not None:
            raise self._raise_after_chunks   # upstream read fault AFTER the chunks were delivered
    def close(self):
        if self._close_exc is not None:
            raise self._close_exc


class FakeHandler:
    def __init__(self, fail_write_after=None):
        self.status = None
        self.headers = {}
        self.wfile = _Wfile(fail_write_after)
        self.close_connection = False
    def send_response(self, code):
        self.status = code
    def send_header(self, k, v):
        self.headers[k] = v
    def end_headers(self):
        pass


class _Wfile:
    def __init__(self, fail_after=None):
        self.buf = io.BytesIO()
        self._fail_after = fail_after
        self._writes = 0
    def write(self, b):
        self._writes += 1
        if self._fail_after is not None and self._writes > self._fail_after:
            raise OSError("client gone")
        self.buf.write(b)
    def flush(self):
        pass


class TestOrigin(unittest.TestCase):
    def test_build_upstream_rejects_non_anthropic_or_insecure(self):
        for bad in ("http://api.anthropic.com", "https://evil.example.com", "https://api.anthropic.com.evil.com"):
            with self.assertRaises(ValueError):
                ap.build_upstream({"model": "x"}, "claude-opus-5-5", "sk", base=bad)

    def test_build_upstream_accepts_the_anthropic_origin(self):
        url, data, headers = ap.build_upstream({"model": "cortados", "betas": ["b1"]}, "claude-opus-5-5", "sk",
                                               base="https://api.anthropic.com")
        self.assertTrue(url.startswith("https://api.anthropic.com/v1/messages"))
        self.assertEqual(json.loads(data)["model"], "claude-opus-5-5")
        self.assertEqual(headers["x-api-key"], "sk")
        self.assertEqual(headers["anthropic-beta"], "b1")

    def test_the_tls_layer_verifies_the_anthropic_certificate_and_name(self):
        import socket as so
        import ssl
        raw = so.socket()
        try:
            tls = ap._tls_wrap(raw, ap.ALLOWED_HOST)
            self.assertIsInstance(tls, ssl.SSLSocket)
            self.assertEqual(tls.server_hostname, ap.ALLOWED_HOST)
            self.assertEqual(tls.context.verify_mode, ssl.CERT_REQUIRED)
            self.assertTrue(tls.context.check_hostname)
        finally:
            raw.close()


class TestServe(unittest.TestCase):
    def test_nonstream_returns_completed_usage_and_relays_body(self):
        msg = {"id": "m1", "type": "message", "usage": {"input_tokens": 1000, "output_tokens": 7}}
        h = FakeHandler()
        usage, outcome = ap.serve(h, {"model": "cortados"}, "claude-opus-5-5", 0.0, key="sk",
                                  urlopen=lambda req, timeout=0: FakeResp(body=json.dumps(msg).encode()))
        self.assertEqual(h.status, 200)
        self.assertEqual(json.loads(h.wfile.buf.getvalue())["id"], "m1")
        self.assertEqual(usage["output_tokens"], 7)
        self.assertEqual(outcome, "completed")

    def test_stream_completed_when_message_stop_seen(self):
        chunks = [
            b'data: {"type":"message_start","message":{"usage":{"input_tokens":1000}}}\n\n',
            b'data: {"type":"message_delta","usage":{"output_tokens":5}}\n\n',
            b'event: message_stop\ndata: {"type":"message_stop"}\n\n',
        ]
        h = FakeHandler()
        usage, outcome = ap.serve(h, {"model": "cortados", "stream": True}, "claude-opus-5-5", 0.0, key="sk",
                                  urlopen=lambda req, timeout=0: FakeResp(chunks=chunks))
        self.assertEqual(usage.get("output_tokens"), 5)
        self.assertEqual(outcome, "completed")

    def test_stream_message_stop_substring_in_text_is_not_completion(self):
        # a text delta that merely CONTAINS the string "message_stop", then the upstream ends with no terminal
        # event -> must stay "unknown" (the old substring check wrongly settled this as completed)
        chunks = [
            b'data: {"type":"message_start","message":{"usage":{"input_tokens":1000}}}\n\n',
            b'data: {"type":"content_block_delta","delta":{"type":"text_delta","text":"the event is message_stop"}}\n\n',
            b'data: {"type":"message_delta","usage":{"output_tokens":5}}\n\n',
        ]
        h = FakeHandler()
        usage, outcome = ap.serve(h, {"model": "cortados", "stream": True}, "claude-opus-5-5", 0.0, key="sk",
                                  urlopen=lambda req, timeout=0: FakeResp(chunks=chunks))
        self.assertEqual(usage.get("output_tokens"), 5)
        self.assertEqual(outcome, "unknown")   # no parsed message_stop event -> conservative

    def test_stream_disconnect_is_unknown_with_captured_usage(self):
        chunks = [
            b'data: {"type":"message_start","message":{"usage":{"input_tokens":1000}}}\n\n',
            b'data: {"type":"message_delta","usage":{"output_tokens":5}}\n\n',
        ]
        # the write fails after the FIRST chunk; usage is captured but the turn did not terminate -> unknown
        h = FakeHandler(fail_write_after=1)
        usage, outcome = ap.serve(h, {"model": "cortados", "stream": True}, "claude-opus-5-5", 0.0, key="sk",
                                  urlopen=lambda req, timeout=0: FakeResp(chunks=chunks))
        self.assertEqual(usage.get("input_tokens"), 1000)
        self.assertEqual(outcome, "unknown")

    def test_stream_completed_survives_a_late_client_write_failure(self):
        # writes 1-2 succeed; the write of the message_stop chunk fails. message_stop was parsed first, so the full
        # turn was received and billed -> "completed", not downgraded to "unknown" by the client disconnect.
        chunks = [
            b'data: {"type":"message_start","message":{"usage":{"input_tokens":1000}}}\n\n',
            b'data: {"type":"message_delta","usage":{"output_tokens":5}}\n\n',
            b'event: message_stop\ndata: {"type":"message_stop"}\n\n',
        ]
        h = FakeHandler(fail_write_after=2)
        usage, outcome = ap.serve(h, {"model": "cortados", "stream": True}, "claude-opus-5-5", 0.0, key="sk",
                                  urlopen=lambda req, timeout=0: FakeResp(chunks=chunks))
        self.assertEqual(outcome, "completed")
        self.assertEqual(usage.get("output_tokens"), 5)

    def test_nonstream_completed_survives_a_client_write_failure(self):
        msg = {"id": "m1", "type": "message", "usage": {"input_tokens": 1000, "output_tokens": 7}}
        h = FakeHandler(fail_write_after=0)   # the body write fails outright
        usage, outcome = ap.serve(h, {"model": "cortados"}, "claude-opus-5-5", 0.0, key="sk",
                                  urlopen=lambda req, timeout=0: FakeResp(body=json.dumps(msg).encode()))
        self.assertEqual(outcome, "completed")   # a full response was received and billed regardless
        self.assertEqual(usage.get("output_tokens"), 7)

    def test_http_error_stays_rejected_even_if_relay_write_fails(self):
        err = urllib.error.HTTPError("u", 400, "Bad", {"content-type": "application/json"}, io.BytesIO(b'{"error":"x"}'))
        h = FakeHandler(fail_write_after=0)
        usage, outcome = ap.serve(h, {"model": "cortados"}, "claude-opus-5-5", 0.0, key="sk",
                                  urlopen=mock.Mock(side_effect=err))
        self.assertEqual((usage, outcome), ({}, "rejected"))   # the API rejected it; a failed relay does not bill it

    def test_a_rejected_credit_key_is_not_relayed_as_the_clients_401(self):
        # 2026-11-29 (task t20261129215923-7052189a): the API's 401 for the provider's credit key reached Claude Code
        # as-is and read as its own "Invalid API key". Now: a retryable 503 naming the lane, the key held off.
        from cortados_router import api_credits
        api_credits.clear_key_rejections()
        self.addCleanup(api_credits.clear_key_rejections)
        body = b'{"type":"error","error":{"type":"authentication_error","message":"invalid x-api-key"}}'
        err = urllib.error.HTTPError("u", 401, "Unauthorized", {"content-type": "application/json"}, io.BytesIO(body))
        h = FakeHandler()
        usage, outcome = ap.serve(h, {"model": "cortados"}, "claude-opus-5-5", 0.0, key="sk-rejected",
                                  urlopen=mock.Mock(side_effect=err))
        self.assertEqual((usage, outcome), ({}, "rejected"))              # nothing billed
        self.assertEqual(h.status, 503)
        sent = json.loads(h.wfile.buf.getvalue())
        self.assertEqual(sent["error"]["type"], "overloaded_error")
        self.assertIn("credit lane's key", sent["error"]["message"])
        self.assertNotIn("x-api-key", sent["error"]["message"])
        self.assertNotIn("sk-rejected", h.wfile.buf.getvalue().decode())
        self.assertIn("HTTP 401", api_credits.key_rejection("sk-rejected"))
        self.assertIsNone(api_credits.key_rejection("sk-another-key"))

    def test_other_api_errors_do_not_hold_the_key(self):
        from cortados_router import api_credits
        api_credits.clear_key_rejections()
        self.addCleanup(api_credits.clear_key_rejections)
        for code in (400, 403, 429, 529):
            err = urllib.error.HTTPError("u", code, "x", {"content-type": "application/json"}, io.BytesIO(b'{"error":"x"}'))
            h = FakeHandler()
            ap.serve(h, {"model": "cortados"}, "claude-opus-5-5", 0.0, key="sk", urlopen=mock.Mock(side_effect=err))
            self.assertEqual(h.status, code)                                # relayed as before
        self.assertIsNone(api_credits.key_rejection("sk"))

    def test_stream_upstream_read_fault_after_message_stop_stays_completed(self):
        # all SSE events (incl. message_stop) arrive, THEN the upstream read raises -> the parsed terminal state is
        # kept, so the turn settles as completed with its real usage, not the conservative full reservation.
        chunks = [
            b'data: {"type":"message_start","message":{"usage":{"input_tokens":1000}}}\n\n',
            b'data: {"type":"message_delta","usage":{"output_tokens":5}}\n\n',
            b'event: message_stop\ndata: {"type":"message_stop"}\n\n',
        ]
        h = FakeHandler()
        usage, outcome = ap.serve(h, {"model": "cortados", "stream": True}, "claude-opus-5-5", 0.0, key="sk",
                                  urlopen=lambda req, timeout=0: FakeResp(chunks=chunks, raise_after_chunks=ConnectionResetError("reset")))
        self.assertEqual(outcome, "completed")
        self.assertEqual(usage.get("output_tokens"), 5)

    def test_stream_upstream_read_fault_before_completion_is_unknown(self):
        # usage arrives but no terminal event; an IncompleteRead then ends the stream -> unknown, usage preserved
        chunks = [b'data: {"type":"message_start","message":{"usage":{"input_tokens":100000}}}\n\n']
        h = FakeHandler()
        usage, outcome = ap.serve(h, {"model": "cortados", "stream": True}, "claude-opus-5-5", 0.0, key="sk",
                                  urlopen=lambda req, timeout=0: FakeResp(chunks=chunks, raise_after_chunks=http.client.IncompleteRead(b"")))
        self.assertEqual(outcome, "unknown")
        self.assertEqual(usage.get("input_tokens"), 100000)

    def test_nonstream_malformed_body_is_unknown_not_completed_zero(self):
        # a truncated 200 body cannot be parsed -> the turn's real cost is unreadable, so keep it "unknown"
        # (conservative full reservation) rather than settling completed-for-zero.
        h = FakeHandler()
        usage, outcome = ap.serve(h, {"model": "cortados"}, "claude-opus-5-5", 0.0, key="sk",
                                  urlopen=lambda req, timeout=0: FakeResp(body=b'{"type":"message","usage":{"input_tokens":1000'))
        self.assertEqual((usage, outcome), ({}, "unknown"))

    def test_nonstream_message_without_usage_is_unknown(self):
        h = FakeHandler()
        usage, outcome = ap.serve(h, {"model": "cortados"}, "claude-opus-5-5", 0.0, key="sk",
                                  urlopen=lambda req, timeout=0: FakeResp(body=json.dumps({"type": "message", "id": "m"}).encode()))
        self.assertEqual((usage, outcome), ({}, "unknown"))

    def test_nonstream_upstream_read_fault_is_unknown(self):
        h = FakeHandler()
        usage, outcome = ap.serve(h, {"model": "cortados"}, "claude-opus-5-5", 0.0, key="sk",
                                  urlopen=lambda req, timeout=0: FakeResp(read_exc=http.client.IncompleteRead(b"")))
        self.assertEqual((usage, outcome), ({}, "unknown"))

    def test_http_error_body_read_fault_stays_rejected(self):
        # the error body declares more bytes than it supplies; reading it raises, but the turn was still REJECTED
        err = urllib.error.HTTPError("u", 400, "Bad", {"content-type": "application/json"},
                                     io.BufferedReader(io.BytesIO(b'{"error"')))
        err.read = mock.Mock(side_effect=http.client.IncompleteRead(b'{"error"'))
        h = FakeHandler()
        usage, outcome = ap.serve(h, {"model": "cortados"}, "claude-opus-5-5", 0.0, key="sk",
                                  urlopen=mock.Mock(side_effect=err))
        self.assertEqual((usage, outcome), ({}, "rejected"))

    def test_response_close_fault_does_not_mask_the_outcome(self):
        msg = {"id": "m1", "type": "message", "usage": {"input_tokens": 1000, "output_tokens": 7}}
        h = FakeHandler()
        usage, outcome = ap.serve(h, {"model": "cortados"}, "claude-opus-5-5", 0.0, key="sk",
                                  urlopen=lambda req, timeout=0: FakeResp(body=json.dumps(msg).encode(), close_exc=OSError("close")))
        self.assertEqual(outcome, "completed")
        self.assertEqual(usage.get("output_tokens"), 7)

    def test_invalid_outbound_header_is_rejected_before_dispatch(self):
        # a client-supplied beta with CRLF is caught by pre-validation; nothing is dispatched and the injected value
        # is not echoed back to the client
        called = []
        def must_not_dispatch(req, timeout=0):
            called.append(1)
            raise AssertionError("must not dispatch")
        h = FakeHandler()
        usage, outcome = ap.serve(h, {"model": "cortados", "betas": ["bad\r\nx-injected: true"]}, "claude-opus-5-5", 0.0,
                                  key="sk", urlopen=must_not_dispatch)
        self.assertEqual((usage, outcome), ({}, "rejected"))
        self.assertEqual(h.status, 400)
        self.assertEqual(called, [])                                   # never sent
        self.assertNotIn(b"x-injected", h.wfile.buf.getvalue())        # injected value not reflected

    def test_malformed_credit_key_is_not_echoed_to_the_client(self):
        h = FakeHandler()
        usage, outcome = ap.serve(h, {"model": "cortados"}, "claude-opus-5-5", 0.0,
                                  key="sk-ant-SECRET\r\nwrapped", urlopen=lambda req, timeout=0: None)
        self.assertEqual(outcome, "rejected")
        body = h.wfile.buf.getvalue()
        self.assertNotIn(b"SECRET", body)                              # the credit key value is never disclosed
        self.assertIn(b"x-api-key", body)                             # only the header NAME is reported

    def test_post_dispatch_opener_error_is_unknown_not_rejected(self):
        # a failure raised by the opener AFTER headers validated (e.g. response-header parse) -> dispatch uncertain,
        # so "unknown" (conservative full reservation), never a $0 rejection
        def opener_raises(req, timeout=0):
            raise UnicodeError("bad response header")   # a ValueError subclass, as the stdlib raises
        h = FakeHandler()
        usage, outcome = ap.serve(h, {"model": "cortados"}, "claude-opus-5-5", 0.0, key="sk", urlopen=opener_raises)
        self.assertEqual((usage, outcome), ({}, "unknown"))

    def test_stream_null_usage_is_unknown_not_completed_zero(self):
        chunks = [
            b'data: {"type":"message_start","message":{"usage":{"input_tokens":null,"output_tokens":null}}}\n\n',
            b'data: {"type":"message_delta","usage":{"output_tokens":null}}\n\n',
            b'event: message_stop\ndata: {"type":"message_stop"}\n\n',
        ]
        h = FakeHandler()
        usage, outcome = ap.serve(h, {"model": "cortados", "stream": True}, "claude-opus-5-5", 0.0, key="sk",
                                  urlopen=lambda req, timeout=0: FakeResp(chunks=chunks))
        self.assertEqual(outcome, "unknown")   # parsed message_stop but no usable usage -> conservative

    def test_nonstream_null_usage_counts_is_unknown(self):
        body = json.dumps({"type": "message", "usage": {"input_tokens": None, "output_tokens": None}}).encode()
        h = FakeHandler()
        usage, outcome = ap.serve(h, {"model": "cortados"}, "claude-opus-5-5", 0.0, key="sk",
                                  urlopen=lambda req, timeout=0: FakeResp(body=body))
        self.assertEqual((usage, outcome), ({}, "unknown"))   # non-empty usage but no usable counts -> conservative

    def test_nonstream_zero_usage_counts_is_completed(self):
        body = json.dumps({"type": "message", "usage": {"input_tokens": 0, "output_tokens": 0}}).encode()
        h = FakeHandler()
        usage, outcome = ap.serve(h, {"model": "cortados"}, "claude-opus-5-5", 0.0, key="sk",
                                  urlopen=lambda req, timeout=0: FakeResp(body=body))
        self.assertEqual(outcome, "completed")   # legitimate zero counts are usable

    def test_stream_malformed_event_after_message_stop_keeps_completed(self):
        chunks = [
            b'data: {"type":"message_start","message":{"usage":{"input_tokens":1000}}}\n\n',
            b'data: {"type":"message_delta","usage":{"output_tokens":5}}\n\n',
            b'event: message_stop\ndata: {"type":"message_stop"}\n\n',
            b'data: []\n\n',   # a well-formed JSON non-object must not raise and discard the known completion
        ]
        h = FakeHandler()
        usage, outcome = ap.serve(h, {"model": "cortados", "stream": True}, "claude-opus-5-5", 0.0, key="sk",
                                  urlopen=lambda req, timeout=0: FakeResp(chunks=chunks))
        self.assertEqual(outcome, "completed")
        self.assertEqual(usage.get("output_tokens"), 5)

    def test_has_usable_usage(self):
        self.assertTrue(ap.has_usable_usage({"input_tokens": 0, "output_tokens": 0}))               # legit zeros
        self.assertTrue(ap.has_usable_usage({"input_tokens": 10, "output_tokens": 7, "cache_read_input_tokens": 3}))
        self.assertFalse(ap.has_usable_usage({"input_tokens": 10}))                                 # output missing
        self.assertFalse(ap.has_usable_usage({"input_tokens": None, "output_tokens": 0}))           # input null, cost unknown
        self.assertFalse(ap.has_usable_usage({"input_tokens": -1, "output_tokens": -1}))            # negative
        self.assertFalse(ap.has_usable_usage({"input_tokens": 10, "output_tokens": 7, "cache_read_input_tokens": None}))  # bad optional
        self.assertFalse(ap.has_usable_usage({"input_tokens": True, "output_tokens": 1}))           # bool is not a count
        self.assertFalse(ap.has_usable_usage({"speed": "standard"}))
        self.assertFalse(ap.has_usable_usage({}))
        self.assertFalse(ap.has_usable_usage(None))

    def test_nonstream_partial_usage_is_unknown(self):
        body = json.dumps({"type": "message", "usage": {"input_tokens": None, "output_tokens": 0}}).encode()
        h = FakeHandler()
        usage, outcome = ap.serve(h, {"model": "cortados"}, "claude-opus-5-5", 0.0, key="sk",
                                  urlopen=lambda req, timeout=0: FakeResp(body=body))
        self.assertEqual((usage, outcome), ({}, "unknown"))   # input cost unknown -> not a completed $0

    def test_stream_null_final_output_delta_overrides_initial_is_unknown(self):
        # message_start carries an initial output_tokens:1; the final message_delta nulls it -> the real final count
        # is unknown, so settle "unknown", NOT a completed charge on the stale initial 1.
        chunks = [
            b'data: {"type":"message_start","message":{"usage":{"input_tokens":1000,"output_tokens":1}}}\n\n',
            b'data: {"type":"message_delta","usage":{"output_tokens":null}}\n\n',
            b'event: message_stop\ndata: {"type":"message_stop"}\n\n',
        ]
        h = FakeHandler()
        usage, outcome = ap.serve(h, {"model": "cortados", "stream": True}, "claude-opus-5-5", 0.0, key="sk",
                                  urlopen=lambda req, timeout=0: FakeResp(chunks=chunks))
        self.assertEqual(outcome, "unknown")

    def test_stream_missing_final_output_delta_is_unknown(self):
        # message_stop but NO message_delta carrying the final output -> only the start estimate exists -> unknown
        chunks = [
            b'data: {"type":"message_start","message":{"usage":{"input_tokens":1000,"output_tokens":1}}}\n\n',
            b'event: message_stop\ndata: {"type":"message_stop"}\n\n',
        ]
        h = FakeHandler()
        usage, outcome = ap.serve(h, {"model": "cortados", "stream": True}, "claude-opus-5-5", 0.0, key="sk",
                                  urlopen=lambda req, timeout=0: FakeResp(chunks=chunks))
        self.assertEqual(outcome, "unknown")

    def test_stream_partial_usage_is_unknown(self):
        chunks = [
            b'data: {"type":"message_start","message":{"usage":{"input_tokens":null,"output_tokens":0}}}\n\n',
            b'event: message_stop\ndata: {"type":"message_stop"}\n\n',
        ]
        h = FakeHandler()
        usage, outcome = ap.serve(h, {"model": "cortados", "stream": True}, "claude-opus-5-5", 0.0, key="sk",
                                  urlopen=lambda req, timeout=0: FakeResp(chunks=chunks))
        self.assertEqual(outcome, "unknown")

    def test_prebuild_origin_error_is_a_zero_charge_rejection(self):
        # a misconfigured upstream makes build_upstream raise BEFORE dispatch -> rejected (settle 0), never "unknown"
        h = FakeHandler()
        with mock.patch("cortados_router.provider.anthropic_proxy.build_upstream",
                        side_effect=ValueError("anthropic-api lane refuses a non-Anthropic/insecure upstream")):
            usage, outcome = ap.serve(h, {"model": "cortados"}, "claude-opus-5-5", 0.0, key="sk",
                                      urlopen=lambda req, timeout=0: FakeResp(body=b"{}"))
        self.assertEqual((usage, outcome), ({}, "rejected"))
        self.assertEqual(h.status, 400)

    def test_http_error_is_relayed_and_rejected(self):
        err = urllib.error.HTTPError("u", 400, "Bad", {"content-type": "application/json"}, io.BytesIO(b'{"error":"x"}'))
        h = FakeHandler()
        usage, outcome = ap.serve(h, {"model": "cortados"}, "claude-opus-5-5", 0.0, key="sk",
                                  urlopen=mock.Mock(side_effect=err))
        self.assertEqual(h.status, 400)
        self.assertEqual((usage, outcome), ({}, "rejected"))   # the API rejected it -> nothing to settle

    def test_an_upstream_rejection_is_logged_with_status_and_type_only(self):
        # #162: the lane's every call was rejected for days and the log showed only "reserved"
        sent = {"type": "error", "error": {"type": "invalid_request_error",
                                           "message": "secret-ish account detail sk-ant-XYZ"}}
        err = urllib.error.HTTPError("u", 400, "Bad", {"content-type": "application/json"},
                                     io.BytesIO(json.dumps(sent).encode()))
        with self.assertLogs("cortados.provider.anthropic_proxy", "WARNING") as logs:
            _, outcome = ap.serve(FakeHandler(), {"model": "cortados"}, "claude-opus-5-5", 0.0, key="sk",
                                  urlopen=mock.Mock(side_effect=err))
        self.assertEqual(outcome, "rejected")
        line = "\n".join(logs.output)
        self.assertIn("upstream rejected the request (HTTP 400, invalid_request_error)", line)
        self.assertNotIn("account detail", line)
        self.assertNotIn("sk-ant", line)

    def test_an_error_type_that_is_not_an_identifier_is_logged_as_unknown(self):
        for raw in (b"<html>", b'{"error": {"type": "x\\ny"}}', b'{"error": "flat"}', None, b"[]"):
            self.assertEqual(ap.upstream_error_type(raw), "unknown", raw)
        self.assertEqual(ap.upstream_error_type(b'{"error": {"type": "rate_limit_error"}}'), "rate_limit_error")


class TestModelSuffix(unittest.TestCase):
    """A revealing client's api/ response names the upstream's real model plus the credit window's % left; without
    model_suffix the relayed bytes are exactly the upstream's."""
    MSG = {"id": "m1", "type": "message", "model": "claude-opus-5-5", "usage": {"input_tokens": 1000, "output_tokens": 7}}
    CHUNKS = [
        b'event: message_start\ndata: {"type":"message_start","message":{"model":"claude-opus-5-5","usage":{"input_tokens":1000}}}\n\n',
        b'data: {"type":"message_delta","usage":{"output_tokens":5}}\n\n',
        b'event: message_stop\ndata: {"type":"message_stop"}\n\n',
    ]

    def run_serve(self, stream, **kw):
        h = FakeHandler()
        src = FakeResp(chunks=self.CHUNKS) if stream else FakeResp(body=json.dumps(self.MSG).encode())
        usage, outcome = ap.serve(h, {"model": "api", "stream": stream}, "claude-opus-5-5", 0.0, key="sk",
                                  urlopen=lambda req, timeout=0: src, **kw)
        return h.wfile.buf.getvalue(), usage, outcome

    def test_nonstream_suffix(self):
        raw, usage, outcome = self.run_serve(False, model_suffix=" · 60% left")
        self.assertEqual(json.loads(raw)["model"], "claude-opus-5-5 · 60% left")
        self.assertEqual((usage["output_tokens"], outcome), (7, "completed"))   # billing reads the upstream as sent

    def test_stream_suffix_on_message_start_only(self):
        raw, usage, outcome = self.run_serve(True, model_suffix=" · 60% left")
        events = [json.loads(l[6:]) for l in raw.decode().splitlines() if l.startswith("data: ")]
        self.assertEqual(events[0]["message"]["model"], "claude-opus-5-5 · 60% left")
        self.assertEqual(raw.split(b"\n\n", 1)[1], b"".join(self.CHUNKS).split(b"\n\n", 1)[1])   # the rest untouched
        self.assertEqual((usage.get("output_tokens"), outcome), (5, "completed"))

    def test_without_a_suffix_the_relay_is_byte_identical(self):
        self.assertEqual(self.run_serve(False)[0], json.dumps(self.MSG).encode())
        self.assertEqual(self.run_serve(True)[0], b"".join(self.CHUNKS))


class TestRoutedConversation(unittest.TestCase):
    """#114: a routed conversation on the API lane: the response names the model the client asked for (echo_model),
    the answer's blocks are rebuilt (reply), and commit runs before the terminal bytes reach the client."""
    CHUNKS = [
        b'event: message_start\ndata: {"type":"message_start","message":{"model":"claude-sonnet-5","usage":{"input_tokens":10}}}\n\n',
        b'data: {"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}\n\n',
        b'data: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"hel"}}\n\n',
        b'data: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"lo"}}\n\n',
        b'data: {"type":"content_block_start","index":1,"content_block":{"type":"tool_use","id":"tu_1","name":"Read","input":{}}}\n\n',
        b'data: {"type":"message_delta","usage":{"output_tokens":5}}\n\n',
        b'event: message_stop\ndata: {"type":"message_stop"}\n\n',
    ]

    def test_stream_echo_reply_and_commit_before_the_terminal_event(self):
        h = FakeHandler()
        reply, seen = [], []
        commit = lambda blocks: seen.append((list(blocks), h.wfile.buf.getvalue()))
        usage, outcome = ap.serve(h, {"stream": True}, "claude-sonnet-5", 0.0, key="sk", echo_model="cortados",
                                  reply=reply, commit=commit, urlopen=lambda req, timeout=0: FakeResp(chunks=self.CHUNKS))
        self.assertEqual(outcome, "completed")
        self.assertEqual([b.get("type") for b in reply], ["text", "tool_use"])
        self.assertEqual(reply[0]["text"], "hello")
        self.assertEqual(len(seen), 1)
        self.assertNotIn(b"message_stop", seen[0][1])              # committed before the client saw the end
        raw = h.wfile.buf.getvalue()
        self.assertIn(b"message_stop", raw)
        first = json.loads(raw.decode().split("data: ", 1)[1].split("\n", 1)[0])
        self.assertEqual(first["message"]["model"], "cortados")      # the client's own model name

    def test_nonstream_echo_reply_and_commit(self):
        msg = {"id": "m", "type": "message", "model": "claude-sonnet-5", "content": [{"type": "text", "text": "hi"}],
               "usage": {"input_tokens": 3, "output_tokens": 1}}
        h, reply, seen = FakeHandler(), [], []
        usage, outcome = ap.serve(h, {}, "claude-sonnet-5", 0.0, key="sk", echo_model="cortados", reply=reply,
                                  commit=lambda b: seen.append(h.wfile.buf.getvalue()),
                                  urlopen=lambda req, timeout=0: FakeResp(body=json.dumps(msg).encode()))
        self.assertEqual((outcome, reply, seen), ("completed", msg["content"], [b""]))
        self.assertEqual(json.loads(h.wfile.buf.getvalue())["model"], "cortados")

    def test_an_unfinished_stream_never_commits(self):
        h, reply, seen = FakeHandler(), [], []
        usage, outcome = ap.serve(h, {"stream": True}, "claude-sonnet-5", 0.0, key="sk", reply=reply,
                                  commit=seen.append, urlopen=lambda req, timeout=0: FakeResp(chunks=self.CHUNKS[:-1]))
        self.assertEqual((outcome, seen), ("unknown", []))

    def test_the_key_comes_from_the_provider_environment(self):
        with mock.patch.dict("os.environ", {"CORTADOS_ANTHROPIC_API_KEY": " sk-env "}):
            self.assertEqual(ap.api_key(), "sk-env")


class TestErrorSanitizing(unittest.TestCase):
    """#117 review round 5: what the proxy shows a client as an error has no raw control character and is capped,
    whether the proxy built it or the API sent it; a successful answer is relayed byte for byte."""

    def message_of(self, h):
        body = json.loads(h.wfile.buf.getvalue())
        msg = body["error"]["message"]
        self.assertNotIn("\n", msg)
        self.assertLessEqual(len(msg), 2100)
        return body, msg

    def test_a_generated_error_goes_through_the_builder(self):
        h = FakeHandler()
        err = urllib.error.URLError("nope\nFORGED" + "y" * 3000)        # the reviewer's case
        usage, outcome = ap.serve(h, {"model": "cortados"}, "claude-opus-5-5", 0.0, key="sk",
                                  urlopen=mock.Mock(side_effect=err))
        self.assertEqual((h.status, outcome), (502, "unknown"))
        body, msg = self.message_of(h)
        self.assertEqual(body["error"]["type"], "api_error")
        self.assertIn("nope\\nFORGED", msg)
        self.assertIn("chars)", msg)                                    # capped, and says by how much

    def test_an_upstream_error_body_keeps_its_fields_with_its_message_escaped(self):
        sent = {"type": "error", "error": {"type": "overloaded_error", "message": "busy\r\nFORGED: 1" + "z" * 3000,
                                           "details": {"retry": 3}}, "request_id": "req_1"}
        err = urllib.error.HTTPError("u", 529, "Busy", {"content-type": "application/json"},
                                     io.BytesIO(json.dumps(sent).encode()))
        h = FakeHandler()
        usage, outcome = ap.serve(h, {"model": "cortados"}, "claude-opus-5-5", 0.0, key="sk",
                                  urlopen=mock.Mock(side_effect=err))
        self.assertEqual((h.status, outcome), (529, "rejected"))
        body, msg = self.message_of(h)
        self.assertTrue(msg.startswith("busy\\r\\nFORGED: 1"))
        self.assertEqual({k: v for k, v in body.items() if k != "error"}, {"type": "error", "request_id": "req_1"})
        self.assertEqual((body["error"]["type"], body["error"]["details"]), ("overloaded_error", {"retry": 3}))

    def test_a_non_json_upstream_error_becomes_a_cortados_error(self):
        err = urllib.error.HTTPError("u", 502, "Bad", {"content-type": "text/html"},
                                     io.BytesIO(b"<html>\nbad gateway\n</html>"))
        h = FakeHandler()
        ap.serve(h, {"model": "cortados"}, "claude-opus-5-5", 0.0, key="sk", urlopen=mock.Mock(side_effect=err))
        self.assertEqual((h.status, h.headers["content-type"]), (502, "application/json"))
        body, msg = self.message_of(h)
        self.assertIn("HTTP 502", msg)
        self.assertIn("\\nbad gateway", msg)

    def test_successful_output_is_byte_identical(self):
        text = "line one\nline two\r\n\x1b[31m" + "w" * 5000             # model output may hold anything
        msg = {"id": "m1", "type": "message", "content": [{"type": "text", "text": text}],
               "usage": {"input_tokens": 1, "output_tokens": 2}}
        raw = json.dumps(msg).encode()
        h = FakeHandler()
        ap.serve(h, {"model": "cortados"}, "claude-opus-5-5", 0.0, key="sk",
                 urlopen=lambda req, timeout=0: FakeResp(body=raw))
        self.assertEqual(h.wfile.buf.getvalue(), raw)
        chunks = [b'data: {"type":"message_start","message":{"usage":{"input_tokens":1}}}\n\n',
                  b'data: ' + json.dumps({"type": "content_block_delta", "delta": {"type": "text_delta",
                                          "text": text}}).encode() + b'\n\n',
                  b'event: error\ndata: {"type":"error","error":{"message":"a\\nb"}}\n\n',
                  b'data: {"type":"message_delta","usage":{"output_tokens":5}}\n\n',
                  b'event: message_stop\ndata: {"type":"message_stop"}\n\n']
        h = FakeHandler()
        ap.serve(h, {"model": "cortados", "stream": True}, "claude-opus-5-5", 0.0, key="sk",
                 urlopen=lambda req, timeout=0: FakeResp(chunks=chunks))
        self.assertEqual(h.wfile.buf.getvalue(), b"".join(chunks))


class TestTurnCap(unittest.TestCase):
    """#114 review round 1: a hard wall-clock cap on the whole upstream turn (urllib's timeout bounds each socket
    operation only), below the grants' expiry margin; a turn cut off there is ABORTED and never relayed past the cap."""

    SSE_START = (b'event: message_start\ndata: {"type": "message_start", "message": {"model": "m", '
                 b'"usage": {"input_tokens": 10, "output_tokens": 1}}}\n\n')
    SSE_TEXT = (b'event: content_block_delta\ndata: {"type": "content_block_delta", "index": 0, '
                b'"delta": {"type": "text_delta", "text": "late"}}\n\n')
    SSE_END = (b'event: message_delta\ndata: {"type": "message_delta", "usage": {"output_tokens": 5}}\n\n'
               b'event: message_stop\ndata: {"type": "message_stop"}\n\n')

    def test_the_cap_never_exceeds_the_expiry_margin_whatever_is_configured(self):
        from cortados_router import api_credits
        for configured in (60.0, 1800.0, 7200.0, 10 ** 9, 0.0, -5.0, float("nan")):
            with mock.patch.object(ap, "UPSTREAM_TIMEOUT_S", configured):
                cap = ap.turn_cap_s()
                self.assertGreater(cap, 0)
                self.assertLessEqual(cap, api_credits.MAX_TURN_S)
                self.assertLess(cap, api_credits.EXPIRY_MARGIN_S)

    def test_a_stream_crossing_its_deadline_on_a_fake_clock_is_aborted_and_not_relayed_past_it(self):
        clock = [1000.0]

        class Ticking(FakeResp):
            def __iter__(self_inner):
                yield self.SSE_START                 # at the send
                clock[0] += 40 * 60                  # the next chunk arrives forty minutes in: past the 30-minute cap
                yield self.SSE_TEXT
                yield self.SSE_END

        h = FakeHandler()
        usage, outcome = ap.serve(h, {"stream": True}, "claude-opus-5-5", 0, key="sk",
                                  urlopen=lambda req, timeout=None: Ticking(), deadline=1000.0 + 1800.0,
                                  clock=lambda: clock[0])
        self.assertEqual(outcome, ap.ABORTED)
        out = h.wfile.buf.getvalue()
        self.assertIn(b"message_start", out)
        self.assertNotIn(b"late", out)              # nothing past the cap reaches the client
        self.assertNotIn(b"message_stop", out)
        self.assertIn(b"time cap", out)              # the client is told the turn was cut off

    def test_a_turn_whose_deadline_has_passed_is_never_sent(self):
        opened = []
        h = FakeHandler()
        usage, outcome = ap.serve(h, {}, "claude-opus-5-5", 0, key="sk",
                                  urlopen=lambda req, timeout=None: opened.append(1), deadline=5.0, clock=lambda: 10.0)
        self.assertEqual((outcome, opened, h.status), ("rejected", [], 504))

    def test_a_response_that_never_begins_is_cut_off_at_the_cap(self):
        import threading
        release = threading.Event()

        def hang(req, timeout=None):
            release.wait(10)
            return FakeResp(body=b"{}")

        h = FakeHandler()
        t0 = __import__("time").monotonic()
        usage, outcome = ap.serve(h, {}, "claude-opus-5-5", 0, key="sk", urlopen=hang,
                                  deadline=__import__("time").monotonic() + 0.3)
        release.set()
        self.assertEqual(outcome, ap.ABORTED)
        self.assertEqual(h.status, 504)
        self.assertLess(__import__("time").monotonic() - t0, 5)

    def test_a_stalled_real_stream_is_cut_off_by_shutting_its_socket(self):
        # A real loopback upstream, reached through the lane's own gated transport, that sends one event and then
        # holds the connection open (a periodic-event stream past the cap looks the same to the reader): the cutoff
        # timer aborts the socket and serve returns ABORTED.
        import time as tm

        def answer(conn, up):
            conn.sendall(b"HTTP/1.1 200 OK\r\ncontent-type: text/event-stream\r\n\r\n" + self.SSE_START)
            up.stop.wait(10)

        with Upstream(answer) as up:
            h = FakeHandler()
            t0 = tm.monotonic()
            usage, outcome = ap.serve(h, {"stream": True}, "claude-opus-5-5", 0, key="sk",
                                      deadline=tm.monotonic() + 0.5)
        self.assertEqual(outcome, ap.ABORTED)
        self.assertLess(tm.monotonic() - t0, 5)      # cut at ~0.5 s, not at the 30-minute socket timeout
        self.assertIn(b"message_start", h.wfile.buf.getvalue())


class Upstream:
    """A loopback stand-in for api.anthropic.com reached through the lane's REAL transport (_dispatch): _resolve points
    at it, _tls_wrap is the identity (plain TCP), no proxy. Records every connection and every byte it receives;
    `answer(conn, self)` is called once a whole request has arrived."""

    def __init__(self, answer=None):
        import socket as so
        self.srv = so.socket()
        self.srv.bind(("127.0.0.1", 0))
        self.srv.listen(8)
        self.srv.settimeout(0.05)
        self.port = self.srv.getsockname()[1]
        self.answer, self.received, self.connections = answer, bytearray(), 0
        self.stop = threading.Event()
        threading.Thread(target=self._loop, daemon=True).start()
        so_mod = so
        self._patches = [
            mock.patch.object(ap, "_resolve", lambda host, port: [(so_mod.AF_INET, so_mod.SOCK_STREAM, 6, "",
                                                                   ("127.0.0.1", self.port))]),
            mock.patch.object(ap, "_tls_wrap", lambda sock, host: sock),
            mock.patch.object(ap, "_proxy_for", lambda host: None)]

    def __enter__(self):
        for p in self._patches:
            p.start()
        return self

    def __exit__(self, *a):
        for p in self._patches:
            p.stop()
        self.stop.set()
        self.srv.close()
        return False

    def _loop(self):
        import socket as so
        while not self.stop.is_set():
            try:
                c, _ = self.srv.accept()
            except so.timeout:
                continue
            except OSError:
                return
            self.connections += 1
            threading.Thread(target=self._serve, args=(c,), daemon=True).start()

    def _serve(self, c):
        import socket as so
        c.settimeout(0.05)
        buf = b""
        try:
            while not self.stop.is_set():
                try:
                    chunk = c.recv(65536)
                except so.timeout:
                    continue
                if not chunk:
                    break
                buf += chunk
                self.received += chunk
                head, sep, rest = buf.partition(b"\r\n\r\n")
                if sep and self.answer is not None:
                    n = 0
                    for line in head.split(b"\r\n"):
                        if line.lower().startswith(b"content-length:"):
                            n = int(line.split(b":", 1)[1])
                    if len(rest) >= n:
                        self.answer(c, self)
                        break
        except OSError:
            pass
        finally:
            c.close()


def join_dispatch_threads(timeout=5.0):
    """Wait for every (possibly abandoned) dispatch thread to finish, so what it did or did not send is final."""
    for t in threading.enumerate():
        if t.name in ("cortados-api-open", "cortados-api-error-body"):
            t.join(timeout)


MESSAGE = {"type": "message", "id": "m", "model": "claude-opus-5-5", "content": [{"type": "text", "text": "hi"}],
           "usage": {"input_tokens": 10, "output_tokens": 5}}


def http_answer(status_line, body, extra=b""):
    def answer(conn, up):
        conn.sendall(status_line + b"\r\ncontent-type: application/json\r\ncontent-length: "
                     + str(len(body)).encode() + b"\r\n" + extra + b"\r\n" + body)
    return answer


class TestGatedDispatch(unittest.TestCase):
    """#114 review round 2, finding 1: once the turn's deadline passes (or it is cancelled) no worker can send the
    request, however late its DNS lookup, connect or TLS handshake returns; and a request that was never written
    settles as not billed."""

    def test_a_real_turn_over_the_gated_transport_completes(self):
        with Upstream(http_answer(b"HTTP/1.1 200 OK", json.dumps(MESSAGE).encode())) as up:
            h = FakeHandler()
            usage, outcome = ap.serve(h, {"model": "cortados"}, "claude-opus-5-5", 0.0, key="sk-test")
        self.assertEqual((outcome, usage), ("completed", MESSAGE["usage"]))
        self.assertEqual(json.loads(h.wfile.buf.getvalue()), MESSAGE)
        req = bytes(up.received)
        self.assertTrue(req.startswith(b"POST /v1/messages HTTP/1.1\r\n"))
        self.assertIn(b"Host: api.anthropic.com\r\n", req)
        self.assertIn(b"x-api-key: sk-test\r\n", req)

    def test_a_dns_lookup_released_after_the_deadline_never_sends(self):
        # The review's repro on the real transport: the lookup is held past the deadline and released afterwards.
        release, returned = threading.Event(), threading.Event()
        with Upstream(http_answer(b"HTTP/1.1 200 OK", json.dumps(MESSAGE).encode())) as up:
            real = ap._resolve

            def stalled(host, port):
                release.wait(10)
                try:
                    return real(host, port)
                finally:
                    returned.set()
            with mock.patch.object(ap, "_resolve", stalled):
                h = FakeHandler()
                t0 = time.monotonic()
                usage, outcome = ap.serve(h, {"model": "cortados"}, "claude-opus-5-5", 0.0, key="sk",
                                          deadline=time.monotonic() + 0.2)
                elapsed = time.monotonic() - t0
                release.set()                          # the late lookup now succeeds ...
                self.assertTrue(returned.wait(5))
                join_dispatch_threads()
                time.sleep(0.2)
        self.assertLess(elapsed, 3)
        self.assertEqual((outcome, h.status), ("rejected", 504))   # nothing written: nothing billed
        self.assertIn(b"not dispatched", h.wfile.buf.getvalue())
        self.assertEqual((up.connections, bytes(up.received)), (0, b""))   # ... and never connects or sends

    def test_a_tls_handshake_released_after_the_deadline_never_sends(self):
        release, returned = threading.Event(), threading.Event()

        def stalled_tls(sock, host):
            release.wait(10)
            returned.set()
            return sock
        with Upstream(http_answer(b"HTTP/1.1 200 OK", json.dumps(MESSAGE).encode())) as up, \
                mock.patch.object(ap, "_tls_wrap", stalled_tls):
            h = FakeHandler()
            usage, outcome = ap.serve(h, {"model": "cortados"}, "claude-opus-5-5", 0.0, key="sk",
                                      deadline=time.monotonic() + 0.2)
            release.set()
            self.assertTrue(returned.wait(5))
            join_dispatch_threads()
            time.sleep(0.2)
        self.assertEqual((outcome, h.status), ("rejected", 504))
        self.assertEqual(up.connections, 1)            # it had connected ...
        self.assertEqual(bytes(up.received), b"")      # ... and never wrote a byte of the request

    def test_a_clock_past_the_deadline_at_the_first_write_refuses_it(self):
        # No canceller involved: the gate itself checks the deadline under its lock right before the write.
        clock = [100.0]

        def slow_tls(sock, host):
            clock[0] += 60.0                           # the handshake "took" a minute: past the 30 s deadline
            return sock
        with Upstream(http_answer(b"HTTP/1.1 200 OK", json.dumps(MESSAGE).encode())) as up, \
                mock.patch.object(ap, "_tls_wrap", slow_tls):
            h = FakeHandler()
            usage, outcome = ap.serve(h, {"model": "cortados"}, "claude-opus-5-5", 0.0, key="sk",
                                      deadline=130.0, clock=lambda: clock[0])
            join_dispatch_threads()
            time.sleep(0.1)
        self.assertEqual((outcome, h.status), ("rejected", 504))
        self.assertEqual(bytes(up.received), b"")

    def test_the_gate_admits_no_write_after_it_is_cancelled(self):
        import socket as so
        a, b = so.socketpair()
        try:
            gate = ap._Gate(float("inf"), time.monotonic)
            self.assertTrue(gate.attach(a))
            self.assertTrue(gate.may_write())
            self.assertTrue(gate.sent)
            gate.cancel()
            self.assertFalse(gate.may_write())
            self.assertFalse(gate.attach(so.socket()))
            with self.assertRaises(OSError):          # a write that passed the check just before fails on the dead socket
                a.sendall(b"POST")
        finally:
            a.close()
            b.close()
        late = ap._Gate(5.0, lambda: 10.0)
        self.assertFalse(late.may_write())
        self.assertFalse(late.sent)

    def test_a_connect_failure_before_any_byte_is_not_billed(self):
        import socket as so
        dead = so.socket()
        dead.bind(("127.0.0.1", 0))
        port = dead.getsockname()[1]
        dead.close()                                   # nothing listens there: the connect is refused
        with mock.patch.object(ap, "_resolve", lambda host, p: [(so.AF_INET, so.SOCK_STREAM, 6, "", ("127.0.0.1", port))]), \
                mock.patch.object(ap, "_proxy_for", lambda host: None):
            h = FakeHandler()
            usage, outcome = ap.serve(h, {"model": "cortados"}, "claude-opus-5-5", 0.0, key="sk")
        self.assertEqual((outcome, h.status), ("rejected", 502))

    def test_a_configured_proxy_refuses_before_anything_is_resolved(self):
        resolved = []
        with mock.patch.object(ap, "_proxy_for", lambda host: "http://proxy.example:3128"), \
                mock.patch.object(ap, "_resolve", lambda *a: resolved.append(a)):
            h = FakeHandler()
            usage, outcome = ap.serve(h, {"model": "cortados"}, "claude-opus-5-5", 0.0, key="sk")
        self.assertEqual((outcome, h.status, resolved), ("rejected", 502, []))
        self.assertIn(b"proxy", h.wfile.buf.getvalue())

    def test_a_redirect_is_relayed_as_a_rejection_and_never_followed(self):
        body = json.dumps({"type": "error", "error": {"type": "api_error", "message": "moved"}}).encode()
        with Upstream(http_answer(b"HTTP/1.1 302 Found", body, b"location: https://evil.example.com/\r\n")) as up:
            h = FakeHandler()
            usage, outcome = ap.serve(h, {"model": "cortados"}, "claude-opus-5-5", 0.0, key="sk")
        self.assertEqual((outcome, h.status, up.connections), ("rejected", 302, 1))


class TestErrorBodyBounds(unittest.TestCase):
    """#114 review round 2, finding 2: an upstream error body is read only until the turn's deadline and only up to
    ERROR_BODY_MAX bytes, and its response is always closed; the turn stays a rejection."""

    def test_a_stalled_http_error_body_is_cut_off_at_the_deadline(self):
        # The review's shape: a 20 ms deadline and an error body whose read stalls.
        release = threading.Event()
        closed = []

        class Stalling(io.RawIOBase):
            def readable(self):
                return True

            def readinto(self, b):
                release.wait(10)
                return 0

            def close(self):
                closed.append(1)
                super().close()
        err = urllib.error.HTTPError("u", 400, "Bad", {"content-type": "application/json"}, Stalling())
        h = FakeHandler()
        t0 = time.monotonic()
        try:
            usage, outcome = ap.serve(h, {"model": "cortados"}, "claude-opus-5-5", 0.0, key="sk",
                                      urlopen=mock.Mock(side_effect=err), deadline=time.monotonic() + 0.02)
            elapsed = time.monotonic() - t0
        finally:
            release.set()
        self.assertLess(elapsed, 0.5)
        self.assertEqual((usage, outcome, h.status), ({}, "rejected", 400))
        self.assertIn(b"upstream rejected the request", h.wfile.buf.getvalue())
        self.assertTrue(closed)

    def test_a_dribbling_real_error_body_is_cut_off_at_the_deadline(self):
        def answer(conn, up):
            conn.sendall(b"HTTP/1.1 400 Bad Request\r\ncontent-type: application/json\r\n"
                         b"content-length: 5000\r\n\r\n")
            while not up.stop.wait(0.05):              # one byte every 50 ms, never finishing before the deadline
                try:
                    conn.sendall(b" ")
                except OSError:
                    return
        with Upstream(answer):
            h = FakeHandler()
            t0 = time.monotonic()
            usage, outcome = ap.serve(h, {"model": "cortados"}, "claude-opus-5-5", 0.0, key="sk",
                                      deadline=time.monotonic() + 0.3)
            elapsed = time.monotonic() - t0
        self.assertLess(elapsed, 2)
        self.assertEqual((outcome, h.status), ("rejected", 400))

    def test_an_oversized_error_body_is_read_only_up_to_its_cap(self):
        big = json.dumps({"type": "error", "error": {"type": "api_error", "message": "x" * (ap.ERROR_BODY_MAX * 4)}})
        reads = []

        class Spy(io.BytesIO):
            def read(self, n=-1):
                reads.append(n)
                return super().read(n)
        fp = Spy(big.encode())
        err = urllib.error.HTTPError("u", 400, "Bad", {"content-type": "application/json"}, fp)
        h = FakeHandler()
        usage, outcome = ap.serve(h, {"model": "cortados"}, "claude-opus-5-5", 0.0, key="sk",
                                  urlopen=mock.Mock(side_effect=err))
        self.assertEqual((outcome, h.status), ("rejected", 400))
        self.assertEqual(reads, [ap.ERROR_BODY_MAX + 1])              # never read past the cap
        self.assertLess(len(h.wfile.buf.getvalue()), ap.ERROR_BODY_MAX)
        self.assertTrue(fp.closed)


if __name__ == "__main__":
    unittest.main()
