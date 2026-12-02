"""#148: forcing a higher band must never lower its capability requirement."""
import unittest
import copy
from cortados_router import core
from tests import test_router


class R4FloorTests(unittest.TestCase):
    def test_r4_never_weakens_r3_even_if_reference_indices_cross(self):
        ms = copy.deepcopy(test_router.ScoredSelection.MS)
        ms["reference_index"]["R4"]["code"] = 60
        self.assertGreaterEqual(core.required_index(core.table(), ms, "code", 2, "R4"),
                                core.required_index(core.table(), ms, "code", 2, "R3"))

    def test_r4_has_its_own_reference_floor_at_low_difficulty(self):
        ms = test_router.ScoredSelection.MS
        for use_case in ("general", "code", "writing"):
            for difficulty in (None, 0, 2, 6, 8, 10, 12):
                with self.subTest(use_case=use_case, difficulty=difficulty):
                    r3 = core.required_index(core.table(), ms, use_case, difficulty, "R3")
                    r4 = core.required_index(core.table(), ms, use_case, difficulty, "R4")
                    self.assertGreaterEqual(r4, r3)
                    best = max(m["index"][use_case] for m in ms["models"])
                    self.assertGreaterEqual(r4, min(best, ms["reference_index"]["R4"][use_case]))
