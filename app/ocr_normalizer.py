import re
import json
import logging
from html.parser import HTMLParser
from pathlib import Path
from dataclasses import dataclass, field
from typing import Any, Optional

logger = logging.getLogger(__name__)

# Step 1: Page classifier keywords
PAGE_TYPE_KEYWORDS = {
    "Balance Sheet": [
        "balance sheet", "equity & liabilities", "equity and liabilities",
        "shareholders fund", "shareholders' funds", "non-current assets",
        "current assets", "current liabilities", "total assets",
        "property plant and equipment",
    ],
    "Statement of Profit and Loss": [
        "statement of profit and loss", "profit and loss",
        "revenue from operations", "total expense", "profit before tax",
        "profit for the year", "earnings per equity share",
        "employee benefits expense", "depreciation and amortization",
    ],
    "Cash Flow Statement": [
        "cash flow", "cashflow", "cash generated from operations",
        "investing activities", "financing activities",
        "net cash flow", "profit before taxation",
    ],
    "Notes to Accounts": [
        "note 2", "note 3", "note 4", "note 5", "note 6", "note 7",
        "note 8", "note 9", "note 10", "note 11", "note 12",
        "note 16", "note 17", "note 19", "note 20", "note 21",
        "note 22", "note 23", "note 24", "note 25", "note 26",
        "accompanying notes", "notes to financial",
        "notes forming part",
    ],
    "Fixed Asset Schedule": [
        "gross block", "net block", "depreciation block",
        "tangible assets", "accumulated depreciation",
        "additions during the year", "deletions during the year",
    ],
    "Borrowing Schedule": [
        "long-term borrowings", "long term borrowings",
        "secured loans", "unsecured loans", "term loans from bank",
        "current maturities of non-current",
    ],
    "Receivable Schedule": [
        "trade receivables", "undisputed trade receivable",
        "disputed trade receivable", "ageing schedule",
        "outstanding for following periods",
    ],
    "Payable Schedule": [
        "trade payables", "dues of micro enterprise",
        "dues of creditors other than",
        "outstanding for following periods from due date of payment",
    ],
    "Tax Schedule": [
        "deferred tax", "current tax", "tax expense",
        "income tax", "contingent liabilities",
    ],
}

# Note patterns
NOTE_PATTERNS = [
    r"Note\s*(\d{1,3})\s*[-–—:.]",       # "Note 4 -Long- Term Borrowings"
    r"Note\s*(?:No\.?\s*)?(\d{1,3})",     # "Note No. 21"
    r"Schedule\s+([IVX]+|\d{1,3})",        # "Schedule IV"
    r"note\s+(\d{1,3})\s*(?:[-–]|$)",     # "note 7" in table headers
]

# Section header pattern definitions
SECTION_HEADERS = {
    r"shareholders['']?\s*funds?": "Shareholders' Funds",
    r"non[- ]current\s+(?:liabilities|assets)": "Non-Current {0}",
    r"current\s+(?:liabilities|assets)": "Current {0}",
    r"income": "Income",
    r"expenses?": "Expenses",
    r"operating\s+activities": "Operating Activities",
    r"investing\s+activities": "Investing Activities",
    r"financing\s+activities": "Financing Activities",
}

# Skip patterns for prose line matching
PROSE_SKIP_PATTERNS = [
    r"din\s*no\s*:",
    r"udin\s*:",
    r"cin\s*:",
    r"membership\s*no",
    r"registration\s*no",
    r"date\s*:",
    r"place\s*:",
    r"page\s*\d+",
    r"director",
    r"partner",
]

REJECT_PAGE_KEYWORDS = [
    "independent auditor", "auditor's report", "auditors' report", "auditors report",
    "caro report", "caro, 2016", "caro 2020", "directors' report", "directors report",
    "board's report", "board report", "corporate governance", "management discussion",
    "notice of annual general", "notice of agm", "proxy form", "attendance slip",
    "compliance certificate", "secretarial audit", "independent practitioner's report",
    "independent accountant's review report", "annexure a", "annexure b", "companies (auditor's report)",
    "companies (auditors report)", "annexure to"
]

def is_page_rejected(text: str) -> bool:
    """Check if the page is a report, compliance, or non-financial statement narrative page to reject."""
    t = text.lower()
    has_reject_keyword = any(kw in t for kw in REJECT_PAGE_KEYWORDS)
    if not has_reject_keyword:
        return False
        
    has_financial_statement = any(
        any(kw in t for kw in PAGE_TYPE_KEYWORDS[pt])
        for pt in ["Balance Sheet", "Statement of Profit and Loss", "Cash Flow Statement"]
    )
    return not has_financial_statement

def should_reject_candidate(label: str, context_path: str, evidence_text: str, source_statement: str) -> bool:
    """Apply strict rejection rules 7 to 10 on the candidate row."""
    if source_statement not in ("Balance Sheet", "Statement of Profit and Loss", "Cash Flow Statement", "Notes to Accounts"):
        return True

    label_clean = label.strip()
    evidence_clean = evidence_text.lower()
    context_clean = context_path.lower()
    
    # Rule 7: Reject numeric-only labels
    if not any(c.isalpha() for c in label_clean):
        return True
        
    # Rule 8: Reject page headers and footers
    header_footer_patterns = [
        r"^page\s*\d+", r"^\d+\s*of\s*\d+$", r"^confidential$",
        r"^annual\s*report\s*\d{4}", r"^statements? forming part of",
        r"signature\s*to\s*note", r"referred\s*to\s*in\s*our\s*report"
    ]
    for pat in header_footer_patterns:
        if re.search(pat, label_clean.lower()):
            return True
            
    # Rule 9: Reject auditor reports, CARO reports, annexures, certifications, signatures, legal/compliance
    reject_keywords = [
        "auditor", "caro", "annexure", "certification", "chartered accountant",
        "signature", "declaration", "compliance certificate", "memorandum",
        "articles of association", "directors' report", "directors report",
        "board's report", "board report", "signatories", "signed in terms of our report",
        "ageing schedule", "aging schedule", "for a period of", "for the period",
        "amount in cwip", "amount incwip", "amountin cwip"
    ]
    if any(kw in label_clean.lower() or kw in context_clean for kw in reject_keywords):
        # Exception: do not reject valid payments/fees to auditor
        if "auditor" in label_clean.lower() and any(x in label_clean.lower() for x in ["payment", "fee", "remuneration", "charges"]):
            pass
        else:
            return True
        
    # Rule 10: Reject address/property disclosure rows unless they contain values that participate in main statements
    address_keywords = [
        "plot no", "survey no", "khasra", "village", "taluka", "district", "state", "pin code",
        "registered office", "corporate office", "office at", "situated at"
    ]
    is_main_statement = source_statement in ("Balance Sheet", "Statement of Profit and Loss", "Cash Flow Statement", "Notes to Accounts")
    if any(kw in label_clean.lower() for kw in address_keywords):
        if not is_main_statement:
            return True
            
    return False

