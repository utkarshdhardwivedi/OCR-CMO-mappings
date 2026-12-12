import logging
from typing import Optional
import re
import os
import json
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.metrics.pairwise import cosine_similarity
from app.cma_fields import CMA_SECTIONS, CMA_FIELD_ACCOUNT_TYPES

logger = logging.getLogger(__name__)

# Expected hierarchy paths for CMA fields to compute hierarchy score
CMA_FIELD_HIERARCHY = {
    # Net Worth / Equity
    "Capital": ["equity", "share capital"],
    "Share Premium": ["equity", "reserves", "securities premium"],
    "Other reserves": ["equity", "reserves", "surplus"],
    "Net Worth": ["equity", "shareholders"],
    
    # Current Liabilities
    "Short Term loans from Applicant Bank": ["current liabilities", "borrowings"],
    "Short Term loans From Other banks": ["current liabilities", "borrowings"],
    "Short Term Borrowings from Others": ["current liabilities", "borrowings"],
    "Sundry Creditors (Trade)": ["current liabilities", "trade payables", "creditors"],
    "Total Current Liabilities": ["current liabilities"],
    
    # Term Liabilities
    "Term Loan from Bank": ["non-current liabilities", "long-term borrowings", "long term"],
    "Term Loan from Other Banks/Institutions": ["non-current liabilities", "long-term borrowings", "long term"],
    "Total Term Liabilities": ["non-current liabilities", "long-term"],
    
    # Current Assets
    "Cash & Bank Balances": ["current assets", "cash"],
    "Fixed Deposits with Banks": ["current assets", "fixed deposits", "bank balances"],
    "Domestic Receivables": ["current assets", "trade receivables", "debtors"],
    "Export Receivables": ["current assets", "trade receivables", "debtors"],
    "Total Current Assets": ["current assets"],
    "Advance Tax/TDS": ["current assets", "loans and advances", "tax", "advance tax"],
    
    # Fixed Assets
    "Gross Block": ["non-current assets", "fixed assets", "property", "plant", "equipment"],
    "Net Block": ["non-current assets", "fixed assets", "property", "plant", "equipment"],
    "Depreciation to Date": ["non-current assets", "fixed assets", "property", "plant", "equipment"],
    "Deferred Tax Asset": ["non-current assets", "deferred tax"],
    "Security Deposits": ["non-current assets", "loans and advances", "deposits", "security deposit"],
    "Investment in Others": ["non-current assets", "investments", "non-current investments"],
    "Investments in Subsidiaries": ["non-current assets", "investments", "non-current investments"],
}

FINANCIAL_COMMON_WORDS = {
    # Pure function words — zero discriminating power in any context
    "of", "and", "in", "from", "for", "on", "to", "by", "as", "at", "with", "or",
    "the", "a", "an", "its", "per", "no", "not", "any", "all", "each",
    # Document layout/meta words that appear in every financial statement row
    "value", "values", "statement", "sheet", "note", "notes",
    "number", "numbers", "year", "years", "curr", "prev", "current", "previous",
    # Currency/unit words — non-discriminating between fields
    "rs", "inr", "lakhs", "crores", "lacs", "thousands",
    # Generic financial category words — zero discriminating power across fields
    # because nearly every P&L row contains one of them.
    "expense", "expenses", "cost", "costs", "charges", "income", "revenue",
    # ── Intentionally NOT in this set ─────────────────────────────────────────
    # The words below ARE discriminating in financial statements and must NOT
    # be stripped — removing them collapses distinct fields onto the same tokens:
    #
    #   "net"    → "Net Sales" vs "Gross Sales"; "Net Worth" vs "Total Worth";
    #              "Net Block" vs "Gross Block"; "Net Working Capital"
    #   "gross"  → "Gross Block" vs "Net Block"; "Gross Profit" vs "Net Profit"
    #   "total"  → "Total Current Assets" (rollup) vs "Current Assets" (sub-line)
    #   "other"  → "Other Income" vs "Other Expenses" vs "Other Reserves"
    #   "sale"   → "Domestic Sale" vs "Domestic Receivables" (both → "domestic")
    #   "income" → "Other Income" vs "Other Expenses" (both → "other")
    #   "expense"→ same as income
    #   "profit" → PBT vs PAT vs Gross Profit
    #   "cost"   → "Cost of Sales" vs "Sales"
    #   "balance"→ "Balance Sheet" is a statement identifier
}

# Hard compatibility matrix (True = allowed, False = reject/penalize)
COMPATIBILITY = {
    "CURRENT_ASSET": {
        "CURRENT_ASSET": True, "TAX": True, "INVESTMENT": True, "UNKNOWN": True, "COMPUTED": True
    },
    "NON_CURRENT_ASSET": {
        "NON_CURRENT_ASSET": True, "FIXED_ASSET": True, "INVESTMENT": True, "TAX": True, "UNKNOWN": True, "COMPUTED": True
    },
    "FIXED_ASSET": {
        "FIXED_ASSET": True, "NON_CURRENT_ASSET": True, "UNKNOWN": True, "COMPUTED": True
    },
    "CURRENT_LIABILITY": {
        "CURRENT_LIABILITY": True, "UNKNOWN": True, "COMPUTED": True
    },
    "NON_CURRENT_LIABILITY": {
        "NON_CURRENT_LIABILITY": True, "UNKNOWN": True, "COMPUTED": True
    },
    "EQUITY": {
        "EQUITY": True, "UNKNOWN": True, "COMPUTED": True
    },
    "REVENUE": {
        "REVENUE": True, "OTHER_INCOME": True, "UNKNOWN": True, "COMPUTED": True
    },
    "OTHER_INCOME": {
        "OTHER_INCOME": True, "REVENUE": True, "UNKNOWN": True, "COMPUTED": True
    },
    "OPERATING_EXPENSE": {
        "OPERATING_EXPENSE": True, "FINANCE_COST": True, "UNKNOWN": True, "COMPUTED": True
    },
    "FINANCE_COST": {
        "FINANCE_COST": True, "OPERATING_EXPENSE": True, "UNKNOWN": True, "COMPUTED": True
    },
    "TAX": {
        "TAX": True, "CURRENT_ASSET": True, "NON_CURRENT_ASSET": True, "OPERATING_EXPENSE": True, "UNKNOWN": True, "COMPUTED": True
    },
    "INVESTMENT": {
        "INVESTMENT": True, "CURRENT_ASSET": True, "NON_CURRENT_ASSET": True, "UNKNOWN": True, "COMPUTED": True
    },
    "UNKNOWN": {
        "CURRENT_ASSET": True, "NON_CURRENT_ASSET": True, "FIXED_ASSET": True, "CURRENT_LIABILITY": True,
        "NON_CURRENT_LIABILITY": True, "EQUITY": True, "REVENUE": True, "OTHER_INCOME": True,
        "OPERATING_EXPENSE": True, "FINANCE_COST": True, "TAX": True, "INVESTMENT": True, "UNKNOWN": True, "COMPUTED": True
    },
    "COMPUTED": {
        "CURRENT_ASSET": True, "NON_CURRENT_ASSET": True, "FIXED_ASSET": True, "CURRENT_LIABILITY": True,
        "NON_CURRENT_LIABILITY": True, "EQUITY": True, "REVENUE": True, "OTHER_INCOME": True,
        "OPERATING_EXPENSE": True, "FINANCE_COST": True, "TAX": True, "INVESTMENT": True, "UNKNOWN": True, "COMPUTED": True
    }
}

ASSET_TYPES = {"CURRENT_ASSET", "NON_CURRENT_ASSET", "FIXED_ASSET"}
LIABILITY_TYPES = {"CURRENT_LIABILITY", "NON_CURRENT_LIABILITY"}

# Priority Fields map (User priority names to cma_fields.py names)
PRIORITY_FIELD_MAP = {
    "Domestic Sale": "Domestic Sale",
    "Cost of Sales": "Total Cost of Sales",
    "Freight & Handling Expenses": "Freight & Handling Expenses",
    "Vehicle Running Expenses": "Vehicle Running Expenses",
    "Vehicle Running expenses": "Vehicle Running Expenses",
    "Insurance": "Insurance",
    "Transport Expenses": "Transport Expenses",
    "other expenses": "Other expenses",
    "Other expenses": "Other expenses",
    "Selling Expenses": "Selling Expenses",
    "Administrative Expenses": "Administrative Expenses",
    "Operating Profit before interest": "Operating Profit before interest",
    "Other Interests": "Other interests",
    "Other interests": "Other interests",
    "c.Other interests": "Other interests",
    "Add: Other non operating Income": "Other Income",
    "Other Income": "Other Income",
    "Deduct other non operating expenses": "Other Expenses",
    "Interest/Dividend/Royalties etc..": "Interest/Dividend/Royalties",
    "Interest Income": "Interest/Dividend/Royalties",
    "Dividend Income": "Interest/Dividend/Royalties",
    "Processing fees": "Interest/Dividend/Royalties",
    "Processing Fees": "Interest/Dividend/Royalties",
    "Short Term Loans from Applicant Bank": "Short Term loans from Applicant Bank",
    "Short Term loans from Applicant Bank": "Short Term loans from Applicant Bank",
    "Short Term Loans from Other Banks": "Short Term loans From Other banks",
    "Short Term loans From Other banks": "Short Term loans From Other banks",
    "Other Statutory Liabilities": "Other Statutory Liabilities",
    "Other Statutory Liab. (Due within one Year)": "Other Statutory Liabilities",
    "Other Term Liabilities": "Other term Liabilities",
    "Other term Liabilities": "Other term Liabilities",
    "Share Premium": "Share Premium",
    "Cash and Bank Statements": "Cash & Bank Balances",
    "Cash & Bank Balances": "Cash & Bank Balances",
    "Fixed Deposits with Banks": "Fixed Deposits with Banks",
    "Unbilled Receivables": "Deferred receivables",
    "Unbilled receivables": "Deferred receivables",
    "Deferred Receivables (<1 year)": "Deferred receivables",
    "Deferred receivables": "Deferred receivables",
    "Deferred receivables(due within one year)": "Deferred receivables",
    "Advances to Suppliers/Transport": "Advances to Suppliers",
    "Advances to Suppliers": "Advances to Suppliers",
    "Gross Block (Land & Building Machinery": "Gross Block",
    "Gross Block": "Gross Block",
    "Capital Work in Progress": "Capital expenditure in work-in-process",
    "Capital expenditure in work-in-process": "Capital expenditure in work-in-process",
    "Add Capital expenditure in work-in-process": "Capital expenditure in work-in-process",
    "Investment in Others": "Investment in Others",
    "Deferred Receivables (>1 year)": "Deferred Receivables",
    "Deferred Receivables": "Deferred Receivables",
    "Deferred Receivables(Maturng after a year)": "Deferred Receivables",
    "Security Deposits": "Security Deposits",
    "Deferred Tax Asset (net)": "Deferred Tax Asset",
    "Deferred Tax Asset": "Deferred Tax Asset",
    "Advance Tax/TDS": "Advance Tax/TDS"
}

