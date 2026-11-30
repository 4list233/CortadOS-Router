"""Driver contract tests (fakes only)."""
import unittest


class DriverImportTests(unittest.TestCase):
    def test_complete_available(self):
        from cortados_router.provider import vendor_lane
        self.assertTrue(callable(vendor_lane.complete))
