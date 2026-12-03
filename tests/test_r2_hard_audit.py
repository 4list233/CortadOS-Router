"""#149: audit supplied route metadata, never open a live database."""
import unittest
from scripts import r2_hard_audit as audit


class R2HardAuditTests(unittest.TestCase):
    def test_real_resolve_can_legitimately_log_hard_work_as_r2(self):
        from tests import test_router
        fixture = test_router.ScoredSelection()
        fixture.setUp()
        try:
            core = test_router.core
            code = core.resolve(test_router.dec(steps=3, ambiguity=2, novelty=3, work_kind="code"))
            self.assertEqual((code["D"], code["band"], code["required_index"]), (8, "R2", 80))
            import copy
            scores = copy.deepcopy(test_router.ScoredSelection.MS)
            scores["use_cases"]["planning"] = ""
            for row in scores["models"]:
                row["index"]["planning"] = row["index"]["general"]
            for ref in scores["reference_index"].values():
                ref["planning"] = ref["general"]
            core.model_scores = lambda: scores
            plan = core.resolve(test_router.dec(steps=3, ambiguity=2, novelty=2, work_kind="planning"))
            self.assertEqual((plan["D"], plan["band"]), (7, "R2"))
            self.assertTrue(plan["chosen"]["ceiling"])
        finally:
            fixture.tearDown()

    def test_breakdown_separates_policy_caps_mismatch_and_missing(self):
        rows = [
            {"band": "R2", "D": 8, "answers": {"work_kind": "code"}, "hard_rules": []},
            {"band": "R2", "D": 7, "answers": {"work_kind": "planning"}, "hard_rules": []},
            {"band": "R2", "D": 8, "answers": {"work_kind": "code"}, "hard_rules": ["band window R2: band R3 lowered to R2"]},
            {"band": "R2", "D": 9, "answers": {"work_kind": "code"}, "hard_rules": []},
            {"band": "R2", "D": 8, "answers": None, "hard_rules": []},
            {"band": "R3", "D": 9, "answers": {"work_kind": "code"}, "hard_rules": []},
        ]
        result = audit.breakdown(rows)
        self.assertEqual(result["r2_hard"], 5)
        self.assertEqual(result["causes"], {"r2_label_r3_index": 1, "r2_label_frontier_requirement": 1,
            "recorded_cap": 1, "needs_full_trace": 1, "missing_answers": 1})

    def test_serialized_columns_and_no_payload_in_output(self):
        result = audit.breakdown([{"band": "R2", "D": 8, "answers": '{"work_kind":"code"}',
            "hard_rules": "[]", "request": "PRIVATE"}])
        self.assertNotIn("PRIVATE", str(result))
        self.assertEqual(result["causes"], {"r2_label_r3_index": 1})