_cma_aliases = None
_settings = None

def load_cma_aliases():
    global _cma_aliases
    if _cma_aliases is not None:
        return
    _cma_aliases = {}
    try:
        import json
        from pathlib import Path
        config_path = Path(__file__).parent.parent / "config" / "cma_aliases.json"
        if config_path.exists():
            with open(config_path, "r", encoding="utf-8") as f:
                _cma_aliases = json.load(f)
    except Exception as e:
        logger.warning(f"Could not load config/cma_aliases.json: {e}")

def load_mapper_settings():
    global _settings
    if _settings is not None:
        return
    _settings = {}
    try:
        from pathlib import Path
        config_path = Path(__file__).parent.parent / "config" / "settings.json"
        if config_path.exists():
            with open(config_path, "r", encoding="utf-8") as f:
                loaded = json.load(f)
                _settings["matching_threshold"] = loaded.get("matching_threshold", 0.70)
                _settings["recovery_threshold"] = loaded.get("recovery_threshold", 0.20)
                _settings["tfidf_weight"] = loaded.get("tfidf_weight", 0.05)
    except Exception as e:
        logger.warning(f"Could not load config/settings.json: {e}")
        _settings = {"matching_threshold": 0.70, "recovery_threshold": 0.20, "tfidf_weight": 0.05}

def get_setting(key: str, default=None):
    load_mapper_settings()
    return _settings.get(key, default)

def is_priority_field(field_name: str) -> bool:
    load_cma_aliases()
    return (field_name in PRIORITY_FIELD_MAP) or (field_name in _cma_aliases)


def clean_text(text: str) -> str:
    """Normalize label: lowercase, remove punctuation, normalize whitespace."""
    if not text:
        return ""
    lbl = text.lower()
    lbl = re.sub(r"[^\w\s-]", " ", lbl)
    lbl = re.sub(r"\s+", " ", lbl)
    return lbl.strip()

def classify_candidate(candidate: dict) -> str:
    """Classify candidate into account type taxonomy (Phase 1)."""
    label = candidate.get("label", "").lower()
    c_path = candidate.get("context_path", "").lower()
    stmt = candidate.get("source_statement", "").lower()
    
    # 1. Cash Flow items are complex/type-agnostic
    if "cash flow" in stmt:
        return "UNKNOWN"
        
    # 2. Context path hierarchy checks
    if "balance sheet" in stmt:
        if any(k in label or k in c_path for k in ["investment", "investments", "mutual fund", "subsidiary", "unquoted equity"]):
            return "INVESTMENT"
            
        if any(k in c_path for k in ["current assets", "current asset"]):
            if any(k in label for k in ["tax", "tds", "advance tax"]):
                return "TAX"
            if any(k in label for k in ["investment", "mutual fund"]):
                return "INVESTMENT"
            return "CURRENT_ASSET"
            
        if any(k in c_path for k in ["non-current assets", "non current assets", "fixed asset", "non-current asset"]):
            if any(k in label for k in ["deferred tax"]):
                return "TAX"
            if any(k in label for k in ["investment", "subsidiary"]):
                return "INVESTMENT"
            if any(k in label for k in ["security deposit", "rental deposit", "office deposit", "deposits"]):
                return "NON_CURRENT_ASSET"
            return "FIXED_ASSET"
            
        if any(k in c_path for k in ["current liabilities", "current liability"]):
            return "CURRENT_LIABILITY"
            
        if any(k in c_path for k in ["non-current liabilities", "long-term liabilities", "long term borrowings", "long-term borrowings", "long term provisions"]):
            return "NON_CURRENT_LIABILITY"
            
        if any(k in c_path for k in ["equity", "share capital", "reserves", "shareholders"]):
            return "EQUITY"
            
    if "profit" in stmt or "p&l" in stmt or "loss" in stmt or "revenue" in stmt:
        if any(k in label for k in ["revenue", "sale", "income from operations", "turnover"]):
            return "REVENUE"
        if any(k in label for k in ["finance cost", "finance costs", "interest expense", "borrowing costs", "interest on cc", "interest on term loan"]):
            return "FINANCE_COST"
        if any(k in label for k in ["tax expense", "current tax", "deferred tax"]):
            return "TAX"
        # Differentiate other interest income vs interest finance costs
        if "interest" in label:
            if any(k in label for k in ["refund", "received", "earned", "income", "on fd", "on security deposit", "on deposit", "on investment", "on tax"]):
                return "OTHER_INCOME"
            if any(k in label for k in ["paid", "finance", "borrowing", "charges", "cc", "term loan", "loan", "debt"]):
                return "FINANCE_COST"
        if any(k in label for k in ["other income", "rental income", "interest income", "dividend income", "miscellaneous income", "commission income", "gain on sale", "profit on sale", "foreign exchange gain"]):
            return "OTHER_INCOME"
        # P&L fallback: check for income vs expense indicators before defaulting
        _pnl_income_kws = [
            "income", "revenue", "receipt", "dividend", "interest received",
            "rental income", "rent received", "gain", "profit on sale",
            "other income", "miscellaneous income", "forex gain",
            "exchange gain", "refund", "rebate", "subsidy",
        ]
        _pnl_expense_kws = [
            "expense", "expenses", "cost", "costs", "charge", "charges",
            "loss", "write-off", "write off", "provision", "depreciation",
            "amortization", "amortisation", "interest paid", "bank charges",
            "penalty", "fine",
        ]
        if any(kw in label for kw in _pnl_income_kws):
            return "OTHER_INCOME"
        if any(kw in label for kw in _pnl_expense_kws):
            return "OPERATING_EXPENSE"
        return "UNKNOWN"
        
    # 3. Note / general fallbacks
    if "note" in stmt:
        if any(k in label for k in ["tax", "tds", "advance tax"]):
            return "TAX"
        if any(k in label for k in ["investment", "subsidiary", "shares"]):
            return "INVESTMENT"
        if any(k in label for k in ["security deposit", "deposits"]) and not any(k in label for k in ["received", "payable", "dues", "accrued"]):
            return "NON_CURRENT_ASSET"
        if any(k in label for k in ["borrowings", "loan", "cash credit"]):
            return "CURRENT_LIABILITY"
        if any(k in label for k in ["payable", "creditors", "accrued", "received", "dues"]):
            return "CURRENT_LIABILITY"
        if any(k in label for k in ["receivable", "debtors", "cash", "bank"]):
            return "CURRENT_ASSET"
        if any(k in label for k in ["revenue", "sale", "income"]):
            return "REVENUE"
        if any(k in label for k in ["expense", "purchase", "freight", "vehicle", "insurance", "salaries", "depreciation"]):
            return "OPERATING_EXPENSE"

    if any(k in label for k in ["share capital", "reserves and surplus", "equity", "retained earnings"]):
        return "EQUITY"
    if any(k in label for k in ["cwip", "capital work"]):
        return "FIXED_ASSET"
    if any(k in label for k in ["work in progress", "work-in-progress", "wip"]):
        return "CURRENT_ASSET"
    if any(k in label for k in ["trade receivables", "sundry debtors", "cash and bank", "cash equivalents", "inventories", "stock"]):
        return "CURRENT_ASSET"
    if any(k in label for k in ["trade payables", "sundry creditors", "short term borrowings", "short-term"]):
        return "CURRENT_LIABILITY"
    if any(k in label for k in ["long term borrowings", "long-term borrowings", "deferred tax liabilities"]):
        return "NON_CURRENT_LIABILITY"
    if any(k in label for k in ["property, plant", "equipment", "intangible assets"]):
        return "FIXED_ASSET"
    if any(k in label for k in ["revenue from operations", "sales", "net sales"]):
        return "REVENUE"
        
    return "UNKNOWN"

def build_candidate_retrieval_text(candidate: dict) -> str:
    """Build retrieval text for Candidate Index."""
    parts = [
        candidate.get("label", ""),
        candidate.get("context_path", ""),
        candidate.get("source_statement", ""),
        candidate.get("account_type", "UNKNOWN")
    ]
    note = candidate.get("note_number")
    if note:
        parts.append(f"note {note}")
    return " ".join([clean_text(p) for p in parts if p]).strip()

def build_note_retrieval_text(candidate: dict) -> str:
    """Build retrieval text for Note Index."""
    parts = [
        candidate.get("label", ""),
        f"note {candidate.get('note_number')}" if candidate.get('note_number') else "",
        candidate.get("source_statement", ""),
        candidate.get("account_type", "UNKNOWN")
    ]
    return " ".join([clean_text(p) for p in parts if p]).strip()

def get_aliases_for_field(field_name: str) -> list[str]:
    """Retrieve aliases/synonyms for a CMA field name."""
    load_cma_aliases()
    aliases = _cma_aliases.get(field_name, [])
    
    if not aliases:
        try:
            from app.extractor_ai import FIELD_SEARCH_TERMS
            aliases = FIELD_SEARCH_TERMS.get(field_name, [])
        except ImportError:
            aliases = []
    
    if not aliases:
        aliases = [field_name]
    return list(set([a.lower() for a in aliases]))

