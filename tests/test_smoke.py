import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

import unittest
from app.cma_mapper import map_candidates_to_fields, CMA_SECTIONS

class TestSmoke(unittest.TestCase):

    def setUp(self):
        self.candidates = [
            {"label": "Securities Premium Account", "candidate_type": "FINANCIAL_LINE_ITEM", "note_number": "2", "current_year_value": 500, "previous_year_value": 450, "context_path": "Balance Sheet > Reserves and Surplus"},
            {"label": "General Reserve", "candidate_type": "FINANCIAL_LINE_ITEM", "note_number": "2", "current_year_value": 120, "previous_year_value": 110, "context_path": "Balance Sheet > Reserves and Surplus"},
            {"label": "Working Capital Loan from Bank (SBI CC)", "candidate_type": "FINANCIAL_LINE_ITEM", "note_number": "7", "current_year_value": 3000, "previous_year_value": 2500, "context_path": "Balance Sheet > Short Term Borrowings"},
            {"label": "Short Term Borrowings from Other Banks", "candidate_type": "FINANCIAL_LINE_ITEM", "note_number": "7", "current_year_value": 1500, "previous_year_value": 1000, "context_path": "Balance Sheet > Short Term Borrowings"},
            {"label": "Deferred Tax Asset", "candidate_type": "FINANCIAL_LINE_ITEM", "current_year_value": 45, "previous_year_value": 40, "context_path": "Notes > Tax Note"},
            {"label": "Advance Tax Paid", "candidate_type": "FINANCIAL_LINE_ITEM", "current_year_value": 85, "previous_year_value": 75, "context_path": "Notes > Tax Note"},
            {"label": "Gross Block Total", "candidate_type": "TOTAL_ROW", "current_year_value": 8000, "previous_year_value": 7000, "context_path": "Fixed Asset Note"},
            {"label": "Accumulated Depreciation", "candidate_type": "FINANCIAL_LINE_ITEM", "current_year_value": 1200, "previous_year_value": 1000, "context_path": "Fixed Asset Note"},
            {"label": "Capital Work-in-Progress", "candidate_type": "FINANCIAL_LINE_ITEM", "current_year_value": 300, "previous_year_value": 200, "context_path": "Fixed Asset Note"},
            {"label": "Administrative Expenses", "candidate_type": "FINANCIAL_LINE_ITEM", "current_year_value": 600, "previous_year_value": 550, "context_path": "Profit and Loss > Other Expenses"},
            {"label": "Transport and Carriage", "candidate_type": "FINANCIAL_LINE_ITEM", "current_year_value": 150, "previous_year_value": 140, "context_path": "Profit and Loss > Other Expenses"},
            {"label": "Transportation Expenses", "candidate_type": "FINANCIAL_LINE_ITEM", "current_year_value": 200, "previous_year_value": 180, "context_path": "Profit and Loss > Other Expenses"},
            {"label": "Motor Vehicle Running Expenses", "candidate_type": "FINANCIAL_LINE_ITEM", "current_year_value": 80, "previous_year_value": 70, "context_path": "Profit and Loss > Other Expenses"}
        ]

    def test_all_206_fields_exist(self):
        # We run the priority and tfidf mapping pipeline
        res = map_candidates_to_fields(self.candidates, "2024", "2023", "Lakhs")
        
        # Verify the number of expected fields.
        expected_fields = []
        for section in CMA_SECTIONS.values():
            expected_fields.extend(section["fields"])
            
        self.assertTrue(len(expected_fields) >= 206, f"Expected at least 206 fields, found {len(expected_fields)}")
        
        for field in expected_fields:
            self.assertIn(field, res, f"CMA field '{field}' is missing from mapping results.")
            self.assertIsInstance(res[field], dict, f"CMA field '{field}' result should be a dictionary.")
            self.assertIn("matched_label", res[field], f"CMA field '{field}' result missing 'matched_label'.")
            self.assertIsInstance(res[field]["matched_label"], str, f"CMA field '{field}' 'matched_label' must be a string.")

if __name__ == "__main__":
    unittest.main()