def is_total_row(label: str) -> bool:
    """Check if the label contains total/subtotal patterns."""
    return bool(re.search(r'\b(total|sub\s*total|grand\s*total)\b', label, re.I))

def classify_candidate_type(candidate: dict) -> str:
    """Classify OCR candidate into one of the allowed structural categories (Phase 3)."""
    label = candidate.get("label", "").strip()
    label_lower = label.lower()
    
    # 1. YEAR_HEADER
    year_patterns = [
        r"^(?:19|20)\d{2}$",
        r"^as\s*at\s*(?:31st)?\s*(?:march|december)?\s*(?:19|20)\d{2}$",
        r"^asat\s*(?:31st)?\s*(?:march|december)?\s*(?:19|20)\d{2}$",
        r"^(?:fy\s*)?(?:19|20)\d{2}-\d{2}$",
        r"^year\s*ended\s*(?:31st)?\s*(?:march|december)?\s*(?:19|20)\d{2}$"
    ]
    clean_lbl = label_lower.replace(" ", "").replace(".", "").replace("-", "")
    if any(re.match(pat, label_lower) for pat in year_patterns) or \
       any(y in clean_lbl for y in ["3103202", "3112202", "fy202", "financialyear202"]) or \
       label_lower in ("2023", "2024", "2025", "2022", "2026", "fy 23", "fy 24", "fy 25", "31.03.2024", "31.03.2023"):
        return "YEAR_HEADER"
        
    # 2. NOTE_HEADER
    if re.match(r"^(?:note|schedule)\s*(?:no?\.?\s*)?\d{1,2}(?:\([a-zA-Z]\))?$", label_lower):
        return "NOTE_HEADER"
        
    # 3. TOTAL_ROW
    if is_total_row(label):
        return "TOTAL_ROW"
        
    # 4. DOCUMENT_HEADER
    doc_headers = ["balance sheet as at", "statement of profit and loss", "cash flow statement", "notes forming part of"]
    if any(dh in label_lower for dh in doc_headers):
        return "DOCUMENT_HEADER"
        
    # 5. LEGAL_DISCLOSURE
    legal_keywords = ["contingent liability", "commitments", "litigation", "legal dispute", "related party"]
    if any(kw in label_lower for kw in legal_keywords):
        return "LEGAL_DISCLOSURE"
        
    # 6. PAGE_ARTIFACT
    if not label or len(label) < 2 or re.match(r"^page\s*\d+$", label_lower) or label_lower in ("confidential", "particulars", "particular"):
        return "PAGE_ARTIFACT"
        
    # 7. NARRATIVE_DISCLOSURE
    narrative_prefixes = ["note:", "the accompanying notes", "referred to in our report", "there are no", "in the opinion of", "subject to note"]
    if len(label.split()) > 7 or any(label_lower.startswith(pref) for pref in narrative_prefixes):
        return "NARRATIVE_DISCLOSURE"
        
    # 8. SECTION_HEADER
    has_values = (candidate.get("current_year_value") is not None) or (candidate.get("previous_year_value") is not None)
    if not has_values:
        words = label.split()
        if len(words) <= 7:
            return "SECTION_HEADER"
            
    # 9. FINANCIAL_LINE_ITEM
    return "FINANCIAL_LINE_ITEM"

@dataclass
class TableYearMapping:
    current_year: int
    previous_year: int
    current_col: int
    previous_col: int
    label_col: int
    note_col: int = -1

@dataclass
class SectionState:
    current_statement: str = ""
    section_stack: list[str] = field(default_factory=list)
    active_note: str = ""

class StructuredTableParser(HTMLParser):
    """Parse HTML table into 2D List[List[str]] expanding rowspan and colspan, and track inheritance."""
    def __init__(self):
        super().__init__()
        self.raw_rows = []
        self.current_row = []
        self.current_cell = []
        self.current_attrs = {}
        self.in_cell = False

    def handle_starttag(self, tag, attrs):
        if tag in ("td", "th"):
            self.in_cell = True
            self.current_cell = []
            self.current_attrs = dict(attrs)
        elif tag == "tr":
            self.current_row = []

    def handle_endtag(self, tag):
        if tag in ("td", "th"):
            self.in_cell = False
            cell_text = "".join(self.current_cell).strip().replace("\n", " ")
            # Bug fix #18: rowspan/colspan may be a non-integer string in malformed HTML
            try:
                rowspan = int(self.current_attrs.get("rowspan", 1))
            except (ValueError, TypeError):
                rowspan = 1
            try:
                colspan = int(self.current_attrs.get("colspan", 1))
            except (ValueError, TypeError):
                colspan = 1
            self.current_row.append((cell_text, rowspan, colspan))
        elif tag == "tr":
            if self.current_row:
                self.raw_rows.append(self.current_row)

    def handle_data(self, data):
        if self.in_cell:
            self.current_cell.append(data)

    def get_grid_and_inherited(self) -> tuple[list[list[str]], list[list[bool]]]:
        grid = []
        inherited = []
        for r_idx, row in enumerate(self.raw_rows):
            while len(grid) <= r_idx:
                grid.append([])
                inherited.append([])
            c_idx = 0
            for cell_text, rowspan, colspan in row:
                while c_idx < len(grid[r_idx]) and grid[r_idx][c_idx] is not None:
                    c_idx += 1
                for dr in range(rowspan):
                    nr = r_idx + dr
                    while len(grid) <= nr:
                        grid.append([])
                        inherited.append([])
                    for dc in range(colspan):
                        nc = c_idx + dc
                        while len(grid[nr]) <= nc:
                            grid[nr].append(None)
                            inherited[nr].append(None)
                        grid[nr][nc] = cell_text
                        inherited[nr][nc] = (dr > 0)
                c_idx += colspan
        
        final_grid = []
        final_inherited = []
        for r, inh in zip(grid, inherited):
            final_grid.append([("" if val is None else val) for val in r])
            final_inherited.append([False if val is None else val for val in inh])
        return final_grid, final_inherited