def is_impossible(field_type: str, cand_type: str) -> bool:
    """Identify impossible mappings (Phase 4)."""
    # 1. Asset <-> Liability
    if (field_type in ASSET_TYPES and cand_type in LIABILITY_TYPES) or \
       (field_type in LIABILITY_TYPES and cand_type in ASSET_TYPES):
        return True
    # 2. Equity <-> Expense
    if (field_type == "EQUITY" and cand_type in {"OPERATING_EXPENSE", "FINANCE_COST"}) or \
       (field_type in {"OPERATING_EXPENSE", "FINANCE_COST"} and cand_type == "EQUITY"):
        return True
    # 3. Equity <-> Revenue
    if (field_type == "EQUITY" and cand_type in {"REVENUE", "OTHER_INCOME"}) or \
       (field_type in {"REVENUE", "OTHER_INCOME"} and cand_type == "EQUITY"):
        return True
    # 4. Revenue/Income <-> Expense/Finance Cost
    if (field_type in {"REVENUE", "OTHER_INCOME"} and cand_type in {"OPERATING_EXPENSE", "FINANCE_COST"}) or \
       (field_type in {"OPERATING_EXPENSE", "FINANCE_COST"} and cand_type in {"REVENUE", "OTHER_INCOME"}):
        return True
    return False

# Explicit set of OCR candidate labels that are known rollups or computed totals.
# Only these candidates are exempt from used_candidate_indices deduplication.
ROLLUP_CANDIDATE_LABELS: set[str] = {
    # Balance Sheet totals
    "total assets",
    "total current assets",
    "total non-current assets",
    "total equity and liabilities",
    "total shareholders funds",
    "total current liabilities",
    "total non-current liabilities",
    "total liabilities",

    # P&L totals
    "total revenue",
    "total income",
    "total expenses",
    "total expense",
    "total operating expenses",
    "total finance costs",

    # Sub-totals that appear in Notes
    "total borrowings",
    "total trade payables",
    "total provisions",
    "grand total",
    "sub total",
    "subtotal",
}

def _normalise_label(label: str) -> str:
    if label is None:          # Bug fix #7: None label would crash .lower()
        return ""
    return re.sub(r"\s+", " ", label.lower().strip())

TOTAL_FIELDS = {
    "Total Cost of Sales",
    "Operating Profit before interest",
    "Total Outside Liabilities",
    "Total Current Liabilities",
    "Total Term Liabilities",
    "Total Current Assets",
    "Total Assets",
    "Net Working Capital"
}

def get_field_rollup_type(field_name: str) -> str:
    """Classify field into TOTAL or COMPONENT."""
    if field_name in TOTAL_FIELDS or "total" in field_name.lower():
        return "TOTAL"
    return "COMPONENT"

def is_parent_of(parent_cand: dict, child_cand: dict) -> bool:
    """Returns True if parent_cand represents a parent of child_cand."""
    p_lbl = parent_cand.get("normalized_label", "").strip()
    c_ctx = child_cand.get("context_path", "").lower()
    if not p_lbl or not c_ctx:
        return False
    if p_lbl in c_ctx and p_lbl != clean_text(child_cand.get("label", "")):
        return True
    if parent_cand.get("note_number") == child_cand.get("note_number") and parent_cand.get("note_number"):
        if parent_cand.get("candidate_type") in ("SECTION_HEADER", "TOTAL_ROW"):
            return True
    return False

def adjust_score_for_hierarchy(score: float, cand: dict, c_idx: int, field_name: str, candidates: list[dict], direct_hits: dict) -> float:
    """Adjust score based on parent-child hierarchy to prevent direct competition."""
    field_rollup = get_field_rollup_type(field_name)
    
    if field_rollup == "COMPONENT" and cand.get("candidate_type") == "TOTAL_ROW":
        # Component fields must never map to total rows
        return 0.0
        
    if field_rollup == "COMPONENT":
        is_parent = False
        for other_idx, other_info in direct_hits.items():
            if other_idx != c_idx:
                if is_parent_of(cand, other_info["candidate"]):
                    is_parent = True
                    break
        if is_parent:
            score -= 0.40
    elif field_rollup == "TOTAL":
        if cand.get("candidate_type") == "FINANCIAL_LINE_ITEM":
            score -= 0.40
            
    return max(0.0, score)

def expand_children_for_total(total_c_idx: int, candidates: list[dict]) -> list[int]:
    """Find component child candidate indices appearing before the total row on the same page/note."""
    children = []
    total_cand = candidates[total_c_idx]
    page = total_cand.get("page_number")
    note = total_cand.get("note_number")
    stmt = total_cand.get("source_statement")
    
    for idx in range(total_c_idx - 1, max(-1, total_c_idx - 15), -1):
        c = candidates[idx]
        if c.get("page_number") != page or c.get("note_number") != note or c.get("source_statement") != stmt:
            break
        if c.get("candidate_type") == "TOTAL_ROW":
            break
        if c.get("candidate_type") == "FINANCIAL_LINE_ITEM":
            children.append(idx)
    return children

def is_rollup_or_computed(candidate: dict) -> bool:
    """
    Returns True only if candidate is an explicitly known rollup/total row.
    Uses exact label matching (after normalisation) instead of keyword heuristic.
    """
    label = _normalise_label(candidate.get("label", ""))
    if label in ROLLUP_CANDIDATE_LABELS:
        return True
    if label == "total":
        return True
    return False

def compute_alias_overlap(candidate_label: str, field_name: str, aliases: list[str]) -> float:
    """Compute enhanced alias overlap score using Token Overlap, Sorted Token Match, and Token Set Ratio."""
    c_lbl = clean_text(candidate_label)
    if not c_lbl:
        return 0.0
    
    best_overlap = 0.0
    c_tokens = set(c_lbl.split())
    
    for alias in aliases:
        alias_clean = clean_text(alias)
        if alias_clean == c_lbl:
            return 1.0
            
        alias_tokens = set(alias_clean.split())
        if not c_tokens or not alias_tokens:
            continue
            
        # 1. Sorted Token Match (order-insensitive exact match)
        if sorted(c_lbl.split()) == sorted(alias_clean.split()):
            best_overlap = max(best_overlap, 0.98)
            continue
            
        # 2. Token Subset checks
        if alias_tokens.issubset(c_tokens):
            best_overlap = max(best_overlap, 0.90)
        elif c_tokens.issubset(alias_tokens):
            best_overlap = max(best_overlap, 0.85)
            
        # 3. Token Set / Overlap Metrics
        intersect = c_tokens.intersection(alias_tokens)
        if intersect:
            # Token Set Ratio: intersection over smaller set size
            token_set_ratio = len(intersect) / min(len(c_tokens), len(alias_tokens))
            # Jaccard similarity (Token Overlap)
            jaccard = len(intersect) / len(c_tokens.union(alias_tokens))
            
            # Meaningful intersection (excluding common financial noise)
            meaningful_intersect = intersect - FINANCIAL_COMMON_WORDS
            meaningful_ratio = len(meaningful_intersect) / max(len(alias_tokens), len(c_tokens)) if len(alias_tokens) > 0 else 0.0
            
            # When there are no meaningful intersecting tokens (only common financial
            # words like "expenses" or "cost"), discount token-set-ratio entirely so
            # e.g. "Other expenses" doesn't match "Transportation Expenses" via
            # the single common word "expenses".
            tsr_score = token_set_ratio * 0.85 if meaningful_intersect else 0.0
            
            # Combine scores
            score = max(jaccard, tsr_score, meaningful_ratio * 0.8)
            best_overlap = max(best_overlap, score)
                
    return best_overlap

def compute_context_similarity(candidate: dict, field_name: str) -> float:
    """Score based on context_path matching expected hierarchy."""
    expected_paths = CMA_FIELD_HIERARCHY.get(field_name, [])
    if not expected_paths:
        return 0.5
        
    ctx = candidate.get("context_path", "").lower()
    if not ctx:
        return 0.0
        
    matches = sum(1 for seg in expected_paths if seg in ctx)
    if matches == len(expected_paths):
        return 1.0
        
    wrong_hierarchies = {
        "current assets": ["liability", "equity", "non-current", "non current"],
        "non-current assets": ["current liabilities", "current asset", "equity"],
        "current liabilities": ["asset", "equity", "non-current", "non current"],
        "non-current liabilities": ["current asset", "current liabilities", "equity"],
        "equity": ["asset", "liability"],
    }
    
    for expected_seg in expected_paths:
        penalties = wrong_hierarchies.get(expected_seg, [])
        if any(p in ctx for p in penalties):
            return 0.0
            
    if matches > 0:
        return 0.5 + 0.5 * (matches / len(expected_paths))
        
    return 0.2

def compute_statement_similarity(candidate: dict, field_type: str) -> float:
    """Score based on source_statement alignment."""
    stmt = candidate.get("source_statement", "").lower()
    is_bs_field = field_type in ("CURRENT_ASSET", "NON_CURRENT_ASSET", "FIXED_ASSET", "CURRENT_LIABILITY", "NON_CURRENT_LIABILITY", "EQUITY")
    is_pnl_field = field_type in ("REVENUE", "OTHER_INCOME", "OPERATING_EXPENSE", "FINANCE_COST", "TAX")
    
    if is_bs_field:
        if "balance sheet" in stmt:
            return 1.0
        if "profit" in stmt or "loss" in stmt or "p&l" in stmt:
            return 0.2
    elif is_pnl_field:
        if "profit" in stmt or "loss" in stmt or "p&l" in stmt or "revenue" in stmt:
            return 1.0
        if "balance sheet" in stmt:
            return 0.2
    return 0.5

def compute_account_type_score(field_type: str, cand_type: str) -> float:
    """Compute account type alignment score (Phase 4)."""
    if field_type == cand_type:
        return 1.0
    if COMPATIBILITY.get(field_type, {}).get(cand_type, False):
        return 0.5
    return 0.0

def compute_evidence_similarity(candidate: dict, aliases: list[str]) -> float:
    """Score based on alias presence in evidence_text."""
    ev = candidate.get("evidence_text", "").lower()
    if not ev:
        return 0.0
    for alias in aliases:
        if alias in ev:
            return 1.0
    return 0.0

