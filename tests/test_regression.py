import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

import unittest
from app.ocr_normalizer import classify_candidate_type, classify_page_type, classify_and_split_pages
from app.cma_mapper import map_candidates_to_fields


class TestRegression(unittest.TestCase):

    def test_year_header_rejection(self):
        candidates = [
            {"label": "2024", "current_year_value": None, "previous_year_value": None},
            {"label": "FY2024-25", "current_year_value": None, "previous_year_value": None},
            {"label": "Total Liabilities", "current_year_value": 500.0, "previous_year_value": 400.0}
        ]

        for c in candidates:
            c["candidate_type"] = classify_candidate_type(c)

        self.assertEqual(candidates[0]["candidate_type"], "YEAR_HEADER")
        self.assertEqual(candidates[1]["candidate_type"], "YEAR_HEADER")

        res = map_candidates_to_fields(candidates, "2024", "2023", "Lakhs")
        for field_name, val in res.items():
            matched_label = val.get("matched_label", "")
            self.assertNotIn(matched_label, ["2024", "FY2024-25"])

    def test_ratio_page_exclusion(self):
        pages = [
            {"page": 1, "text": "Balance Sheet as at 31st March 2024"},
            {"page": 2, "text": "Key Financial Ratios: Current Ratio 1.5, ROCE 12%, Inventory Turnover 5.4"}
        ]

        splits = classify_and_split_pages(pages)
        self.assertTrue(2 in splits["ratio_pages"] or 2 in splits["ignored_pages"])
        self.assertNotIn(2, splits["balance_sheet_pages"])

    def test_total_row_rejection(self):
        from app.cma_mapper import get_field_rollup_type

        candidates = [
            {"label": "Total Reserves", "candidate_type": "TOTAL_ROW", "note_number": "5", "current_year_value": 1000.0, "previous_year_value": 800.0},
            {"label": "Securities Premium", "candidate_type": "FINANCIAL_LINE_ITEM", "note_number": "5", "current_year_value": 200.0, "previous_year_value": 150.0, "context_path": "Balance Sheet > Reserves"}
        ]

        res = map_candidates_to_fields(candidates, "2024", "2023", "Lakhs")

        share_premium_result = res.get("Share Premium", {})
        self.assertNotEqual(share_premium_result.get("matched_label"), "Total Reserves")
        self.assertEqual(share_premium_result.get("matched_label"), "Securities Premium")

    def test_boundary_detection(self):
        self.assertEqual(classify_page_type("Balance Sheet as at 31st March 2024"), "BALANCE_SHEET")
        self.assertEqual(classify_page_type("Statement of Profit and Loss for the year ended 31st March 2024"), "PROFIT_AND_LOSS")
        self.assertEqual(classify_page_type("Cash Flow Statement"), "CASH_FLOW")
        self.assertEqual(classify_page_type("Independent Auditor's Report"), "AUDITOR_REPORT")

    def test_null_input_empty_candidates(self):
        """Bug fix 0.2: empty/null candidate list must not crash, must return empty-ish dict."""
        res = map_candidates_to_fields([], "2024", "2023", "Lakhs")
        self.assertIsInstance(res, dict)
        # All 206 fields should be present but with empty matched_label
        for field_name, val in res.items():
            self.assertIsInstance(val, dict)
            # No crash — matched_label is string (possibly empty)
            self.assertIsInstance(val.get("matched_label", ""), str)

    def test_null_label_candidate_no_crash(self):
        """Bug fix #7: candidate with label=None must not crash _normalise_label."""
        candidates = [
            {"label": None, "candidate_type": "FINANCIAL_LINE_ITEM",
             "current_year_value": 100.0, "previous_year_value": 90.0},
            {"label": "Share Capital", "candidate_type": "FINANCIAL_LINE_ITEM",
             "current_year_value": 500.0, "previous_year_value": 500.0,
             "context_path": "Balance Sheet > Equity"},
        ]
        # Must not raise AttributeError
        res = map_candidates_to_fields(candidates, "2024", "2023", "Lakhs")
        self.assertIsInstance(res, dict)

    def test_empty_label_candidate_no_phantom_match(self):
        """Bug fix #9: empty-label candidate must not match every field at 0.90."""
        from app.priority_mapper import match_label, clean_text
        score, match_type = match_label("", "Share Premium", ["securities premium"])
        self.assertEqual(score, 0.0)
        self.assertEqual(match_type, "no_match")


if __name__ == "__main__":
    unittest.main()