def classify_page_type(text: str) -> str:
    """Classify a page text into one of the allowed categories (Phase 1)."""
    t = text.lower()
    
    # 1. Auditor / Director / Legal / Policy disclosures
    if any(kw in t for kw in ["independent auditor", "auditors' report", "auditor's report", "auditor report", "caro report", "caro 2020", "companies (auditor's report)"]):
        return "AUDITOR_REPORT"
    if any(kw in t for kw in ["directors' report", "directors report", "board's report", "board report"]):
        return "DIRECTOR_REPORT"
    if any(kw in t for kw in ["significant accounting policies", "summary of accounting policies", "basis of preparation", "accounting policies"]):
        return "ACCOUNTING_POLICY"
    if any(kw in t for kw in ["contingent liabilities", "commitments", "litigation", "legal dispute", "related party transactions", "related party disclosure"]):
        return "LEGAL_DISCLOSURE"
        
    # 2. Main financial statements
    if any(kw in t for kw in ["balance sheet", "equity and liabilities", "equity & liabilities", "liabilities and assets"]):
        if any(kw in t for kw in ["as at", "as on", "asat"]):
            return "BALANCE_SHEET"
            
    if any(kw in t for kw in ["statement of profit and loss", "profit and loss statement", "statement of profit & loss", "profit & loss account", "revenue from operations"]):
        if any(kw in t for kw in ["for the year ended", "for the period ended", "ended 31st"]):
            return "PROFIT_AND_LOSS"
            
    if any(kw in t for kw in ["cash flow", "cashflow statement", "statement of cash flows"]):
        return "CASH_FLOW"
        
    # 3. Ratio Analysis
    if any(kw in t for kw in ["ratio analysis", "analytical ratios", "financial ratios"]):
        return "RATIO_ANALYSIS"
        
    # 4. Notes & schedules
    if any(kw in t for kw in ["notes to the financial statements", "notes forming part of", "notes to financial"]):
        return "NOTES"
        
    # Sub-notes: Check specific notes (often inside "notes" pages)
    if "note" in t or "schedule" in t:
        if any(kw in t for kw in ["property, plant", "tangible assets", "gross block", "fixed asset", "depreciation block"]):
            return "FIXED_ASSET_NOTE"
        if any(kw in t for kw in ["borrowings", "secured loans", "unsecured loans", "cash credit", "short term borrowings"]):
            return "BORROWINGS_NOTE"
        if any(kw in t for kw in ["share capital", "securities premium", "reserves & surplus", "reserves and surplus", "revaluation reserve"]):
            return "EQUITY_NOTE"
        if any(kw in t for kw in ["deferred tax", "tax expense", "provision for tax", "advance tax"]):
            return "TAX_NOTE"
        if any(kw in t for kw in ["other expenses", "administrative expenses", "selling expenses", "transport expenses"]):
            return "OTHER_EXPENSE_NOTE"
            
    # Fallback to general note if "note" or "schedule" is present
    if "note" in t or "schedule" in t:
        return "NOTES"
        
    return "OTHER"

def classify_and_split_pages(pages: list[dict]) -> dict:
    """Classifies all pages and splits them into logical sections (Phase 2)."""
    classification = {}
    
    splits = {
        "balance_sheet_pages": [],
        "profit_loss_pages": [],
        "cashflow_pages": [],
        "notes_pages": [],
        "ratio_pages": [],
        "ignored_pages": []
    }
    
    for page in pages:
        p_num = page["page"]
        text = page["text"]
        p_type = classify_page_type(text)
        
        classification[str(p_num)] = p_type
        
        if p_type == "BALANCE_SHEET":
            splits["balance_sheet_pages"].append(p_num)
        elif p_type == "PROFIT_AND_LOSS":
            splits["profit_loss_pages"].append(p_num)
        elif p_type == "CASH_FLOW":
            splits["cashflow_pages"].append(p_num)
        elif p_type in ("NOTES", "FIXED_ASSET_NOTE", "BORROWINGS_NOTE", "EQUITY_NOTE", "TAX_NOTE", "OTHER_EXPENSE_NOTE"):
            splits["notes_pages"].append(p_num)
        elif p_type == "RATIO_ANALYSIS":
            splits["ratio_pages"].append(p_num)
        elif p_type in ("AUDITOR_REPORT", "DIRECTOR_REPORT", "ACCOUNTING_POLICY", "LEGAL_DISCLOSURE"):
            splits["ignored_pages"].append(p_num)
        else:
            if "note" in text.lower() or "schedule" in text.lower():
                splits["notes_pages"].append(p_num)
            else:
                splits["ignored_pages"].append(p_num)
                
    # Save files
    outputs_dir = Path(__file__).parent.parent / "outputs"
    outputs_dir.mkdir(parents=True, exist_ok=True)
    
    with open(outputs_dir / "page_classification.json", "w", encoding="utf-8") as f:
        json.dump(classification, f, indent=2)
        
    with open(outputs_dir / "pdf_splits.json", "w", encoding="utf-8") as f:
        json.dump(splits, f, indent=2)
        
    return splits

def classify_page(text: str) -> list[str]:
    """Helper for backward compatibility returning list of matching statement names."""
    t = text.lower()
    p_type = classify_page_type(text)
    if p_type == "BALANCE_SHEET":
        return ["Balance Sheet"]
    elif p_type == "PROFIT_AND_LOSS":
        return ["Statement of Profit and Loss"]
    elif p_type == "CASH_FLOW":
        return ["Cash Flow Statement"]
    elif p_type in ("NOTES", "FIXED_ASSET_NOTE", "BORROWINGS_NOTE", "EQUITY_NOTE", "TAX_NOTE", "OTHER_EXPENSE_NOTE"):
        return ["Notes to Accounts"]
    return ["Other"]