def validate_candidate_post_ranking(cand: dict, field_name: str, field_type: str) -> tuple[float, list[str]]:
    """Apply post-ranking validation (Phase 6)."""
    penalty = 0.0
    failures = []
    
    cand_type = cand.get("account_type", "UNKNOWN")
    
    # 1. Account type validation
    if cand_type != field_type:
        is_compat = COMPATIBILITY.get(field_type, {}).get(cand_type, False)
        if not is_compat:
            penalty += 0.40
            failures.append(f"Account type mismatch: Field {field_type} vs Candidate {cand_type}")
            
    # 2. Hierarchy validation
    expected_paths = CMA_FIELD_HIERARCHY.get(field_name, [])
    if expected_paths:
        ctx = cand.get("context_path", "").lower()
        is_note_page = bool(cand.get("note_number")) or "note" in cand.get("source_statement", "").lower()
        if not is_note_page:
            if not any(seg in ctx for seg in expected_paths):
                penalty += 0.10
                failures.append("Hierarchy segment mismatch")
            
    # 3. Statement validation
    stmt = cand.get("source_statement", "").lower()
    is_bs_field = field_type in ("CURRENT_ASSET", "NON_CURRENT_ASSET", "FIXED_ASSET", "CURRENT_LIABILITY", "NON_CURRENT_LIABILITY", "EQUITY")
    is_pnl_field = field_type in ("REVENUE", "OTHER_INCOME", "OPERATING_EXPENSE", "FINANCE_COST", "TAX")
    
    if is_bs_field and ("profit" in stmt or "p&l" in stmt or "loss" in stmt):
        penalty += 0.40
        failures.append("Balance sheet field in P&L statement")
    elif is_pnl_field and "balance" in stmt:
        penalty += 0.40
        failures.append("P&L field in Balance Sheet")
        
    if (is_bs_field or is_pnl_field) and "cash flow" in stmt:
        penalty += 0.95
        failures.append("BS/P&L field in Cash Flow statement (Hard Rejected)")

    # 3.b Note source type/semantic contamination validation (Phase 6)
    label_lower = cand.get("label", "").lower()
    ctx_lower = cand.get("context_path", "").lower()
    # Bug fix #2: exclude FINANCE_COST fields from the income-field check.
    # "Interest on CC", "Interest on TL", "Other interests", "Total Interest"
    # all contain "interest" but are FINANCE_COST, not income.
    is_income_field = (
        field_type != "FINANCE_COST"
        and (
            "income" in field_name.lower()
            or "revenue" in field_name.lower()
            or "interest" in field_name.lower()
        )
    )
    is_expense_field = "expense" in field_name.lower() or "cost" in field_name.lower() or "interest paid" in field_name.lower()
    
    if is_income_field and any(w in ctx_lower or w in label_lower for w in ["interest paid", "interest expense", "finance cost"]):
        penalty += 0.80
        failures.append("Note source type mismatch: Income field mapped to finance cost/interest expense note")
    if is_expense_field and any(w in ctx_lower or w in label_lower for w in ["interest income", "interest received", "other income"]):
        penalty += 0.80
        failures.append("Note source type mismatch: Expense field mapped to interest/other income note")

    # Interest Income vs Interest Refund / Finance Cost
    if "interest" in field_name.lower() and "income" in field_name.lower():
        if any(w in label_lower for w in ["refund", "paid", "finance", "expense", "charges"]):
            penalty += 0.80
            failures.append("Contamination: Interest Income matched to refund/expense")
            
    # Advance Tax vs Deferred Tax
    if "advance tax" in field_name.lower() or "tds" in field_name.lower():
        if "deferred" in label_lower:
            penalty += 0.80
            failures.append("Contamination: Advance Tax matched to Deferred Tax")
    if "deferred tax" in field_name.lower():
        if "advance" in label_lower or "tds" in label_lower:
            penalty += 0.80
            failures.append("Contamination: Deferred Tax matched to Advance Tax/TDS")
            
    # Other Income vs Interest Income
    if field_name.lower() == "other income":
        if any(w in label_lower for w in ["interest", "dividend", "royalty"]):
            penalty += 0.60
            failures.append("Contamination: Other Income matched to Interest/Dividend/Royalty")
        
    # 4. Jammed/corrupted row validation
    if cand.get("is_jammed", False):
        aliases = get_aliases_for_field(field_name)
        alias_score = compute_alias_overlap(cand.get("label", ""), field_name, aliases)
        if alias_score == 1.0:
            penalty += 0.15
            failures.append("Jammed/corrupted row in parsed tables (Exact Match Bonus)")
        else:
            penalty += 0.45
            failures.append("Jammed/corrupted row in parsed tables")

    # 4.b Jammed single-digit value penalty (misaligned note numbers)
    if cand.get("is_jammed", False):
        curr_v = str(cand.get("current_year_value", "")).strip()
        prev_v = str(cand.get("previous_year_value", "")).strip()
        is_curr_single = curr_v.isdigit() and len(curr_v) == 1
        is_prev_single = prev_v.isdigit() and len(prev_v) == 1
        if (curr_v and is_curr_single) or (prev_v and is_prev_single):
            penalty += 0.80
            failures.append("Jammed row with single-digit value (likely shifted note number)")
        
    # 5. Null values penalty
    curr_v = cand.get("current_year_value")
    prev_v = cand.get("previous_year_value")
    if (curr_v is None or curr_v == "") and (prev_v is None or prev_v == ""):
        penalty += 0.60
        failures.append("Candidate has no current or previous year values")
        
    # 6. Zero token overlap penalty — candidate shares no meaningful tokens with field
    cand_lbl = clean_text(cand.get("label", ""))
    field_lbl = clean_text(field_name)
    cand_tokens = set(cand_lbl.split()) - FINANCIAL_COMMON_WORDS
    field_tokens = set(field_lbl.split()) - FINANCIAL_COMMON_WORDS
    if cand_tokens and field_tokens and not (cand_tokens & field_tokens):
        # Check for substring-level overlap (handles "transport" ↔ "transportation")
        # Requires both tokens to be >= 3 chars to avoid false positives like "cc" in "accumulated"
        has_substring_overlap = any(
            len(ct) >= 3 and len(ft) >= 3 and (ct in ft or ft in ct)
            for ct in cand_tokens
            for ft in field_tokens
        )
        if not has_substring_overlap:
            penalty += 0.50
            failures.append("Zero meaningful token overlap between candidate and field name")

    # 7. Long label penalty (Phase 6)
    words = cand.get("label", "").split()
    if len(words) > 8:
        aliases = get_aliases_for_field(field_name)
        alias_score = compute_alias_overlap(cand.get("label", ""), field_name, aliases)
        if alias_score > 0.0:
            penalty += 0.10
            failures.append(f"Label is long ({len(words)} words) but has alias overlap")
        else:
            penalty += 0.35
            failures.append(f"Label is too long ({len(words)} words)")
        
    return penalty, failures

def priority_field_recovery(
    field_name: str,
    field_type: str,
    aliases: list[str],
    candidates: list[dict],
    vectorizer,
    field_query_text: str,
    used_candidate_indices: set = None
) -> list[dict]:
    """Phase 7: Missing Field Recovery (No LLM)."""
    recovered = []
    f_vec = vectorizer.transform([field_query_text])
    
    for c_idx, c in enumerate(candidates):
        cand_type = c.get("account_type", "UNKNOWN")
        if is_impossible(field_type, cand_type):
            continue
            
        lbl = c.get("normalized_label", "")
        ctx = c.get("context_path", "").lower()
        ev = c.get("evidence_text", "").lower()
        
        has_match = False
        for alias in aliases:
            if alias in lbl or alias in ctx or alias in ev:
                has_match = True
                break
                
        if has_match:
            alias_score = compute_alias_overlap(c.get("label", ""), field_name, aliases)
            hier_score = compute_context_similarity(c, field_name)
            stmt_score = compute_statement_similarity(c, field_type)
            act_score = compute_account_type_score(field_type, cand_type)
            ev_score = compute_evidence_similarity(c, aliases)
            
            cand_text = c.get("retrieval_text", "")
            c_vec = vectorizer.transform([cand_text])
            sim = cosine_similarity(f_vec, c_vec)[0][0]
            
            score = (
                0.35 * alias_score +
                0.25 * hier_score +
                0.15 * stmt_score +
                0.10 * act_score +
                0.10 * ev_score +
                get_setting("tfidf_weight", 0.05) * sim
            )
            
            if c.get("is_main_statement", False):
                score += 0.15
            if c.get("is_jammed", False):
                score -= 0.05
                
            if used_candidate_indices and c_idx in used_candidate_indices and not is_rollup_or_computed(c):
                continue
                
            score = adjust_score_for_hierarchy(score, c, c_idx, field_name, candidates, {c_idx: {"candidate": c}})
            score = max(0.0, min(1.0, score))
            
            penalty, failures = validate_candidate_post_ranking(c, field_name, field_type)
            adj_score = max(0.0, score - penalty)
            
            if adj_score >= 0.20:
                recovered.append({
                    "c_idx": c_idx,
                    "candidate": c,
                    "score": score,
                    "adjusted_score": adj_score,
                    "sim": sim,
                    "alias": alias_score,
                    "hierarchy": hier_score,
                    "statement": stmt_score,
                    "account_type": act_score,
                    "evidence": ev_score,
                    "failures": failures,
                    "source": "recovery"
                })
                
    recovered.sort(key=lambda x: -x["adjusted_score"])
    return recovered

