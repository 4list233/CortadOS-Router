"""Startup file-limit headroom, with no changes to the test process's real limits."""
import unittest
from unittest import mock

from cortados_router.provider import server


class NoFileLimitTests(unittest.TestCase):
    def resource(self, soft=256, hard=100000):
        resource = mock.Mock(RLIMIT_NOFILE=8, RLIM_INFINITY=-1)
        limits = [soft, hard]
        resource.getrlimit.side_effect = lambda which: tuple(limits)
        resource.setrlimit.side_effect = lambda which, value: limits.__setitem__(slice(None), value)
        return resource

    def test_low_soft_is_raised_and_logged_once(self):
        resource = self.resource()
        with mock.patch.object(server, "resource", resource), self.assertLogs(server.__name__, "INFO") as logs:
            server.raise_nofile_limit()
        resource.setrlimit.assert_called_once_with(8, (65536, 100000))
        self.assertEqual(len(logs.output), 1)
        self.assertIn("before=(256, 100000) after=(65536, 100000)", logs.output[0])

    def test_already_high_soft_is_untouched(self):
        resource = self.resource(70000)
        with mock.patch.object(server, "resource", resource):
            server.raise_nofile_limit()
        resource.setrlimit.assert_not_called()

    def test_low_hard_caps_target(self):
        resource = self.resource(hard=1024)
        with mock.patch.object(server, "resource", resource):
            server.raise_nofile_limit()
        resource.setrlimit.assert_called_once_with(8, (1024, 1024))

    def test_infinite_hard_allows_finite_target(self):
        resource = self.resource(hard=-1)
        with mock.patch.object(server, "resource", resource):
            server.raise_nofile_limit()
        resource.setrlimit.assert_called_once_with(8, (65536, -1))

    def test_infinite_soft_is_not_lowered(self):
        resource = self.resource(soft=-1, hard=-1)
        with mock.patch.object(server, "resource", resource):
            server.raise_nofile_limit()
        resource.setrlimit.assert_not_called()

    def test_set_failure_warns_without_crashing(self):
        for exc in (OSError("denied"), ValueError("unsupported")):
            with self.subTest(exc=exc):
                resource = self.resource()
                resource.setrlimit.side_effect = exc
                with mock.patch.object(server, "resource", resource), self.assertLogs(server.__name__, "WARNING") as logs:
                    server.raise_nofile_limit()
                self.assertEqual(len(logs.output), 1)
                self.assertIn("continuing with existing limits", logs.output[0])

    def test_get_failure_warns_without_crashing(self):
        resource = self.resource()
        resource.getrlimit.side_effect = OSError("unavailable")
        with mock.patch.object(server, "resource", resource), self.assertLogs(server.__name__, "WARNING"):
            server.raise_nofile_limit()
        resource.setrlimit.assert_not_called()

    def test_resource_unavailable_is_safe(self):
        with mock.patch.object(server, "resource", None), self.assertLogs(server.__name__, "INFO"):
            server.raise_nofile_limit()

    def test_main_adjusts_before_serving(self):
        resource = self.resource()
        with mock.patch.object(server, "resource", resource), mock.patch.object(server, "serve") as serve:
            serve.side_effect = lambda *a, **kw: resource.setrlimit.assert_called_once_with(8, (65536, 100000))
            server.main([])
        serve.assert_called_once()


if __name__ == "__main__":
    unittest.main()
