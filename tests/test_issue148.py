"""#148: forcing a higher band must never lower its capability requirement."""
import unittest
from cortados_router import core
from tests.test_router import ScoredSelection


class R4FloorTests(unittest.TestCase):
    def test_r4_has_its_own_reference_floor_at_low_difficulty(self):
        ms = ScoredSelection.MS
        for use_case in ("general", "code", "writing"):
            for difficulty in (None, 0, 2, 6, 8, 10, 12):
                with self.subTest(use_case=use_case, difficulty=difficulty):
                    r3 = core.required_index(core.table(), ms, use_case, difficulty, "R3")
                    r4 = core.required_index(core.table(), ms, use_case, difficulty, "R4")
                    self.assertGreaterEqual(r4, r3)
                    self.assertGreaterEqual(r4, ms["reference_index"]["R4"][use_case])