def llm_verification_call(
    field_name: str,
    field_account_type: str,
    candidates: list[dict]
) -> tuple[dict, float, str]:
    """Phase 8: LLM Verification (Only run when 0.85 <= score < 0.95)."""
    from openai import OpenAI
    
    client = OpenAI(api_key=os.environ.get("OPENAI_API_KEY"))
    model = os.environ.get("OPENAI_MODEL", "gpt-4o")
    
    candidates_list_str = []
    for idx, c in enumerate(candidates):
        candidates_list_str.append(
            f"Candidate #{idx}:\n"
            f"  Label: '{c.get('label')}'\n"
            f"  Context Path: '{c.get('context_path')}'\n"
            f"  Note Number: '{c.get('note_number')}'\n"
            f"  Evidence Text: '{c.get('evidence_text', '')}'\n"
        )
    candidates_formatted = "\n".join(candidates_list_str)
    
    system_prompt = (
        "You are a precise financial mapping assistant. Select the candidate that best represents the given CMA field.\n"
        "Respond with a raw JSON object only. Do NOT include any markdown code blocks, explanation, or chain-of-thought."
    )
    user_prompt = f"""CMA FIELD: '{field_name}'
CMA ACCOUNT TYPE: {field_account_type}

TOP 3 RETRIEVED CANDIDATES:
{candidates_formatted}

Which candidate best represents the field '{field_name}'?
Return a JSON object:
{{
  "selected_index": <0, 1, 2 or -1 if none match>,
  "confidence": <float between 0.0 and 1.0>,
  "reason": "<short explanation>"
}}"""

    try:
        response = client.chat.completions.create(
            model=model,
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt}
            ],
            temperature=0.0
        )
        content = response.choices[0].message.content.strip()
        if content.startswith("```"):
            content = re.sub(r"^```(?:json)?\n", "", content)
            content = re.sub(r"\n```$", "", content)
        res = json.loads(content)
        idx = res.get("selected_index", -1)
        if idx >= 0 and idx < len(candidates):
            return candidates[idx], res.get("confidence", 0.90), res.get("reason", "LLM verified")
    except Exception as e:
        logger.warning(f"LLM verification failed: {e}")

    # Bug fix #3: return None so the caller treats this as LLM rejected, not a fallback match
    return None, 0.0, "LLM verification failed"

class BorrowingsParser:
    @staticmethod
    def parse_borrowings(candidates: list[dict]) -> dict:
        results = {}
        borrowing_notes = {"4"}  # Directly search Note 4
        for c in candidates:
            ctx = c.get("context_path", "").lower()
            lbl = c.get("label", "").lower()
            if "borrowing" in ctx or "borrowing" in lbl or "loans" in ctx or "loans" in lbl:
                note = c.get("note_number")
                if note:
                    borrowing_notes.add(note)
                    
        borrowing_cands = []
        for c in candidates:
            note = str(c.get("note_number") or "")
            ctx = c.get("context_path", "").lower()
            lbl = c.get("label", "").lower()
            if note in borrowing_notes or "borrowing" in ctx or "loan" in ctx or "borrowing" in lbl or "secured" in lbl or "unsecured" in lbl:
                if c.get("candidate_type") in ("FINANCIAL_LINE_ITEM", "TOTAL_ROW"):
                    borrowing_cands.append(c)
                    
        for c in borrowing_cands:
            lbl = c.get("label", "").lower()
            ctx = c.get("context_path", "").lower()
            combined = lbl + " " + ctx
            
            # Skip totals/subtotals that don't represent specific line items unless needed
            if "total borrowings" in lbl or "total outstanding" in lbl:
                continue

            # Short Term loans from Applicant Bank
            if any(w in combined for w in ["applicant bank", "sbi", "state bank", "lead bank"]) and \
               any(w in combined for w in ["cc", "cash credit", "working capital", "short term"]):
                if not any(w in combined for w in ["other bank", "other banks", "directors", "unsecured"]):
                    results["Short Term loans from Applicant Bank"] = c

            # Short Term loans From Other banks
            elif any(w in combined for w in ["other bank", "other banks", "borrowings from other"]) and \
                 any(w in combined for w in ["cc", "cash credit", "working capital", "short term"]):
                if not any(w in combined for w in ["applicant", "sbi", "state bank", "directors", "unsecured"]):
                    results["Short Term loans From Other banks"] = c

            # Unsecured Loans from Directors
            elif any(w in combined for w in ["director", "directors", "promoter", "promoters", "relative", "relatives"]) and \
                 any(w in combined for w in ["unsecured", "loan from"]):
                if not any(w in combined for w in ["bank", "secured"]):
                    results["Unsecured Loans from Directors"] = c

            # Term Loan from Bank
            elif any(w in combined for w in ["term loan", "long term loan", "secured term loan", "tl from"]) and \
                 any(w in combined for w in ["bank", "banks"]):
                if not any(w in combined for w in ["short term", "current maturity", "current maturities", "director", "unsecured", "other bank"]):
                    results["Term Loan from Bank"] = c

            # Other term Liabilities
            elif any(w in combined for w in ["other term", "other long term", "other non-current", "long term provisions"]):
                if not any(w in combined for w in ["short term", "director", "unsecured", "security deposit", "statutory dues", "term loan", "secured loan", "from bank", "working capital"]):
                    results["Other term Liabilities"] = c

            # Other Statutory Liabilities
            elif any(w in combined for w in ["statutory", "dues", "payable", "taxes", "gst", "tds", "provident", "pf", "esi", "withholding"]):
                if not any(w in combined for w in ["unsecured loan", "term loan", "cc limit", "assets"]):
                    results["Other Statutory Liabilities"] = c
                    
        return results

class EquityParser:
    @staticmethod
    def parse_equity(candidates: list[dict]) -> dict:
        results = {}
        equity_notes = set()
        
        for c in candidates:
            lbl = c.get("label", "").lower()
            ctx = c.get("context_path", "").lower()
            if "share capital" in lbl or "share capital" in ctx or "reserves" in lbl or "reserves" in ctx or "surplus" in lbl or "surplus" in ctx:
                note = c.get("note_number")
                if note:
                    equity_notes.add(note)
                    
        equity_cands = []
        for c in candidates:
            note = c.get("note_number")
            ctx = c.get("context_path", "").lower()
            if note in equity_notes or "equity" in ctx or "reserves" in ctx:
                if c.get("candidate_type") == "FINANCIAL_LINE_ITEM":
                    equity_cands.append(c)
                    
        for c in equity_cands:
            lbl = c.get("label", "").lower()
            
            if any(w in lbl for w in ["securities premium", "share premium"]):
                results["Share Premium"] = c
            elif any(w in lbl for w in ["revaluation reserve"]):
                results["Revaluation Reserve"] = c
            elif any(w in lbl for w in ["share capital", "equity share capital"]):
                results["Capital"] = c
            elif any(w in lbl for w in ["general reserve"]):
                results["General Reserve"] = c
            elif any(w in lbl for w in ["retained earnings", "surplus in statement of profit and loss"]):
                results["Retained Earnings"] = c
                
        return results

class TaxParser:
    @staticmethod
    def parse_tax(candidates: list[dict]) -> dict:
        results = {}
        for c in candidates:
            lbl = c.get("label", "").lower()
            ctx = c.get("context_path", "").lower()
            
            if any(w in lbl for w in ["tds receivable", "tds", "tax deducted at source"]):
                results["TDS"] = c
            elif any(w in lbl for w in ["advance tax", "payment of tax", "advance payment of tax"]):
                results["Advance Tax"] = c
            elif any(w in lbl for w in ["deferred tax"]):
                if any(w in lbl or w in ctx for w in ["asset", "assets"]):
                    results["Deferred Tax Asset"] = c
                elif any(w in lbl or w in ctx for w in ["liability", "liabilities"]):
                    results["Deferred Tax Liability"] = c
        return results

class FixedAssetParser:
    @staticmethod
    def parse_fixed_assets(candidates: list[dict]) -> dict:
        results = {}
        for c in candidates:
            lbl = c.get("label", "").lower()
            ctx = c.get("context_path", "").lower()
            combined = lbl + " " + ctx
            
            # Capital expenditure in work-in-process
            if any(w in lbl for w in ["capital work-in-progress", "capital work in progress", "cwip", "capital expenditure in work-in-process", "work-in-process", "work in process"]):
                if not any(w in lbl for w in ["tangible", "intangible"]):
                    results["Capital expenditure in work-in-process"] = c
            
            # Gross Block / Cost Column parsing
            elif any(w in lbl for w in ["gross block", "gross carrying value", "gross block total", "cost of fixed assets", "property, plant and equipment", "tangible assets", "total tangible assets"]):
                # Looking for closing cost column value
                if not any(w in lbl for w in ["net block", "depreciation", "accumulated", "cwip"]):
                    results["Gross Block"] = c
                    
            elif any(w in lbl for w in ["accumulated depreciation", "depreciation to date", "depreciation reserve"]):
                results["Depreciation to Date"] = c
            elif any(w in lbl for w in ["net block", "net carrying value", "net block total"]):
                results["Net Block"] = c
            elif any(w in lbl for w in ["investment in others", "investments in others", "non-current investments", "non current investments"]):
                if not any(w in lbl for w in ["subsidiary", "group company"]):
                    results["Investment in Others"] = c
            elif any(w in lbl for w in ["security deposit", "security deposits", "rental deposit", "office deposit"]):
                if not any(w in lbl for w in ["deferred tax", "investment"]):
                    results["Security Deposits"] = c
            elif any(w in lbl for w in ["deferred tax asset", "dta net", "deferred tax assets"]):
                if not any(w in lbl for w in ["liability"]):
                    results["Deferred Tax Asset"] = c
        return results

class OtherExpenseParser:
    @staticmethod
    def parse_other_expenses(candidates: list[dict]) -> dict:
        results = {}
        for c in candidates:
            lbl = c.get("label", "").lower()
            
            if "insurance" in lbl:
                results["Insurance"] = c
            elif "transport" in lbl:
                results["Transport Expenses"] = c
            elif any(w in lbl for w in ["vehicle running", "vehicle expense", "motor car"]):
                results["Vehicle Running Expenses"] = c
            elif "selling" in lbl or "distribution" in lbl:
                results["Selling Expenses"] = c
            elif "administrative" in lbl or "admin" in lbl:
                results["Administrative Expenses"] = c
            elif any(w in lbl for w in ["professional fees", "legal and professional"]):
                results["Professional Fees"] = c
            elif any(w in lbl for w in ["legal fees", "legal expenses"]):
                results["Legal Fees"] = c
            elif any(w in lbl for w in ["repair & maintenance", "repairs and maintenance", "repair & maintainance"]):
                results["Repair & Maintenance"] = c
            elif any(w in lbl for w in ["rates & taxes", "rates and taxes", "rate & tax"]):
                results["Rates & Taxes"] = c
            elif any(w in lbl for w in ["business promotion", "promotion expenses", "advertisement"]):
                results["Business Promotion Expenses"] = c
        return results

