"""#149: audit supplied route metadata, never open a live database."""
import unittest
from scripts import r2_hard_audit as audit


class R2HardAuditTests(unittest.TestCase):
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
