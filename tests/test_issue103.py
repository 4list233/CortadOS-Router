"""#103: TLS failures have a fixed diagnostic, never backend text."""
import unittest
from cortados_router.provider import server


class CodexTlsDiagnosticTests(unittest.TestCase):
    def test_unknown_issuer_is_distinct_and_redacted(self):
        for text in ("the Codex turn failed: invalid peer certificate: UnknownIssuer (responseStreamConnectionFailed)",
                     "stream disconnected before completion: invalid peer certificate: UnknownIssuer secret-path"):
            self.assertEqual(server.failure_diagnostic(Exception(text)),
                             "backend_tls_error: the backend could not verify its TLS peer")