def retrieve_hierarchical(field_name: str, field_type: str, candidates: list[dict], aliases: list[str], used_candidate_indices: set = None) -> tuple[Optional[dict], float, list[dict]]:
    """
    Implements Hierarchical Retrieval (Phase 5):
    Field -> Note Retrieval -> Parent Retrieval -> Child Retrieval -> Winner
    """
    # Determine the target section_key
    section_key = "unknown"
    for skey, meta in CMA_SECTIONS.items():
        if field_name in meta["fields"]:
            section_key = skey
            break

    # Build keywords for section matching
    section_keywords = []
    anti_keywords = []
    if section_key == "pnl":
        section_keywords = ["profit", "loss", "revenue", "operating", "income", "expense", "p&l", "statement of profit", "statement of loss"]
        anti_keywords = ["payable", "receivable", "advances", "assets", "liabilities"]
    elif section_key in ["liabilities", "capital_structure"]:
        section_keywords = ["liability", "liabilities", "borrowing", "equity", "capital", "reserve", "surplus", "balance sheet"]
        anti_keywords = ["receivable", "assets"]
    elif section_key in ["assets", "working_capital"]:
        section_keywords = ["asset", "assets", "receivable", "inventory", "cash", "advance", "investment", "balance sheet"]
        anti_keywords = ["payable", "liabilities", "equity", "expenses"]

    note_candidates = []
    expected_hierarchy = CMA_FIELD_HIERARCHY.get(field_name, [])
    
    is_borrowing = (
        "borrowing" in field_name.lower()
        or "loan" in field_name.lower()
        # Bug fix #1: 'bank' alone is too broad — it catches 'Cash & Bank Balances'
        # and 'Bank Finance'. Require 'bank' alongside a borrowing qualifier.
        or ("bank" in field_name.lower() and any(
            w in field_name.lower() for w in ["loan", "term", "cc", "credit", "finance"]
        ))
    )
    is_equity = any(w in field_name.lower() for w in ["share", "premium", "reserve", "worth", "capital"])
    is_tax = "tax" in field_name.lower() or "tds" in field_name.lower()
    is_fixed_asset = any(w in field_name.lower() for w in ["block", "depreciation", "cwip", "capital expenditure"])
    
    for c_idx, c in enumerate(candidates):
        if used_candidate_indices and c_idx in used_candidate_indices and not is_rollup_or_computed(c):
            continue
        # Check generalized section anti-aliases
        c_lbl_lower = c.get("label", "").lower()
        c_ctx_lower = c.get("context_path", "").lower()
        c_stmt_lower = c.get("source_statement", "").lower()
        combined_text = c_lbl_lower + " " + c_ctx_lower + " " + c_stmt_lower
        
        if anti_keywords:
            has_anti = any(ak in combined_text for ak in anti_keywords)
            if has_anti:
                # Bypass rejection if it matches one of the aliases exactly
                is_exact_alias = any(clean_text(c.get("label", "")) == clean_text(a) for a in aliases)
                if not is_exact_alias:
                    continue

        c_ctx = c.get("context_path", "").lower()
        c_lbl = c.get("label", "").lower()
        
        match = False
        if is_borrowing and ("borrowing" in c_ctx or "borrowing" in c_lbl or "loan" in c_ctx or "loan" in c_lbl):
            match = True
        elif is_equity and ("equity" in c_ctx or "equity" in c_lbl or "reserve" in c_ctx or "reserve" in c_lbl or "capital" in c_ctx or "capital" in c_lbl):
            match = True
        elif is_tax and ("tax" in c_ctx or "tax" in c_lbl or "tds" in c_ctx or "tds" in c_lbl):
            match = True
        elif is_fixed_asset and ("fixed asset" in c_ctx or "fixed asset" in c_lbl or "property" in c_ctx or "property" in c_lbl or "block" in c_ctx or "block" in c_lbl):
            match = True
        elif not (is_borrowing or is_equity or is_tax or is_fixed_asset):
            # For general fields, filter candidates that have section keyword matching
            if not section_keywords or any(sk in combined_text for sk in section_keywords):
                match = True
            
        if match:
            note_candidates.append(c)
            
    if not note_candidates:
        note_candidates = candidates
        # Re-apply used_candidate_indices filter after fallback so
        # claimed non-rollup candidates aren't silently re-introduced
        # (which causes double-mapped warnings downstream).
        if used_candidate_indices:
            note_candidates = [
                c for i, c in enumerate(candidates)
                if i not in used_candidate_indices or is_rollup_or_computed(c)
            ]
        
    parent_candidates = [c for c in note_candidates if c.get("candidate_type") in ("SECTION_HEADER", "TOTAL_ROW", "NOTE_HEADER")]
    best_parent = None
    best_parent_score = -1.0
    
    if parent_candidates and expected_hierarchy:
        for p in parent_candidates:
            p_lbl = clean_text(p.get("label", ""))
            p_score = sum(1 for seg in expected_hierarchy if seg in p_lbl)
            if p_score > best_parent_score:
                best_parent_score = p_score
                best_parent = p
                
    child_candidates = []
    if best_parent:
        cid = best_parent.get("candidate_id")
        # Bug fix #6: candidate_id=0 is falsy — use explicit 'is not None' guard
        if cid is not None:
            p_id = cid
        elif best_parent in candidates:
            p_id = candidates.index(best_parent)
        else:
            p_id = None
        child_candidates = [c for c in note_candidates if c.get("parent_id") == p_id and c.get("candidate_type") in ("FINANCIAL_LINE_ITEM", "TOTAL_ROW")]
        
    if not child_candidates:
        child_candidates = [c for c in note_candidates if c.get("candidate_type") in ("FINANCIAL_LINE_ITEM", "TOTAL_ROW")]
        
    ranked_candidates = []
    all_direct_hits = {id(cc): {"candidate": cc} for cc in child_candidates}
    for c in child_candidates:
        alias_score = compute_alias_overlap(c.get("label", ""), field_name, aliases)
        context_score = compute_context_similarity(c, field_name)
        stmt_score = compute_statement_similarity(c, field_type)
        acc_score = compute_account_type_score(field_type, c.get("account_type", "UNKNOWN"))
        evidence_score = compute_evidence_similarity(c, aliases)
        
        base_score = 0.4 * alias_score + 0.2 * context_score + 0.1 * stmt_score + 0.2 * acc_score + 0.1 * evidence_score
        
        # Section Context Boost
        combined_text = (c.get("label", "") + " " + c.get("context_path", "") + " " + c.get("source_statement", "")).lower()
        if section_keywords and any(sk in combined_text for sk in section_keywords):
            base_score = min(1.0, base_score + 0.10)
            
        penalty, failures = validate_candidate_post_ranking(c, field_name, field_type)
        final_score = max(0.0, base_score - penalty)
        
        final_score = adjust_score_for_hierarchy(final_score, c, 0, field_name, candidates, all_direct_hits)
        
        ranked_candidates.append({
            "candidate": c,
            "score": base_score,
            "adjusted_score": final_score,
            "sim": 0.5,
            "alias": alias_score,
            "hierarchy": context_score,
            "statement": stmt_score,
            "account_type": acc_score,
            "evidence": evidence_score,
            "failures": failures
        })
        
    ranked_candidates.sort(key=lambda x: x["adjusted_score"], reverse=True)
    winner = ranked_candidates[0] if ranked_candidates and ranked_candidates[0]["adjusted_score"] > 0.0 else None
    
    # If winner is a total row for a component field, expand children and re-rank
    if winner and winner["candidate"].get("candidate_type") == "TOTAL_ROW":
        child_indices = expand_children_for_total(
            next((i for i, c in enumerate(candidates) if c is winner["candidate"]), -1),
            candidates
        )
        if child_indices:
            child_ranked = []
            for ci in child_indices:
                if ci >= 0 and ci < len(candidates):
                    cc = candidates[ci]
                    alias_score = compute_alias_overlap(cc.get("label", ""), field_name, aliases)
                    context_score = compute_context_similarity(cc, field_name)
                    stmt_score = compute_statement_similarity(cc, field_type)
                    acc_score = compute_account_type_score(field_type, cc.get("account_type", "UNKNOWN"))
                    evidence_score = compute_evidence_similarity(cc, aliases)
                    base_score = 0.4 * alias_score + 0.2 * context_score + 0.1 * stmt_score + 0.2 * acc_score + 0.1 * evidence_score
                    
                    # Section Context Boost
                    combined_text_c = (cc.get("label", "") + " " + cc.get("context_path", "") + " " + cc.get("source_statement", "")).lower()
                    if section_keywords and any(sk in combined_text_c for sk in section_keywords):
                        base_score = min(1.0, base_score + 0.10)
                        
                    penalty, failures = validate_candidate_post_ranking(cc, field_name, field_type)
                    final_score = max(0.0, base_score - penalty)
                    child_ranked.append({
                        "candidate": cc, "score": base_score, "adjusted_score": final_score,
                        "sim": 0.5, "alias": alias_score, "hierarchy": context_score,
                        "statement": stmt_score, "account_type": acc_score,
                        "evidence": evidence_score, "failures": failures, "source": "total_expansion"
                    })
            child_ranked.sort(key=lambda x: -x["adjusted_score"])
            if child_ranked and child_ranked[0]["adjusted_score"] > winner["adjusted_score"]:
                ranked_candidates = child_ranked + ranked_candidates
                winner = child_ranked[0]
    
    winner_cand = winner["candidate"] if winner else None
    winner_score = winner["adjusted_score"] if winner else 0.0
    
    return winner_cand, winner_score, ranked_candidates


