import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

import unittest
from app.cma_mapper import map_candidates_to_fields


class TestPriorityFields(unittest.TestCase):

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

    def test_share_premium(self):
        res = map_candidates_to_fields(self.candidates, "2024", "2023", "Lakhs")
        self.assertEqual(res["Share Premium"]["matched_label"], "Securities Premium Account")

    def test_borrowings(self):
        res = map_candidates_to_fields(self.candidates, "2024", "2023", "Lakhs")
        self.assertEqual(res["Short Term loans from Applicant Bank"]["matched_label"], "Working Capital Loan from Bank (SBI CC)")
        self.assertEqual(res["Short Term loans From Other banks"]["matched_label"], "Short Term Borrowings from Other Banks")

    def test_tax(self):
        res = map_candidates_to_fields(self.candidates, "2024", "2023", "Lakhs")
        self.assertEqual(res["Deferred Tax Asset"]["matched_label"], "Deferred Tax Asset")
        self.assertEqual(res["Advance Tax/TDS"]["matched_label"], "Advance Tax Paid")

    def test_fixed_assets(self):
        res = map_candidates_to_fields(self.candidates, "2024", "2023", "Lakhs")
        self.assertEqual(res["Gross Block"]["matched_label"], "Gross Block Total")
        self.assertEqual(res["Depreciation to Date"]["matched_label"], "Accumulated Depreciation")
        self.assertEqual(res["Capital expenditure in work-in-process"]["matched_label"], "Capital Work-in-Progress")

    def test_expenses(self):
        res = map_candidates_to_fields(self.candidates, "2024", "2023", "Lakhs")
        self.assertEqual(res["Administrative Expenses"]["matched_label"], "Administrative Expenses")
        self.assertEqual(res["Transport Expenses"]["matched_label"], "Transportation Expenses")
        self.assertEqual(res["Vehicle Running Expenses"]["matched_label"], "Motor Vehicle Running Expenses")


if __name__ == "__main__":
    unittest.main()