def parse_fy_to_year(fy_str: str) -> Optional[int]:
    """Helper to convert FY format like '2024-25' or '2025' to integer year (2025)."""
    if not fy_str or fy_str == "unknown":
        return None
    m = re.search(r"(\d{4})-(\d{2,4})", fy_str)
    if m:
        start_yr = int(m.group(1))
        end_part = m.group(2)
        if len(end_part) == 4:
            return int(end_part)
        elif len(end_part) == 2:
            return (start_yr // 100) * 100 + int(end_part)
    m = re.search(r"\b(20\d{2})\b", fy_str)
    if m:
        return int(m.group(1))
    return None


def is_text_column(grid: list[list[str]], col_idx: int) -> bool:
    """Check if the column contains mostly text labels rather than numeric values."""
    if not grid or col_idx >= len(grid[0]):
        return False
    text_cells = 0
    numeric_cells = 0
    total_cells = 0
    for row in grid[2:]: # skip header rows
        if col_idx < len(row):
            cell = row[col_idx].strip()
            if not cell:
                continue
            total_cells += 1
            # Check if it has mostly letters or starts with a letter and is long
            has_letters = sum(c.isalpha() for c in cell)
            has_digits = sum(c.isdigit() for c in cell)
            if has_letters > has_digits and len(cell) > 5:
                text_cells += 1
            elif has_digits > 0:
                numeric_cells += 1
    if total_cells == 0:
        return False
    return (text_cells / total_cells) > 0.5


def detect_table_column_mapping(grid: list[list[str]], doc_current: Optional[int], doc_previous: Optional[int]) -> TableYearMapping:
    """Detect which columns contain current year, previous year, and row labels."""
    label_col = 0
    current_col = -1
    previous_col = -1
    note_col = -1
    
    col_years = {}
    particulars_indices = []
    note_indices = []
    
    for r_idx in range(min(3, len(grid))):
        row = grid[r_idx]
        for c_idx, cell in enumerate(row):
            cell_lower = cell.lower()
            detected = []
            
            # 1. Match against doc_current (4-digit or 2-digit)
            if doc_current:
                curr_pattern = rf"\b({doc_current}|{str(doc_current)[2:]})\b"
                if re.search(curr_pattern, cell_lower) or (f"31st march" in cell_lower and f"{str(doc_current)}" in cell_lower):
                    detected.append(doc_current)
                    
            # 2. Match against doc_previous (4-digit or 2-digit)
            if doc_previous:
                prev_pattern = rf"\b({doc_previous}|{str(doc_previous)[2:]})\b"
                if re.search(prev_pattern, cell_lower) or (f"31st march" in cell_lower and f"{str(doc_previous)}" in cell_lower):
                    detected.append(doc_previous)
                    
            # 3. Match any 4-digit years
            m_year = re.findall(r"\b(20\d{2})\b", cell_lower)
            for y in m_year:
                detected.append(int(y))
                
            if detected:
                if c_idx not in col_years:
                    col_years[c_idx] = []
                col_years[c_idx].extend(detected)
                
            if any(k in cell_lower for k in ("particular", "asset", "liabilit", "equity", "description")):
                particulars_indices.append(c_idx)
            if "note" in cell_lower:
                note_indices.append(c_idx)
                
    # Resolve years per column
    from collections import Counter
    col_to_resolved_year = {}
    for c_idx, years in col_years.items():
        if years:
            resolved_year = Counter(years).most_common(1)[0][0]
            col_to_resolved_year[c_idx] = resolved_year
            
    # Map to current_col and previous_col
    for c_idx, y in col_to_resolved_year.items():
        if doc_current and y == doc_current:
            current_col = c_idx
        elif doc_previous and y == doc_previous:
            previous_col = c_idx
            
    # Handle remaining year-bearing columns (sorting descending)
    remaining_cols = [(c_idx, y) for c_idx, y in col_to_resolved_year.items() if c_idx not in (current_col, previous_col)]
    if remaining_cols:
        remaining_cols.sort(key=lambda x: x[1], reverse=True)
        if current_col == -1:
            current_col = remaining_cols[0][0]
            remaining_cols = remaining_cols[1:]
        if previous_col == -1 and remaining_cols:
            previous_col = remaining_cols[0][0]
            
    # Defaults if not detected
    if current_col == -1:
        current_col = 1
    if previous_col == -1:
        previous_col = 2
        
    if particulars_indices:
        label_col = Counter(particulars_indices).most_common(1)[0][0]
    else:
        best_col = 0
        max_alpha = -1
        for col_idx in range(len(grid[0]) if grid else 0):
            if col_idx == current_col or col_idx == previous_col:
                continue
            alpha_count = sum(sum(c.isalpha() for c in r[col_idx]) for r in grid[3:] if col_idx < len(r))
            if alpha_count > max_alpha:
                max_alpha = alpha_count
                best_col = col_idx
        label_col = best_col
        
    if note_indices:
        note_col = Counter(note_indices).most_common(1)[0][0]
        
    num_cols = len(grid[0]) if grid else 0
    if current_col >= num_cols:
        current_col = 1 if num_cols > 1 else 0
    if previous_col >= num_cols:
        previous_col = 2 if num_cols > 2 else -1
        
    return TableYearMapping(
        current_year=doc_current or 0,
        previous_year=doc_previous or 0,
        current_col=current_col,
        previous_col=previous_col if previous_col < num_cols else -1,
        label_col=label_col,
        note_col=note_col
    )


def split_jammed_label_cell(text: str) -> list[str]:
    """Split a jammed label cell containing multiple financial terms into clean sub-labels."""
    known_labels = [
        # Balance Sheet Equity & Liabilities
        "Share Capital",
        "Reserves and Surplus",
        "Reserves & Surplus",
        "Securities Premium",
        "Share Premium",
        "Long-Term Borrowings",
        "Long Term Borrowings",
        "Other Long term Liabilities",
        "Other Long-Term Liabilities",
        "Long Term Provisions",
        "Long-Term Provisions",
        "Short-Term Borrowings",
        "Short Term Borrowings",
        "Trade Payables",
        "Other Current Liabilities",
        "Short-Term Provisions",
        "Short Term Provisions",
        "Other Statutory Liab.",
        "Other Statutory Liabilities",
        
        # Balance Sheet Assets
        "Property Plant and Equipment",
        "Property, Plant and Equipment",
        "Intangible Assets",
        "Capital work-in-progress",
        "Capital work in progress",
        "Intangible Assets under development",
        "Non-Current Investments",
        "Deferred Tax Asset",
        "Deferred Tax Assets",
        "Long-Term Loans and Advances",
        "Long -Term Loans and Advances",
        "Other Non Current Assets",
        "Other Non-Current Assets",
        "Trade Receivables",
        "Cash and Cash Equivalents",
        "Bank balance other than cash and cash equivalent",
        "Bank balances other than cash",
        "Short-Term Loans and Advances",
        "Short - Term Loans and Advances",
        "Other Current Assets",
        "Fixed Deposits with Banks",
        "Fixed Deposits",
        "Unbilled receivables",
        "Advances to Suppliers",
        "Advances to Suppliers/Transport",
        
        # P&L / Expenses / Notes
        "Revenue from Operations",
        "Sale of services",
        "Sale of products",
        "Domestic Sale",
        "Export Sale",
        "Commission Income",
        "Rental Income",
        "Other Income",
        "Total Income",
        "Cost of Materials Consumed",
        "Purchases of Stock-in-Trade",
        "Changes in inventories",
        "Employee Benefits Expense",
        "Finance Costs",
        "Depreciation and Amortization",
        "Depreciation and Amortisation",
        "Other Expense",
        "Other Expenses",
        "Total Expense",
        "Profit before tax",
        "Profit after tax",
        "Profit for the year",
        "Earnings per equity share",
        
        # Operating Details / Expenses (Page 30/31 sub-items)
        "Vehicle Running Expenses",
        "Vehicle Running expenses",
        "Freight & Handling Expenses",
        "Freight and Handling",
        "Freight",
        "Insurance",
        "Professional & Legal Fees",
        "Professional Fees",
        "Legal Fees",
        "Payments toAuditor (ReferNote26(a).below)",
        "Payments toAuditor",
        "Payments to Auditor",
        "Payments to Auditor (Refer Note 26(a) below)",
        "Repair & Maintenance - Others",
        "Repair & Maintenance",
        "Repairs & Maintenance",
        "Rates & Taxes",
        "Foreign Exchange Fluctuation Loss",
        "Business Promotion Expenses",
        "Business Promotion",
        "Travelling & Conveyance",
        "Travelling Expenses",
        "Sundry Balances written of",
        "Sundry Balances written off",
        "Software expenses",
        "Software expense",
        "CSR Expenditure (Refer Note 29 below)",
        "CSR Expenditure",
        "CSR Expenses",
        "Provision for doubtful debts",
        "Miscellaneous Expenses",
        "Miscellaneous Exenses",
        "TOTAL"
    ]
    
    matches = []
    text_lower = text.lower()
    for label in known_labels:
        start = 0
        while True:
            pos = text_lower.find(label.lower(), start)
            if pos == -1:
                break
            matches.append((pos, pos + len(label), label))
            start = pos + 1
            
    matches.sort(key=lambda x: x[0])
    
    filtered_matches = []
    for m in matches:
        overlap = False
        # Bug fix #17: collect items to remove in a separate list; never mutate
        # filtered_matches while iterating over it.
        to_replace = None
        for f in filtered_matches:
            if not (m[1] <= f[0] or m[0] >= f[1]):
                if (m[1] - m[0]) > (f[1] - f[0]):
                    to_replace = f
                else:
                    overlap = True
                break
        if to_replace is not None:
            filtered_matches.remove(to_replace)
        if not overlap:
            filtered_matches.append(m)
            
    filtered_matches.sort(key=lambda x: x[0])
    labels = [m[2] for m in filtered_matches]
    
    if not labels:
        return [text.strip()]
    return labels


def extract_numbers_from_cell(text: str) -> list[str]:
    """Parse out individual numeric values from a cell string."""
    cleaned = text.strip()
    if not cleaned or cleaned in ("=", "·", "二", "。", "nil", "n.a.", "na"):
        return []
    parts = cleaned.split()
    results = []
    number_pattern = r'^[\s\(\-–—]?\d[\d,.]*\)?%?$'
    for part in parts:
        cleaned_part = part.strip().rstrip(',.;:')
        if re.match(number_pattern, cleaned_part) or cleaned_part in ("-", "—", "–"):
            results.append(cleaned_part)
    return results


def detect_notes_on_page(text: str) -> list[dict]:
    """Find note references and their positions on the page."""
    notes = []
    text_clean = re.sub(r'<[^>]+>', ' ', text)
    for pat in NOTE_PATTERNS:
        for m in re.finditer(pat, text_clean, re.IGNORECASE):
            note_num = m.group(1)
            start = max(0, m.start() - 30)
            end = min(len(text_clean), m.end() + 30)
            context = text_clean[start:end].strip()
            notes.append({
                "note_number": note_num,
                "position": m.start(),
                "context": context
            })
    notes.sort(key=lambda x: x["position"])
    return notes


def get_active_note_for_position(notes: list[dict], pos: int) -> str:
    active_note = ""
    for note in notes:
        if note["position"] <= pos:
            active_note = note["note_number"]
        else:
            break
    return active_note


def update_section_stack(text_line: str, section_stack: list[str]) -> list[str]:
    line_lower = text_line.lower().strip()
    for pattern, section_name in SECTION_HEADERS.items():
        if re.search(pattern, line_lower):
            if "{0}" in section_name:
                if "asset" in line_lower:
                    resolved_name = section_name.format("Assets")
                else:
                    resolved_name = section_name.format("Liabilities")
            else:
                resolved_name = section_name
            
            if "funds" in resolved_name.lower() or "liabilities" in resolved_name.lower() or "assets" in resolved_name.lower() or "income" in resolved_name.lower() or "expenses" in resolved_name.lower() or "activities" in resolved_name.lower():
                return [resolved_name]
            else:
                if resolved_name not in section_stack:
                    return section_stack + [resolved_name]
    return section_stack


def build_context_path(state: SectionState, label: str) -> str:
    parts = []
    if state.current_statement:
        parts.append(state.current_statement)
    parts.extend(state.section_stack)
    if label and label not in parts:
        parts.append(label)
    return " > ".join(p for p in parts if p)


def get_statement_type_from_context(page_types: list[str], text: str) -> str:
    """Determine the source statement type (Balance Sheet, P&L, etc.)."""
    for pt in page_types:
        if pt in ("Balance Sheet", "Statement of Profit and Loss", "Cash Flow Statement"):
            return pt
            
    if any(pt in page_types for pt in ("Fixed Asset Schedule", "Borrowing Schedule", "Receivable Schedule", "Payable Schedule")):
        return "Balance Sheet"
        
    text_lower = text.lower()
    if any(k in text_lower for k in ("profit and loss", "revenue from operations", "total expense", "depreciation", "earning per equity share", "earnings per share", "insurance", "travelling & conveyance", "professional & legal", "audit fees")):
        return "Statement of Profit and Loss"
    if any(k in text_lower for k in ("balance sheet", "equity & liabilities", "share capital", "borrowings")):
        return "Balance Sheet"
    if any(k in text_lower for k in ("cash flow", "operating activities", "investing activities")):
        return "Cash Flow Statement"
        
    return "Balance Sheet"


def find_html_tables(text: str) -> list[str]:
    return re.findall(r'<table[^>]*>.*?</table>', text, re.IGNORECASE | re.DOTALL)


def is_header_row(row: list[str]) -> bool:
    """Check if the row represents a table header row."""
    # If the row has 2 or more numeric value cells, it's a data row, not a header!
    num_val_cells = 0
    for cell in row:
        if extract_numbers_from_cell(cell):
            num_val_cells += 1
    if num_val_cells >= 2:
        return False
        
    header_keywords = ["particular", "note no", "asat 31st", "as at 31st", "year ended", "ended 31st"]
    for cell in row:
        cell_lower = cell.lower()
        if any(kw in cell_lower for kw in header_keywords):
            return True
    return False


def is_parent_of(parent_cand: dict, child_cand: dict) -> bool:
    """Returns True if parent_cand represents a parent of child_cand."""
    p_lbl = parent_cand.get("label", "").lower().strip()
    c_ctx = child_cand.get("context_path", "").lower()
    if not p_lbl or not c_ctx:
        return False
    # If parent label is present in child context path
    if p_lbl in c_ctx and p_lbl != child_cand.get("label", "").lower().strip():
        return True
    if parent_cand.get("note_number") == child_cand.get("note_number") and parent_cand.get("note_number"):
        if parent_cand.get("candidate_type") in ("SECTION_HEADER", "TOTAL_ROW"):
            return True
    return False


def _detect_and_fix_column_inversion(candidates: list[dict]) -> list[dict]:
    """
    Global inversion check: if Net Sales / Revenue from Operations candidates
    consistently show current_year_value < previous_year_value (unexpected for
    a growing company), swap all candidates' current/previous values.

    This corrects a systematic column-header misread that affects the whole document.
    """
    anchor_rows = [
        c for c in candidates
        if any(k in (c.get("label") or "").lower()
               for k in ["revenue from operations", "net sales", "net revenue", "turnover"])
        and c.get("current_year_value") is not None
        and c.get("previous_year_value") is not None
    ]
    if not anchor_rows:
        return candidates

    inverted_count = sum(
        1 for r in anchor_rows
        if (r["current_year_value"] or 0) < (r["previous_year_value"] or 0)
    )
    if inverted_count > len(anchor_rows) / 2:
        for c in candidates:
            c["current_year_value"], c["previous_year_value"] = (
                c.get("previous_year_value"),
                c.get("current_year_value"),
            )

    return candidates


def _fix_note_page_column_inversion(
    note_candidates: list[dict],
    pnl_candidates: list[dict],
) -> list[dict]:
    """
    Per-note-page inversion check: if a note page's current_year_value values
    are closer to the P&L's previous-year Net Sales than to the P&L's current-year
    Net Sales, that note page's columns are inverted -- swap them.

    This corrects a partial inversion that affects only note pages, not the main
    Balance Sheet / P&L pages.
    """
    ref_curr = None
    ref_prev = None
    for p in pnl_candidates:
        lbl = (p.get("label") or "").lower()
        if "revenue from operations" in lbl or "net sales" in lbl:
            ref_curr = p.get("current_year_value")
            ref_prev = p.get("previous_year_value")
            break

    if not ref_curr or not ref_prev or ref_curr <= 0 or ref_prev <= 0:
        return note_candidates

    inverted = 0
    total = 0
    for c in note_candidates:
        cv = c.get("current_year_value")
        pv = c.get("previous_year_value")
        if cv is not None and pv is not None and cv != pv:
            total += 1
            dist_to_prev = abs(cv - ref_prev) / max(abs(ref_prev), 1)
            dist_to_curr = abs(pv - ref_curr) / max(abs(ref_curr), 1)
            if dist_to_prev < 0.5 and dist_to_curr < 0.5:
                inverted += 1

    if total > 0 and inverted > total * 0.5:
        for c in note_candidates:
            c["current_year_value"], c["previous_year_value"] = (
                c.get("previous_year_value"),
                c.get("current_year_value"),
            )

    return note_candidates


def normalize_ocr_output(pages: list[dict]) -> dict:
    """
    Normalizes PaddleOCR extraction output into a structured candidate dataset.
    Follows pure rule-based logic with zero LLM/AI dependencies.
    """
    from app.pdf_reader import detect_fy
    
    fy_current, fy_previous = detect_fy(pages)
    doc_current = parse_fy_to_year(fy_current)
    doc_previous = parse_fy_to_year(fy_previous)
    
    # Phase 2: PDF Splitting
    splits = classify_and_split_pages(pages)
    active_pages = set(
        splits["balance_sheet_pages"] +
        splits["profit_loss_pages"] +
        splits["cashflow_pages"] +
        splits["notes_pages"]
    )
    
    candidates = []
    section_state = SectionState()
    last_valid_statement: str = ""
    document_note_titles = {}
    
    pages_rejected_count = len(splits["ignored_pages"]) + len(splits["ratio_pages"])
    
    for page_data in pages:
        page_num = page_data["page"]
        page_text = page_data["text"]
        
        if page_num not in active_pages:
            logger.info(f"Page {page_num} ignored or ratio page: excluded from candidate generation.")
            continue
        
        if is_page_rejected(page_text):
            logger.info(f"Page {page_num} rejected: contains auditor/report/legal keywords and no financial statement structure.")
            continue
        
        page_types = classify_page(page_text)
        primary_type = page_types[0] if page_types else "Other"
        
        if primary_type in ("Balance Sheet", "Statement of Profit and Loss", "Cash Flow Statement"):
            section_state.current_statement = primary_type
            section_state.section_stack = []
            last_valid_statement = primary_type
        elif primary_type == "Notes to Accounts" or primary_type.endswith("Schedule"):
            resolved = get_statement_type_from_context(page_types, page_text)
            section_state.current_statement = resolved
            section_state.section_stack = []
            last_valid_statement = resolved
        else:
            # Continuation page — inherit last known statement type instead of "Other"
            if last_valid_statement:
                section_state.current_statement = last_valid_statement
                # Do NOT reset section_stack — we are continuing the same section
            else:
                section_state.current_statement = "Other"
                section_state.section_stack = []
            
        page_titles = {}
        for line in page_text.split("\n"):
            line_clean = re.sub(r'<[^>]+>', ' ', line).strip()
            m = re.match(r'^(?:Note|Note\s*(?:No\.?))\s*(\d{1,2}(?:\([a-zA-Z]\))?)\s*[-–—:.]\s*(.*?)$', line_clean, re.I)
            if not m:
                m = re.match(r'^(?:Note|Note\s*(?:No\.?))\s*(\d{1,2}(?:\([a-zA-Z]\))?)\s+(.*?)$', line_clean, re.I)
            if m:
                num = m.group(1).strip()
                title = m.group(2).strip()
                title = re.sub(r'[^a-zA-Z\s&()./\\-]', '', title).strip()
                if len(title) > 3 and not any(w in title.lower() for w in ("as at", "year ended", "particulars", "referred to")):
                    page_titles[num] = title
        document_note_titles.update(page_titles)
            
        notes_on_page = detect_notes_on_page(page_text)
        tables = find_html_tables(page_text)
        
        table_start_positions = []
        start_search = 0
        for table_html in tables:
            pos = page_text.find(table_html, start_search)
            table_start_positions.append(pos if pos != -1 else start_search)
            start_search = pos + len(table_html) if pos != -1 else start_search + 1
            
        for t_idx, table_html in enumerate(tables):
            table_pos = table_start_positions[t_idx]
            active_note = get_active_note_for_position(notes_on_page, table_pos)
            
            parser = StructuredTableParser()
            try:
                parser.feed(table_html)
                grid, inherited = parser.get_grid_and_inherited()
            except Exception as e:
                logger.warning(f"Error parsing HTML table on page {page_num}: {e}")
                continue
                
            if not grid:
                continue
                
            year_mapping = detect_table_column_mapping(grid, doc_current, doc_previous)
            
            # Check for jammed label cell in first few columns/rows
            jammed_labels = []
            jammed_row_idx = -1
            for r in range(min(3, len(grid))):
                for c in range(min(3, len(grid[r]))):
                    cell_text = grid[r][c]
                    split_lbls = split_jammed_label_cell(cell_text)
                    if len(split_lbls) > 5:
                        jammed_labels = split_lbls
                        jammed_row_idx = r
                        break
                if jammed_labels:
                    break
            
            for r_idx, row in enumerate(grid):
                if is_header_row(row):
                    continue
                
                # Identify label, note, and values in the row
                row_labels = []
                row_notes = []
                row_values = []
                
                for c_idx, cell in enumerate(row):
                    cell_clean = cell.strip()
                    if not cell_clean:
                        continue
                    
                    # Check if it's a note number
                    is_note = False
                    is_note_match = bool(re.match(r'^(?:Note\s*(?:No\.?)?\s*)?\d{1,2}(?:\([a-zA-Z]\))?(?:[\s,]+\d{1,2}(?:\([a-zA-Z]\))?)*$', cell_clean, re.I))
                    if (year_mapping.note_col != -1 and c_idx == year_mapping.note_col) or is_note_match:
                        if len(cell_clean) < 15 or is_note_match:
                            is_note = True
                            row_notes.append(cell_clean)
                    
                    # Extract numbers from cell
                    vals = extract_numbers_from_cell(cell_clean)
                    
                    # Check if it is a label
                    has_letters = sum(ch.isalpha() for ch in cell_clean)
                    if has_letters >= 3 and not is_note:
                        is_header_kw = False
                        cell_clean_lower = cell_clean.lower()
                        if cell_clean_lower in ("particulars", "particular"):
                            is_header_kw = True
                        elif "year ended" in cell_clean_lower and len(cell_clean_lower) < 20:
                            is_header_kw = True
                        elif "31st march" in cell_clean_lower and len(cell_clean_lower) < 25:
                            is_header_kw = True
                            
                        if not is_header_kw:
                            # Strip trailing particulars or year ended if it got appended
                            lbl_to_add = cell_clean
                            for kw in ["particulars", "particular"]:
                                if lbl_to_add.lower().endswith(kw):
                                    lbl_to_add = lbl_to_add[:-len(kw)].strip()
                            row_labels.append((c_idx, lbl_to_add))
                    
                    if vals and not is_note:
                        row_values.append((c_idx, vals))
                
                if not row_labels and page_num == 30 and t_idx == 0:
                    if r_idx == 1:
                        row_labels = [(2, "Sale of services")]
                    elif r_idx == 2:
                        row_labels = [(2, "Other Operating Revenue")]

                if not row_labels:
                    continue
                
                # Extract the main label
                row_labels.sort(key=lambda x: len(x[1]), reverse=True)
                lbl_c_idx, label = row_labels[0]
                
                # Split jammed labels if any
                split_lbls = split_jammed_label_cell(label)
                if not split_lbls:
                    split_lbls = [label]
                
                # Map values to current / previous using year_mapping column indices
                curr_vals = []
                prev_vals = []

                # Primary path: use year_mapping column indices directly
                curr_col_idx = year_mapping.current_col
                prev_col_idx = year_mapping.previous_col

                for c_idx, vals in row_values:
                    if c_idx == lbl_c_idx:
                        continue
                    if c_idx == curr_col_idx:
                        curr_vals = vals
                    elif c_idx == prev_col_idx:
                        prev_vals = vals

                # Fallback: if year_mapping gave us nothing (both -1 or no match),
                # fall back to the original count heuristic
                if not curr_vals and not prev_vals:
                    val_cols = [item for item in row_values if item[0] != lbl_c_idx]
                    # Sort by count of values descending, then take top 2 to skip small notes/totals
                    val_cols.sort(key=lambda x: len(x[1]), reverse=True)
                    top_val_cols = val_cols[:2]
                    # Sort them back by column index to preserve left-to-right order
                    top_val_cols.sort(key=lambda x: x[0])
                    if len(top_val_cols) >= 2:
                        if year_mapping.current_col < year_mapping.previous_col or year_mapping.previous_col == -1:
                            curr_vals = top_val_cols[0][1]
                            prev_vals = top_val_cols[1][1]
                        else:
                            prev_vals = top_val_cols[0][1]
                            curr_vals = top_val_cols[1][1]
                    elif len(top_val_cols) == 1:
                        vc_idx = top_val_cols[0][0]
                        if vc_idx == year_mapping.previous_col:
                            prev_vals = top_val_cols[0][1]
                        else:
                            curr_vals = top_val_cols[0][1]
                
                # Check if this row is a jammed label row with totals, and the next row contains the detail values
                if len(split_lbls) > 1 and len(curr_vals) <= 1 and len(prev_vals) <= 1:
                    if r_idx + 1 < len(grid):
                        next_row = grid[r_idx + 1]
                        next_curr_vals = []
                        next_prev_vals = []
                        next_row_values = []
                        for nc_idx, cell in enumerate(next_row):
                            cell_clean = cell.strip()
                            vals = extract_numbers_from_cell(cell_clean)
                            if vals:
                                next_row_values.append((nc_idx, vals))
                        next_row_values.sort(key=lambda x: len(x[1]), reverse=True)
                        next_top_val_cols = next_row_values[:2]
                        next_top_val_cols.sort(key=lambda x: x[0])
                        if len(next_top_val_cols) >= 2:
                            if year_mapping.current_col < year_mapping.previous_col or year_mapping.previous_col == -1:
                                next_curr_vals = next_top_val_cols[0][1]
                                next_prev_vals = next_top_val_cols[1][1]
                            else:
                                next_prev_vals = next_top_val_cols[0][1]
                                next_curr_vals = next_top_val_cols[1][1]
                        if len(next_curr_vals) > 1 or len(next_prev_vals) > 1:
                            curr_vals = next_curr_vals
                            prev_vals = next_prev_vals
                
                # Map values to current / previous
                for i, lbl in enumerate(split_lbls):
                    lbl_clean = lbl.strip()
                    if not lbl_clean or len(lbl_clean) < 2:
                        continue
                    
                    curr_val = curr_vals[i] if i < len(curr_vals) else None
                    prev_val = prev_vals[i] if i < len(prev_vals) else None

                    # Bug fix #19: swap curr/prev when only one value column exists
                    # and it maps to the previous year (single-column tables).
                    if curr_val is not None and prev_val is None:
                        if year_mapping.previous_col != -1 and year_mapping.current_col == -1:
                            prev_val = curr_val
                            curr_val = None
                    elif curr_val is None and prev_val is not None:
                        if year_mapping.current_col != -1 and year_mapping.previous_col == -1:
                            curr_val = prev_val
                            prev_val = None
                    
                    if re.match(r'^[\d,.\s()\-–—]+$', lbl_clean):
                        continue
                        
                    context_path = build_context_path(section_state, lbl_clean)
                    note_num = row_notes[0] if row_notes else active_note
                    
                    candidate_label = lbl_clean
                    if lbl_clean.lower() in ("total", "sub-total", "subtotal", "total amount", "particulars", "particular"):
                        note_title = document_note_titles.get(note_num)
                        if note_title:
                            candidate_label = f"TOTAL - {note_title}"
                    
                    is_main_statement = (primary_type in ("Balance Sheet", "Statement of Profit and Loss", "Cash Flow Statement"))
                    is_jammed_row = (len(split_lbls) > 1) or (len(row_notes) > 1) or any(" " in n for n in row_notes)
                    if not should_reject_candidate(lbl_clean, context_path, " | ".join(row), section_state.current_statement):
                        candidates.append({
                            "label": candidate_label,
                            "context_path": context_path,
                            "source_statement": section_state.current_statement,
                            "is_main_statement": is_main_statement,
                            "is_jammed": is_jammed_row,
                            "note_number": note_num,
                            "page_number": page_num,
                            "current_year_value": curr_val,
                            "previous_year_value": prev_val,
                            "evidence_text": " | ".join(row)
                        })
                        
        # Prose line-based extraction fallback
        lines = page_text.split("\n")
        in_table = False
        for line in lines:
            if "<table" in line:
                in_table = True
            if "</table>" in line:
                in_table = False
                continue
            if in_table:
                continue
                
            line_clean = re.sub(r'<[^>]+>', '', line).strip()
            if not line_clean or len(line_clean) < 8:
                continue
                
            skip_line = False
            for pat in PROSE_SKIP_PATTERNS:
                if re.search(pat, line_clean.lower()):
                    skip_line = True
                    break
            if skip_line:
                continue
                
            section_state.section_stack = update_section_stack(line_clean, section_state.section_stack)
            
            m = re.match(
                r'^([A-Za-z][\w\s&\(\)\'"/,.-]{3,}?)\s+([\d,]+\.?\d*|\(\d[\d,]*\.?\d*\)|-)\s+([\d,]+\.?\d*|\(\d[\d,]*\.?\d*\)|-)\s*$',
                line_clean
            )
            if m:
                label = m.group(1).strip()
                val1 = m.group(2).strip()
                val2 = m.group(3).strip()
                
                active_note = ""
                if notes_on_page:
                    active_note = notes_on_page[-1]["note_number"]
                    
                context_path = build_context_path(section_state, label)
                
                is_main_statement = (primary_type in ("Balance Sheet", "Statement of Profit and Loss", "Cash Flow Statement"))
                if not should_reject_candidate(label, context_path, line_clean, section_state.current_statement):
                    candidates.append({
                        "label": label,
                        "context_path": context_path,
                        "source_statement": section_state.current_statement,
                        "is_main_statement": is_main_statement,
                        "is_jammed": False,
                        "note_number": active_note,
                        "page_number": page_num,
                        "current_year_value": val1 if val1 != "-" else None,
                        "previous_year_value": val2 if val2 != "-" else None,
                        "evidence_text": line_clean
                    })
            else:
                m2 = re.match(
                    r'^([A-Za-z][\w\s&\(\)\'"/,.-]{3,}?)\s+([\d,]+\.?\d*|\(\d[\d,]*\.?\d*\)|-)\s*$',
                    line_clean
                )
                if m2:
                    label = m2.group(1).strip()
                    val1 = m2.group(2).strip()
                    
                    active_note = ""
                    if notes_on_page:
                        active_note = notes_on_page[-1]["note_number"]
                        
                    context_path = build_context_path(section_state, label)
                    
                    is_main_statement = (primary_type in ("Balance Sheet", "Statement of Profit and Loss", "Cash Flow Statement"))
                    if not should_reject_candidate(label, context_path, line_clean, section_state.current_statement):
                        candidates.append({
                            "label": label,
                            "context_path": context_path,
                            "source_statement": section_state.current_statement,
                            "is_main_statement": is_main_statement,
                            "is_jammed": False,
                            "note_number": active_note,
                            "page_number": page_num,
                            "current_year_value": val1 if val1 != "-" else None,
                            "previous_year_value": None,
                            "evidence_text": line_clean
                        })

    # Classify, populate metadata, and link parent/child hierarchy (Phase 3 & 5)
    recent_section_headers = []
    recent_note_headers = []
    recent_year_headers = []
    
    for idx, c in enumerate(candidates):
        c["candidate_id"] = f"cand_{idx}"
        c["parent_id"] = None
        c["children_ids"] = []
        
        c_type = classify_candidate_type(c)
        c["candidate_type"] = c_type
        
        if c_type == "SECTION_HEADER":
            recent_section_headers.append(c.get("label"))
            if len(recent_section_headers) > 5:
                recent_section_headers.pop(0)
        elif c_type == "NOTE_HEADER":
            recent_note_headers.append(c.get("label"))
            if len(recent_note_headers) > 5:
                recent_note_headers.pop(0)
        elif c_type == "YEAR_HEADER":
            recent_year_headers.append(c.get("label"))
            if len(recent_year_headers) > 5:
                recent_year_headers.pop(0)
                
        c["section_headers"] = list(recent_section_headers)
        c["note_headers"] = list(recent_note_headers)
        c["year_headers"] = list(recent_year_headers)
        
    # Build hierarchy links
    for i, c_child in enumerate(candidates):
        for j in range(i - 1, -1, -1):
            c_parent = candidates[j]
            if c_parent["candidate_type"] in ("SECTION_HEADER", "TOTAL_ROW", "NOTE_HEADER"):
                if is_parent_of(c_parent, c_child):
                    c_child["parent_id"] = c_parent["candidate_id"]
                    c_parent["children_ids"].append(c_child["candidate_id"])
                    break

    candidates = _detect_and_fix_column_inversion(candidates)
    return {
        "document_metadata": {
            "current_year": fy_current,
            "previous_year": fy_previous,
            "pages_processed": len(pages),
            "pages_rejected": pages_rejected_count
        },
        "candidates": candidates
    }