def map_candidates_to_fields(
    candidates: list[dict],
    current_fy: str,
    previous_fy: str,
    unit: str,
) -> dict:
    """
    Retrieval-First CMA Mapping Engine.
    """
    if not candidates:
        logger.warning("No candidates provided for mapping.")
        return {}

    priority_fields_debug = {}
    parser_used_fields = set()

    # Filter out candidates with empty or null label first
    candidates = [c for c in candidates if c.get("label")]

    # Filter candidates to only allow FINANCIAL_LINE_ITEM and TOTAL_ROW
    from app.ocr_normalizer import classify_candidate_type
    filtered_candidates = []
    for c in candidates:
        c_type = c.get("candidate_type")
        if not c_type:
            c_type = classify_candidate_type(c)
            c["candidate_type"] = c_type
        if c_type in ("FINANCIAL_LINE_ITEM", "TOTAL_ROW"):
            filtered_candidates.append(c)
    candidates = filtered_candidates

    # Phase 2: Enrich all candidates
    for c in candidates:
        c["account_type"] = classify_candidate(c)
        c["normalized_label"] = clean_text(c.get("label", ""))
        c["retrieval_text"] = build_candidate_retrieval_text(c)

    # Run Priority Mapper first (Phase 1 — bypasses TF-IDF for priority fields)
    priority_mapped = {}
    try:
        from app.priority_mapper import run_priority_mapping
        priority_mapped = run_priority_mapping(candidates)
    except Exception as e:
        logger.warning(f"Priority mapper failed: {e}")

    # Build Note candidates subset for Note Index
    note_candidates_subset = []
    for idx, c in enumerate(candidates):
        if c.get("note_number") or "note" in c.get("source_statement", "").lower():
            note_candidates_subset.append((idx, c))

    # Phase 4: Retrieval Dual Index - build retrieval text
    all_candidate_texts = [c["retrieval_text"] for c in candidates]
    all_note_texts = [build_note_retrieval_text(c) for _, c in note_candidates_subset]

    # Prepare field queries
    field_queries = []
    field_metadata = []
    for section_key, meta in CMA_SECTIONS.items():
        for field in meta["fields"]:
            aliases = get_aliases_for_field(field)
            f_type = CMA_FIELD_ACCOUNT_TYPES.get(field, "UNKNOWN")
            query_str = " ".join([field] + aliases + [meta["label"], f_type])
            field_queries.append(clean_text(query_str))
            field_metadata.append({
                "field_name": field,
                "section_key": section_key,
                "field_type": f_type,
                "aliases": aliases,
                "query_text": clean_text(query_str)
            })

    # Fit TF-IDF Vectorizer on candidate texts + note texts + field queries
    vectorizer = TfidfVectorizer(analyzer='char_wb', ngram_range=(2, 4), max_features=10000)
    all_corpus = all_candidate_texts + all_note_texts + field_queries
    vectorizer.fit(all_corpus)

    # Build Dual Matrices
    cand_matrix = vectorizer.transform(all_candidate_texts)
    fields_matrix = vectorizer.transform(field_queries)

    # Compute cosine similarity
    sim_cand_matrix = cosine_similarity(fields_matrix, cand_matrix)
    sim_note_matrix = None
    if all_note_texts:
        note_matrix = vectorizer.transform(all_note_texts)
        sim_note_matrix = cosine_similarity(fields_matrix, note_matrix)

    mapped_results = {}
    used_candidate_indices = set()
    candidate_usage_count = {}
    is_mock = (os.environ.get("OPENAI_API_KEY", "").lower() == "mock") or not os.environ.get("OPENAI_API_KEY")

    # Pre-populate with Priority Mapper results (bypasses TF-IDF for priority fields)
    resolved_priority_fields = set()
    for fname, res in priority_mapped.items():
        if res.get("current_year_value") is not None and res.get("confidence", 0) >= 0.7:
            mapped_results[fname] = res
            resolved_priority_fields.add(fname)
            winning_cand = res.get("candidate")
            if winning_cand is not None and not is_rollup_or_computed(winning_cand):
                try:
                    winning_idx = candidates.index(winning_cand)
                    used_candidate_indices.add(winning_idx)
                    if winning_idx not in candidate_usage_count:
                        candidate_usage_count[winning_idx] = []
                    candidate_usage_count[winning_idx].append(fname)
                except ValueError:
                    pass
        # If not resolved, don't pre-populate — let generic mapper try

    # Priority field mapping pass first
    priority_fields_to_process = []
    general_fields_to_process = []
    
    for idx, f_meta in enumerate(field_metadata):
        field_name = f_meta["field_name"]
        # Skip fields already resolved by the priority mapper
        if field_name in resolved_priority_fields:
            continue
        # Check if this field or any mapping priority counterpart is in PRIORITY_FIELD_MAP
        is_priority = is_priority_field(field_name)
        if is_priority:
            priority_fields_to_process.append((idx, f_meta))
        else:
            general_fields_to_process.append((idx, f_meta))

    # Process priority fields first, then general fields
    all_fields_to_process = priority_fields_to_process + general_fields_to_process

    for idx, f_meta in all_fields_to_process:
        field_name = f_meta["field_name"]
        field_type = f_meta["field_type"]
        aliases = f_meta["aliases"]
        query_text = f_meta["query_text"]
        is_priority = is_priority_field(field_name)

        best_cand = None
        decision_reason = "No candidate match found"

        # Check if we have a match from dedicated parsers (Phase 7)
        parsed_match = None
        unused_candidates = [c for c_i, c in enumerate(candidates) if c_i not in used_candidate_indices or is_rollup_or_computed(c)]
        if field_name in ["Short Term loans from Applicant Bank", "Short Term loans From Other banks", "Other term Liabilities"]:
            borrowing_results = BorrowingsParser.parse_borrowings(unused_candidates)
            if field_name in borrowing_results:
                parsed_match = borrowing_results[field_name]
        elif field_name in ["Share Premium", "Revaluation Reserve", "Capital", "General Reserve", "Retained Earnings"]:
            equity_results = EquityParser.parse_equity(unused_candidates)
            if field_name in equity_results:
                parsed_match = equity_results[field_name]
        elif field_name in ["Advance Tax/TDS", "Deferred Tax Asset", "Deferred Tax Liability", "TDS", "Advance Tax"]:
            tax_results = TaxParser.parse_tax(unused_candidates)
            tax_lookup = field_name
            if field_name == "Advance Tax/TDS" and "Advance Tax" in tax_results:
                tax_lookup = "Advance Tax"
            if tax_lookup in tax_results:
                parsed_match = tax_results[tax_lookup]
        elif field_name in ["Gross Block", "Net Block", "Depreciation to Date", "Capital expenditure in work-in-process", "Investment in Others"]:
            fa_results = FixedAssetParser.parse_fixed_assets(unused_candidates)
            if field_name in fa_results:
                parsed_match = fa_results[field_name]
        elif field_name in ["Insurance", "Transport Expenses", "Vehicle Running Expenses", "Selling Expenses", "Administrative Expenses", "Professional Fees", "Legal Fees", "Repair & Maintenance", "Rates & Taxes", "Business Promotion Expenses"]:
            exp_results = OtherExpenseParser.parse_other_expenses(unused_candidates)
            if field_name in exp_results:
                parsed_match = exp_results[field_name]

        best_match = None
        validated_candidates = []
        rejected_candidates_log = []

        if parsed_match is not None:
            parser_used_fields.add(field_name)
            try:
                c_idx = candidates.index(parsed_match)
            except ValueError:
                c_idx = -1
            if c_idx >= 0 and c_idx in used_candidate_indices and not is_rollup_or_computed(parsed_match):
                # Bug fix #8: don't silently discard the parser result — log it and
                # fall through to hierarchical retrieval for a runner-up.
                logger.debug(
                    f"Bug #8: parser match '{parsed_match.get('label')}' already used "
                    f"for {field_name}; falling through to hierarchical retrieval."
                )
                parsed_match = None
        if parsed_match is not None:
            alias_score = compute_alias_overlap(parsed_match["label"], field_name, aliases)
            hier_score = compute_context_similarity(parsed_match, field_name)
            stmt_score = compute_statement_similarity(parsed_match, field_type)
            act_score = compute_account_type_score(field_type, parsed_match.get("account_type", "UNKNOWN"))
            ev_score = compute_evidence_similarity(parsed_match, aliases)
            
            base_score = 0.4 * alias_score + 0.2 * hier_score + 0.1 * stmt_score + 0.2 * act_score + 0.1 * ev_score
            val_penalty, val_failures = validate_candidate_post_ranking(parsed_match, field_name, field_type)
            adjusted_score = max(0.20, base_score - val_penalty)
            
            best_match = {
                "c_idx": c_idx,
                "candidate": parsed_match,
                "score": base_score,
                "adjusted_score": adjusted_score,
                "sim": 1.0,
                "alias": alias_score,
                "hierarchy": hier_score,
                "statement": stmt_score,
                "account_type": act_score,
                "evidence": ev_score,
                "failures": val_failures,
                "source": "dedicated_parser"
            }
            validated_candidates.append(best_match)
        else:
            # Phase 5: Hierarchical Retrieval (Note -> Parent -> Child -> Winner)
            winner_cand, winner_score, ranked = retrieve_hierarchical(field_name, field_type, candidates, aliases, used_candidate_indices)
            validated_candidates = ranked
            if winner_cand:
                for item in ranked:
                    if item["candidate"] is winner_cand:
                        best_match = item
                        best_match["c_idx"] = candidates.index(winner_cand)
                        break
            # Bug fix #4: populate rejected_candidates_log from candidates scored to zero
            for item in ranked:
                if item["adjusted_score"] == 0.0 and item["failures"]:
                    rejected_candidates_log.append({
                        "label": item["candidate"].get("label"),
                        "adjusted_score": 0.0,
                        "failures": item["failures"],
                        "page": item["candidate"].get("page_number"),
                    })

        # Phase 7: Second Pass Recovery
        if is_priority and (not best_match or best_match["adjusted_score"] < get_setting("matching_threshold", 0.70)):
            recovered_list = priority_field_recovery(field_name, field_type, aliases, candidates, vectorizer, query_text, used_candidate_indices)
            if recovered_list:
                best_match = {
                    "c_idx": recovered_list[0]["c_idx"],
                    "candidate": recovered_list[0]["candidate"],
                    "score": recovered_list[0]["score"],
                    "adjusted_score": recovered_list[0]["adjusted_score"],
                    "sim": recovered_list[0]["sim"],
                    "alias": recovered_list[0]["alias"],
                    "hierarchy": recovered_list[0]["hierarchy"],
                    "statement": recovered_list[0]["statement"],
                    "account_type": recovered_list[0]["account_type"],
                    "evidence": recovered_list[0]["evidence"],
                    "failures": recovered_list[0]["failures"],
                    "source": "recovery"
                }

        # If still no match or below threshold, return not found
        if not best_match or best_match["adjusted_score"] < get_setting("recovery_threshold", 0.20):
            mapped_results[field_name] = {
                "field_name": field_name,
                "matched_label": "",
                "current_year_value": None,
                "previous_year_value": None,
                "confidence": 0.0,
                "page_number": None,
                "note_number": "",
                "account_type": field_type,
                "priority_field": is_priority,
                "current": {"value": None, "confidence": 0.0, "evidence": "not found", "page": None, "note": None},
                "previous": {"value": None, "confidence": 0.0, "evidence": "not found", "page": None, "note": None},
                "audit_trail": {
                    "field_account_type": field_type,
                    "matched_candidate": None,
                    "scores": {},
                    "alternatives": [],
                    "rejected": rejected_candidates_log[:10],
                    "decision": "Not Found",
                    "source": "not_found"
                }
            }
            continue

        best_score = best_match["adjusted_score"]
        best_cand = best_match["candidate"]

        # Confidence bands
        if best_score >= 0.95:
            confidence = 0.98
            decision_reason = "Auto Accept (adjusted score >= 0.95)"
        elif best_score >= 0.70:
            confidence = 0.75
            decision_reason = "Primary search selection (adjusted score >= 0.70)"
        else:
            confidence = 0.50
            decision_reason = f"Recovery search match ({best_match.get('source', 'fallback')})"

        # Phase 8: LLM Verification (Only run when 0.85 <= adjusted_score < 0.95)
        if 0.85 <= best_score < 0.95 and not is_mock:
            candidates_to_verify = [item["candidate"] for item in validated_candidates[:3]]
            verified_cand, verified_conf, verified_reason = llm_verification_call(
                field_name, field_type, candidates_to_verify
            )
            if verified_cand is not None:
                best_cand = verified_cand
                confidence = verified_conf
                decision_reason = f"LLM verified: {verified_reason}"
                # Bug fix #5: update best_match to reflect the LLM-selected candidate
                for item in validated_candidates:
                    if item["candidate"] is verified_cand:
                        best_match = item
                        break
            else:
                confidence = 0.0
                decision_reason = "LLM rejected all candidate matches"
                best_cand = None

        if best_cand is not None:
            try:
                best_c_idx = candidates.index(best_cand)
                # Populate candidate_usage_count
                if best_c_idx not in candidate_usage_count:
                    candidate_usage_count[best_c_idx] = []
                candidate_usage_count[best_c_idx].append(field_name)

                if not is_rollup_or_computed(best_cand):
                    used_candidate_indices.add(best_c_idx)
            except ValueError:
                pass

        if best_cand is None:
            # Collect debug info
            priority_fields_debug[field_name] = {
                "field_name": field_name,
                "field_type": field_type,
                "aliases": aliases,
                "is_priority": is_priority,
                "best_match": None,
                "candidates": [
                    {
                        "label": item["candidate"]["label"],
                        "score": round(item["score"], 3),
                        "adjusted_score": round(item["adjusted_score"], 3),
                        "failures": item["failures"],
                        "page": item["candidate"].get("page_number")
                    }
                    for item in validated_candidates[:5]
                ]
            }

            mapped_results[field_name] = {
                "field_name": field_name,
                "matched_label": "",
                "current_year_value": None,
                "previous_year_value": None,
                "confidence": 0.0,
                "page_number": None,
                "note_number": "",
                "account_type": field_type,
                "priority_field": is_priority,
                "current": {"value": None, "confidence": 0.0, "evidence": "not found", "page": None, "note": None},
                "previous": {"value": None, "confidence": 0.0, "evidence": "not found", "page": None, "note": None},
                "audit_trail": {
                    "field_account_type": field_type,
                    "matched_candidate": None,
                    "scores": {},
                    "alternatives": [],
                    "rejected": rejected_candidates_log[:10],
                    "decision": decision_reason,
                    "source": "no_match"
                }
            }
            continue

        alternatives_trail = []
        for item in validated_candidates[:5]:
            alternatives_trail.append({
                "label": item["candidate"]["label"],
                "score": round(item["score"], 3),
                "adjusted_score": round(item["adjusted_score"], 3),
                "sim": round(item["sim"], 3),
                "alias": round(item["alias"], 3),
                "hierarchy": round(item["hierarchy"], 3),
                "statement": round(item["statement"], 3),
                "account_type": round(item["account_type"], 3),
                "evidence": round(item["evidence"], 3),
                "failures": item["failures"],
                "context_path": item["candidate"].get("context_path", ""),
                "page": item["candidate"].get("page_number")
            })

        # Collect debug info
        priority_fields_debug[field_name] = {
            "field_name": field_name,
            "field_type": field_type,
            "aliases": aliases,
            "is_priority": is_priority,
            "best_match": {
                "label": best_cand.get("label", ""),
                "score": round(best_match["score"], 3) if best_match else 0.0,
                "adjusted_score": round(best_score, 3),
                "failures": best_match["failures"] if best_match else [],
                "source": best_match.get("source", "retrieval") if best_match else "retrieval",
                "page": best_cand.get("page_number")
            },
            "candidates": [
                {
                    "label": item["candidate"]["label"],
                    "score": round(item["score"], 3),
                    "adjusted_score": round(item["adjusted_score"], 3),
                    "failures": item["failures"],
                    "page": item["candidate"].get("page_number")
                }
                for item in validated_candidates[:5]
            ]
        }

        # Phase 9: Output
        mapped_results[field_name] = {
            # Flat priority-specific fields
            "field_name": field_name,
            "matched_label": best_cand.get("label", ""),
            "current_year_value": best_cand.get("current_year_value"),
            "previous_year_value": best_cand.get("previous_year_value"),
            "confidence": confidence,
            "page_number": best_cand.get("page_number"),
            "note_number": best_cand.get("note_number", ""),
            "account_type": best_cand.get("account_type", ""),
            "priority_field": is_priority,
            # Standard structures for backward compatibility
            "current": {
                "value": best_cand.get("current_year_value"),
                "confidence": confidence,
                "evidence": f"Mapped from: {best_cand.get('label')} on Page {best_cand.get('page_number')}. Reason: {decision_reason}",
                "page": best_cand.get("page_number"),
                "note": best_cand.get("note_number")
            },
            "previous": {
                "value": best_cand.get("previous_year_value"),
                "confidence": confidence,
                "evidence": f"Mapped from: {best_cand.get('label')} on Page {best_cand.get('page_number')}. Reason: {decision_reason}",
                "page": best_cand.get("page_number"),
                "note": best_cand.get("note_number")
            },
            "audit_trail": {
                "field_account_type": field_type,
                "matched_candidate": {
                    "label": best_cand.get("label"),
                    "candidate_type": best_cand.get("candidate_type", ""),
                    "account_type": best_cand.get("account_type"),
                    "context_path": best_cand.get("context_path"),
                    "note_number": best_cand.get("note_number"),
                    "page": best_cand.get("page_number")
                },
                "scores": {
                    "final_score": round(best_match["score"], 3),
                    "adjusted_score": round(best_score, 3),
                    "similarity": round(best_match["sim"], 3),
                    "alias_score": round(best_match["alias"], 3),
                    "hierarchy_score": round(best_match["hierarchy"], 3),
                    "account_type_score": round(best_match["account_type"], 3),
                    "note_match_score": round(best_match["evidence"], 3)
                },
                "alternatives": alternatives_trail,
                "rejected": rejected_candidates_log[:10],
                "decision": decision_reason,
                "source": best_match.get("source", "retrieval")
            }
        }

    # Debug assertion: check for double-mapped candidates
    for idx, fields_using_it in candidate_usage_count.items():
        if len(fields_using_it) > 1:
            non_rollup = [f for f in fields_using_it
                          if not is_rollup_or_computed(candidates[idx])]
            if len(non_rollup) > 1:
                logger.warning(
                    f"Candidate {idx} ('{candidates[idx]['label']}') "
                    f"double-mapped to non-rollup fields: {non_rollup}"
                )

    # Write priority fields debug log (Phase 8)
    try:
        from pathlib import Path
        debug_dir = Path(__file__).parent.parent / "outputs"
        debug_dir.mkdir(parents=True, exist_ok=True)
        with open(debug_dir / "priority_fields_debug.json", "w", encoding="utf-8") as f:
            json.dump(priority_fields_debug, f, indent=2)
    except Exception as e:
        logger.warning(f"Failed to write priority_fields_debug.json: {e}")

    # Write mapping trace audit for validation framework
    try:
        mapping_trace = {}
        for field_name, res in mapped_results.items():
            audit = res.get("audit_trail", {})
            matched_cand = audit.get("matched_candidate")
            scores = audit.get("scores", {})

            c_class = matched_cand.get("candidate_type") if matched_cand else None
            note_num = matched_cand.get("note_number") if matched_cand else None

            # Hierarchy was applied if hierarchy_score > 0 or note_match_score > 0
            hier_score = scores.get("hierarchy_score", 0.0)
            note_score = scores.get("note_match_score", 0.0)
            has_hierarchy = (hier_score > 0.0) or (note_score > 0.0)

            # Total resolution: matched candidate is a TOTAL_ROW
            total_res = (c_class == "TOTAL_ROW") if c_class else False

            # Anti-contamination: any candidates were rejected
            rejected = audit.get("rejected", [])
            anti_contamination = len(rejected) > 0

            # Specialized parser was used
            parser_used = field_name in parser_used_fields

            # Source identifies the retrieval pathway
            source = audit.get("source", "retrieval")

            mapping_trace[field_name] = {
                "candidate_classification": c_class,
                "note_selected": note_num,
                "hierarchy_scoring_applied": has_hierarchy,
                "total_resolution_applied": total_res,
                "anti_contamination_applied": anti_contamination,
                "specialized_parser_used": parser_used,
                "source": source
            }

        with open(debug_dir / "mapping_trace.json", "w", encoding="utf-8") as f:
            json.dump(mapping_trace, f, indent=2)
    except Exception as e:
        logger.warning(f"Failed to save mapping_trace.json: {e}")

    return mapped_results
