import logging
import os
import json
import re
from pathlib import Path

logger = logging.getLogger(__name__)

PRIORITY_FIELD_STRATEGY = {
    "Domestic Sale": "operating_statement",
    "Freight & Handling Expenses": "operating_statement",
    "Vehicle Running Expenses": "operating_statement",
    "Insurance": "operating_statement",
    "Selling Expenses": "operating_statement",
    "Administrative Expenses": "operating_statement",
    "Other interests": "operating_statement",
    "Interest/Dividend/Royalties": "operating_statement",
    "Other Income": "operating_statement",
    "Short Term loans from Applicant Bank": "borrowing",
    "Short Term loans From Other banks": "borrowing",
    "Other Statutory Liabilities": "borrowing",
    "Other term Liabilities": "borrowing",
    "Unsecured Loans from Directors": "borrowing",
    "Term Loan from Bank": "borrowing",
    "Capital": "equity",
    "Share Premium": "equity",
    "Net Worth": "equity",
    "Cash & Bank Balances": "current_asset",
    "Fixed Deposits with Banks": "current_asset",
    "Deferred receivables": "current_asset",
    "Advances to Suppliers": "current_asset",
    "Gross Block": "fixed_asset",
    "Capital expenditure in work-in-process": "fixed_asset",
    "Investment in Others": "non_current_asset",
    "Security Deposits": "non_current_asset",
    "Deferred Tax Asset": "non_current_asset",
    "Advance Tax/TDS": "non_current_asset",
}

PRIORITY_FIELDS = set(PRIORITY_FIELD_STRATEGY.keys())

HARD_REJECT_TYPES = {
    "YEAR_HEADER", "NOTE_HEADER", "DOCUMENT_HEADER",
    "PAGE_ARTIFACT", "NARRATIVE_DISCLOSURE",
}

FINANCIAL_COMMON_WORDS = {
    "and", "the", "of", "in", "to", "for", "a", "an", "on", "at", "by",
    "with", "from", "as", "is", "be", "are", "was", "were", "been",
    "total", "net", "gross", "other", "others",
    "expense", "expenses", "income", "revenue", "charges", "cost",
}

def clean_text(text: str) -> str:
    if not text:
        return ""
    t = text.lower()
    t = t.replace("-", " ")           # Bug fix #11: normalise hyphens so token overlap works
    t = re.sub(r"[^\w\s]", " ", t)
    t = re.sub(r"\s+", " ", t)
    return t.strip()

def token_overlap(label_tokens: set, name_tokens: set) -> float:
    if not label_tokens or not name_tokens:
        return 0.0
    intersect = label_tokens & name_tokens
    meaningful = intersect - FINANCIAL_COMMON_WORDS
    if not meaningful and not intersect:
        return 0.0
    denom = max(len(name_tokens), len(label_tokens))
    score = len(meaningful) / denom if denom else 0.0
    if score > 0:
        score = min(1.0, score * 1.5)
    return score

def is_total_row(candidate: dict) -> bool:
    lbl = (candidate.get("label") or "").lower().strip()
    ct = (candidate.get("candidate_type") or "").upper()
    if ct == "TOTAL_ROW":
        return True
    if lbl.startswith("total ") or lbl == "total":
        return True
    return False

def is_section_header(candidate: dict) -> bool:
    ct = (candidate.get("candidate_type") or "").upper()
    return ct in ("SECTION_HEADER", "NOTE_HEADER", "DOCUMENT_HEADER", "PAGE_ARTIFACT")

# priority_mapper.py, replace reject_candidate() entirely:

TOTAL_LABEL_PREFIXES = {
    "total interest", "total finance", "total borrowings",
    "total current liabilities", "total term liabilities",
    "total non-current liabilities", "total expenses",
    "total revenue", "total income", "total assets",
    "total current assets", "total equity",
}

def reject_candidate(candidate: dict) -> tuple[bool, str]:
    ct = (candidate.get("candidate_type") or "").upper()
    if ct in HARD_REJECT_TYPES:
        return True, f"candidate_type is {ct}"
    if is_total_row(candidate):
        return True, "TOTAL row (rejected for component fields)"
    if is_section_header(candidate):
        return True, "Section header"
    # Label-pattern guard: reject rows whose cleaned label starts with a known total prefix
    lbl = clean_text(candidate.get("label") or "")
    for prefix in TOTAL_LABEL_PREFIXES:
        if lbl == prefix or lbl.startswith(prefix + " "):
            return True, f"Label matches known total prefix: '{prefix}'"
    return False, ""

def match_label(lbl_clean: str, field_name: str, aliases: list[str]) -> tuple[float, str]:
    # Bug fix #9: empty label must never match (avoids phantom 0.90 alias_substring)
    if not lbl_clean:
        return 0.0, "no_match"
    if lbl_clean == clean_text(field_name):
        return 1.0, "exact"
    for alias in aliases:
        if lbl_clean == clean_text(alias):
            return 0.99, "alias_exact"
    for alias in aliases:
        a_clean = clean_text(alias)
        if len(a_clean) > 3 and (a_clean in lbl_clean or lbl_clean in a_clean):
            return 0.90, "alias_substring"
    lbl_tokens = set(lbl_clean.split())
    name_tokens = set(clean_text(field_name).split())
    ov = token_overlap(lbl_tokens, name_tokens)
    if ov >= 0.7:
        return ov, "token_overlap"
    best_alias_ov = 0.0
    for alias in aliases:
        alias_tokens = set(clean_text(alias).split())
        ov2 = token_overlap(lbl_tokens, alias_tokens)
        if ov2 > best_alias_ov:
            best_alias_ov = ov2
    if best_alias_ov >= 0.7:
        return best_alias_ov, "alias_token_overlap"
    return 0.0, "no_match"

def gather_aliases(field_name: str) -> list[str]:
    return [field_name]

def filter_candidates_by_section(candidates: list[dict], keywords: list[str]) -> list[dict]:
    """Filter candidates whose context_path or source_statement contains any keyword."""
    filtered = []
    for c in candidates:
        ctx = (c.get("context_path") or "").lower()
        stmt = (c.get("source_statement") or "").lower()
        if any(k in ctx or k in stmt for k in keywords):
            filtered.append(c)
    return filtered

def build_result(field_name: str, candidate: dict, confidence: float, match_type: str, field_type: str, alternatives: list[dict]) -> dict:
    from app.cma_mapper import CMA_FIELD_ACCOUNT_TYPES
    ftype = CMA_FIELD_ACCOUNT_TYPES.get(field_name, field_type or "UNKNOWN")
    return {
        "field_name": field_name,
        "candidate": candidate,
        "matched_label": candidate.get("label", ""),
        "current_year_value": candidate.get("current_year_value"),
        "previous_year_value": candidate.get("previous_year_value"),
        "confidence": confidence,
        "page_number": candidate.get("page_number"),
        "note_number": candidate.get("note_number", ""),
        "account_type": candidate.get("account_type") or ftype,
        "priority_field": True,
        "current": {
            "value": candidate.get("current_year_value"),
            "confidence": confidence,
            "evidence": f"Priority mapper ({match_type})",
            "page": candidate.get("page_number"),
            "note": candidate.get("note_number"),
        },
        "previous": {
            "value": candidate.get("previous_year_value"),
            "confidence": confidence,
            "evidence": f"Priority mapper ({match_type})",
            "page": candidate.get("page_number"),
            "note": candidate.get("note_number"),
        },
        "audit_trail": {
            "field_account_type": ftype,
            "matched_candidate": {
                "label": candidate.get("label"),
                "candidate_type": candidate.get("candidate_type", ""),
                "account_type": candidate.get("account_type"),
                "context_path": candidate.get("context_path"),
                "note_number": candidate.get("note_number"),
                "page": candidate.get("page_number"),
            },
            "scores": {"match_score": confidence, "match_type": match_type},
            "alternatives": alternatives[:5],
            "rejected": [],
            "decision": f"Priority mapper: {match_type} (score={confidence:.2f})",
            "source": "priority_mapper",
        },
    }

def build_not_found(field_name: str, field_type: str = "UNKNOWN") -> dict:
    return {
        "field_name": field_name,
        "matched_label": "",
        "current_year_value": None,
        "previous_year_value": None,
        "confidence": 0.0,
        "page_number": None,
        "note_number": "",
        "account_type": field_type,
        "priority_field": True,
        "current": {"value": None, "confidence": 0.0, "evidence": "not found", "page": None, "note": None},
        "previous": {"value": None, "confidence": 0.0, "evidence": "not found", "page": None, "note": None},
        "audit_trail": {
            "field_account_type": field_type,
            "matched_candidate": None,
            "scores": {},
            "alternatives": [],
            "rejected": [],
            "decision": "Not Found",
            "source": "priority_mapper_not_found",
        },
    }

class OperatingStatementParser:
    SECTION_KEYWORDS = [
        "profit", "loss", "revenue", "operating", "income", "expense",
        "p&l", "statement of profit", "statement of loss",
        "other income", "other expense", "cost of sales",
        "domestic sale", "gross sale", "net sale",
    ]

    FIELD_MAP = {
        "Domestic Sale": {
            "aliases": ["domestic sales", "sale of goods", "sales domestic", "turnover", "sale of products", "revenue from operations (domestic)"],
            "anti_aliases": ["export", "trade discount", "net sales", "other income", "revenue from operations", "total revenue", "scrap sale", "interest"],
        },
        "Freight & Handling Expenses": {
            "aliases": ["freight", "handling", "freight outward", "carriage", "transportation", "packing and forwarding", "loading & unloading charges"],
            "anti_aliases": ["vehicle running", "vehicle expense", "motor", "repair", "maintenance"],
        },
        "Vehicle Running Expenses": {
            "aliases": ["vehicle running", "motor vehicle", "running and maintenance", "car expenses", "vehicle fuel", "motor vehicle running"],
            "anti_aliases": ["freight", "transport", "handling", "carriage"],
        },
        "Insurance": {
            "aliases": ["insurance", "insurance charges", "premium paid", "general insurance", "keyman insurance"],
            "anti_aliases": ["premium on redemption", "securities premium"],
        },
        "Selling Expenses": {
            "aliases": ["selling", "selling and distribution", "sales promotion", "distribution", "advertisement", "marketing expenses"],
            "anti_aliases": ["administrative", "admin", "general administration", "director sitting fees"],
        },
        "Administrative Expenses": {
            "aliases": ["administrative", "administration", "general and administrative", "admin", "office and administrative"],
            "anti_aliases": ["selling", "distribution", "factory", "manufacturing", "bank charges", "audit fees", "legal fees","professional fees", "printing", "postage",],
        },
        # priority_mapper.py → OperatingStatementParser.FIELD_MAP["Other interests"]
        "Other interests": {
            "aliases": ["other interest", "other finance charges", "other borrowing cost", "other interest expense"],
            "anti_aliases": ["income", "received", "earned", "refund", "dividend", "total interest", "total finance cost", "finance costs",],
        },
        "Interest/Dividend/Royalties": {
            "aliases": ["interest income", "interest earned", "interest received", "dividend income",
                       "royalty income", "interest on deposits", "interest on bank deposit", "interest from"],
            "anti_aliases": ["paid", "expense", "finance cost", "borrowing cost", "cc", "term loan", "processing fees"],
        },
        "Other Income": {
            "aliases": ["other income", "miscellaneous income", "non-operating income", "other non-operating income",
                       "sundry income", "miscellaneous receipts", "creditors written back", "other operating income"],
            "anti_aliases": ["interest", "dividend", "royalty", "sales", "domestic sale", "export sale"],
        },
    }

    @staticmethod
    def parse(candidates: list[dict]) -> dict:
        results = {}
        trace = {}
        section_cands = filter_candidates_by_section(candidates, OperatingStatementParser.SECTION_KEYWORDS)
        if not section_cands:
            section_cands = candidates

        valid = []
        for c in section_cands:
            rej, reason = reject_candidate(c)
            if not rej:
                ct = (c.get("candidate_type") or "").upper()
                if ct == "FINANCIAL_LINE_ITEM" or not ct or ct == "TOTAL_ROW":
                    valid.append(c)

        for field_name, config in OperatingStatementParser.FIELD_MAP.items():
            best = None
            best_score = 0.0
            best_match_type = "no_match"
            best_alternatives = []
            all_aliases = [field_name] + config["aliases"]
            anti_set = set(a.lower() for a in config.get("anti_aliases", []))

            # ── NEW: prefer P&L candidates over note candidates for expense fields ──
            # Expense summary rows live on the P&L page; notes have sub-item detail rows.
            # Rank P&L-statement candidates ahead of Note candidates.
            expense_fields = {"Selling Expenses", "Administrative Expenses",
                              "Freight & Handling Expenses", "Vehicle Running Expenses",
                              "Insurance", "Other interests"}
            if field_name in expense_fields:
                pnl_cands = [c for c in valid if
                             any(k in (c.get("source_statement") or "").lower()
                                 for k in ["profit", "loss", "p&l", "revenue", "operating"])]
                note_cands = [c for c in valid if c not in pnl_cands]
                ordered_valid = pnl_cands + note_cands   # P&L rows scored first
            else:
                ordered_valid = valid
            # ── END NEW ──

            for c in ordered_valid:
                lbl_clean = clean_text(c.get("label", ""))
                lbl_lower = c.get("label", "").lower()
                if anti_set:
                    has_anti = any(ak in lbl_lower for ak in anti_set)
                    if has_anti:
                        continue
                score, match_type = match_label(lbl_clean, field_name, all_aliases)
                if match_type == "exact" and score == 1.0:
                    best = c
                    best_score = 1.0
                    best_match_type = "exact"
                    break
                if score > best_score:
                    best_score = score
                    best = c
                    best_match_type = match_type

                if score > 0:
                    best_alternatives.append({
                        "label": c.get("label"),
                        "score": round(score, 3),
                        "match_type": match_type,
                        "page": c.get("page_number"),
                    })

            best_alternatives.sort(key=lambda x: -x["score"])
            confidence = best_score if best_score >= 0.7 else 0.0
            if best and confidence > 0:
                results[field_name] = build_result(field_name, best, confidence, best_match_type, "OPERATING_EXPENSE", best_alternatives)
                # Bug fix #12: store score inside 'scores' dict, not as a separate top-level key
                results[field_name]["audit_trail"]["scores"]["match_score"] = round(best_score, 3)
            else:
                results[field_name] = build_not_found(field_name, "OPERATING_EXPENSE")

            trace[field_name] = {
                "field": field_name,
                "parser_used": "operating_statement_parser",
                "candidate_selected": best.get("label") if best else None,
                "page": best.get("page_number") if best else None,
                "note": best.get("note_number") if best else None,
                "score": round(best_score, 3),
                "alternatives": best_alternatives[:5],
            }

        return results, trace


class BorrowingParser:
    SECTION_KEYWORDS = [
        "borrowing", "loan", "liability", "liabilities", "term loan",
        "cash credit", "working capital", "current liability",
        "non-current liability", "lenders", "credit facility",
    ]

    @staticmethod
    def parse(candidates: list[dict]) -> dict:
        results = {}
        trace = {}
        section_cands = filter_candidates_by_section(candidates, BorrowingParser.SECTION_KEYWORDS)
        if not section_cands:
            section_cands = candidates

        valid = []
        for c in section_cands:
            rej, reason = reject_candidate(c)
            if not rej and (c.get("candidate_type") or "").upper() in ("FINANCIAL_LINE_ITEM", "", "TOTAL_ROW"):
                valid.append(c)

        field_configs = {
            "Short Term loans from Applicant Bank": {
                "aliases": [
                    "short term borrowings from bank", "cash credit from bank",
                    "working capital loan from bank", "cc from applicant bank",
                    "working capital demand loan", "cash credit limit",
                    "cc limit", "applicant bank", "short term loan from applicant",
                    "working capital loan from sbi", "sbi cc", "sbi cash credit",
                ],
                "type": "short_term_bank",
                "anti_aliases": ["director", "unsecured", "other bank", "other banks", "promoters"],
            },
            "Short Term loans From Other banks": {
                "aliases": [
                    "short term borrowings from other banks", "cc from other bank",
                    "other bank loan", "other bank cc", "other bank borrowings",
                    "borrowings from other banks", "cash credit from other bank",
                    "working capital loan from other banks", "cc from other banks",
                ],
                "type": "short_term_bank",
                "anti_aliases": ["applicant", "sbi", "director", "unsecured", "promoters"],
            },
            "Other Statutory Liabilities": {
                "aliases": [
                    "statutory liabilities", "statutory dues", "statutory payments",
                    "statutory liability", "other statutory", "statutory remittance",
                    "taxes payable", "gst payable", "tds payable", "pf payable",
                    "esi payable", "provident fund", "employee state insurance",
                ],
                "type": "liability",
                "anti_aliases": [
                    "total statutory",
                    "grand total",
                ],
                "prefer_balance_sheet": True,
            },
            "Other term Liabilities": {
                "aliases": [
                    "other term liabilities", "other long term liabilities",
                    "other non-current liabilities", "other long term borrowings",
                    "other term borrowings", "other non current liabilities",
                ],
                "type": "long_term",
                "anti_aliases": [
                    "short term borrowings", "short-term borrowings",
                    "director", "unsecured", "security deposit",
                ],
                "allow_total_row": True,
            },
            "Unsecured Loans from Directors": {
                "aliases": [
                    "director loan", "loan from director", "unsecured loan from director",
                    "director unsecured loan", "directors loan", "loans from directors",
                    "unsecured loans from director", "quasi capital", "unsecured loan from promoters",
                ],
                "type": "long_term",
                "anti_aliases": ["bank", "applicant", "other bank", "secured"],
            },
            "Term Loan from Bank": {
                "aliases": [
                    "term loan from bank", "long term loan from bank", "term loan",
                    "bank term loan", "secured term loan", "tl from bank",
                    "long term borrowing from bank", "term loan from hdfc", "term loan from icici",
                ],
                "type": "long_term",
                "anti_aliases": ["short term borrowings", "short-term borrowings", "working capital", "cash credit", "director", "unsecured"],
            },
        }

        for field_name, config in field_configs.items():
            best = None
            best_score = 0.0
            best_match_type = "no_match"
            best_alternatives = []
            all_aliases = [field_name] + config["aliases"]
            anti_set = set(a.lower() for a in config.get("anti_aliases", []))
            prefer_bs = config.get("prefer_balance_sheet", False)
            allow_total = config.get("allow_total_row", False)

            # Build field-specific valid list respecting allow_total_row
            if allow_total:
                valid_for_field = []
                for c in section_cands:
                    rej, reason = reject_candidate(c)
                    if rej:
                        if allow_total and "TOTAL row" in reason:
                            valid_for_field.append(c)
                        continue
                    ct = (c.get("candidate_type") or "").upper()
                    if ct in ("FINANCIAL_LINE_ITEM", "", "TOTAL_ROW"):
                        valid_for_field.append(c)
            else:
                valid_for_field = valid

            # When prefer_balance_sheet is set, sort Balance Sheet candidates first
            if prefer_bs:
                bs_cands = [c for c in valid_for_field if
                            "balance sheet" in (c.get("source_statement") or "").lower()]
                note_cands = [c for c in valid_for_field if c not in bs_cands]
                ordered = bs_cands + note_cands
            else:
                ordered = valid_for_field

            for c in ordered:
                lbl_clean = clean_text(c.get("label", ""))
                lbl_lower = c.get("label", "").lower()
                ctx = (c.get("context_path") or "").lower()
                combined = lbl_lower + " " + ctx

                if anti_set:
                    has_anti = any(ak in combined for ak in anti_set)
                    if has_anti:
                        continue

                score, match_type = match_label(lbl_clean, field_name, all_aliases)

                # Penalise note-page candidates when balance sheet is preferred
                if prefer_bs and "balance sheet" not in (c.get("source_statement") or "").lower():
                    score *= 0.5

                if match_type == "exact" and score == 1.0:
                    best = c
                    best_score = 1.0
                    best_match_type = "exact"
                    break
                if score > best_score:
                    best_score = score
                    best = c
                    best_match_type = match_type
                if score > 0:
                    best_alternatives.append({
                        "label": c.get("label"),
                        "score": round(score, 3),
                        "match_type": match_type,
                        "page": c.get("page_number"),
                    })

            best_alternatives.sort(key=lambda x: -x["score"])
            confidence = best_score if best_score >= 0.7 else 0.0
            ftype = "CURRENT_LIABILITY"
            if field_name == "Term Loan from Bank":
                ftype = "NON_CURRENT_LIABILITY"
            elif field_name == "Other term Liabilities":
                ftype = "NON_CURRENT_LIABILITY"
            elif field_name == "Unsecured Loans from Directors":
                ftype = "NON_CURRENT_LIABILITY"
            if best and confidence > 0:
                results[field_name] = build_result(field_name, best, confidence, best_match_type, ftype, best_alternatives)
            else:
                results[field_name] = build_not_found(field_name, ftype)

            trace[field_name] = {
                "field": field_name,
                "parser_used": "borrowing_parser",
                "candidate_selected": best.get("label") if best else None,
                "page": best.get("page_number") if best else None,
                "note": best.get("note_number") if best else None,
                "score": round(best_score, 3),
                "alternatives": best_alternatives[:5],
            }

        return results, trace


class EquityParser:
    SECTION_KEYWORDS = [
        "equity", "net worth", "share capital", "reserve", "surplus",
        "shareholder", "shareholders", "capital", "networth",
        "share premium", "securities premium",
    ]

    @staticmethod
    def parse(candidates: list[dict]) -> dict:
        results = {}
        trace = {}

        section_cands = filter_candidates_by_section(candidates, EquityParser.SECTION_KEYWORDS)
        if not section_cands:
            section_cands = candidates

        valid = []
        for c in section_cands:
            rej, reason = reject_candidate(c)
            if not rej and (c.get("candidate_type") or "").upper() in ("FINANCIAL_LINE_ITEM", "", "TOTAL_ROW"):
                valid.append(c)

        field_configs = {
            "Capital": {
                "aliases": [
                    "share capital", "equity share capital", "equity capital",
                    "issued capital", "subscribed capital", "paid-up capital",
                    "paid up capital",
                ],
                "anti_aliases": [
                    "reserve", "surplus", "premium", "net worth",
                    "shares of rs",
                    "shares of inr",
                    "number of shares",
                    "nos.",
                    "authorised",
                    "calls in arrears",
                    "forfeited",
                ],
                "prefer_balance_sheet": True,
            },
            "Share Premium": {
                "aliases": ["securities premium", "share premium account", "securities premium account",
                           "share premium reserve", "securities premium reserve"],
                "anti_aliases": ["general reserve", "revaluation", "retained earnings"],
            },
            "Net Worth": {
                "aliases": ["net worth", "networth", "total equity", "shareholders fund",
                           "shareholders funds", "shareholders equity", "total shareholders equity"],
                "anti_aliases": ["current liabilities", "non-current liabilities"],
            },
        }

        for field_name, config in field_configs.items():
            best = None
            best_score = 0.0
            best_match_type = "no_match"
            best_alternatives = []
            all_aliases = [field_name] + config["aliases"]
            anti_set = set(a.lower() for a in config.get("anti_aliases", []))
            prefer_bs = config.get("prefer_balance_sheet", False)

            # When prefer_balance_sheet is set, sort Balance Sheet candidates first
            if prefer_bs:
                bs_cands = [c for c in valid if
                            "balance sheet" in (c.get("source_statement") or "").lower()]
                note_cands = [c for c in valid if c not in bs_cands]
                ordered = bs_cands + note_cands
            else:
                ordered = valid

            for c in ordered:
                lbl_clean = clean_text(c.get("label", ""))
                lbl_lower = c.get("label", "").lower()

                # Hard-reject non-equity account types for all equity fields
                c_account_type = (c.get("account_type") or "").upper()
                if c_account_type and c_account_type not in ("EQUITY", "UNKNOWN", "COMPUTED", ""):
                    continue

                if anti_set:
                    has_anti = any(ak in lbl_lower for ak in anti_set)
                    if has_anti:
                        continue
                score, match_type = match_label(lbl_clean, field_name, all_aliases)

                # Penalise note-page candidates when balance sheet is preferred
                if prefer_bs and "balance sheet" not in (c.get("source_statement") or "").lower():
                    score *= 0.5

                if match_type == "exact" and score == 1.0:
                    best = c
                    best_score = 1.0
                    best_match_type = "exact"
                    break
                if score > best_score:
                    best_score = score
                    best = c
                    best_match_type = match_type
                if score > 0:
                    best_alternatives.append({
                        "label": c.get("label"),
                        "score": round(score, 3),
                        "match_type": match_type,
                        "page": c.get("page_number"),
                    })

            best_alternatives.sort(key=lambda x: -x["score"])
            confidence = best_score if best_score >= 0.7 else 0.0
            ftype = "EQUITY"
            if best and confidence > 0:
                results[field_name] = build_result(field_name, best, confidence, best_match_type, ftype, best_alternatives)
            else:
                results[field_name] = build_not_found(field_name, ftype)

            trace[field_name] = {
                "field": field_name,
                "parser_used": "equity_parser",
                "candidate_selected": best.get("label") if best else None,
                "page": best.get("page_number") if best else None,
                "note": best.get("note_number") if best else None,
                "score": round(best_score, 3),
                "alternatives": best_alternatives[:5],
            }

        return results, trace


class CurrentAssetParser:
    SECTION_KEYWORDS = [
        "current asset", "current assets",
        "cash and bank", "cash & bank",
        "cash and cash equivalents",
        "bank balances",
        "fixed deposit", "term deposit",
        "trade receivables", "sundry debtors",
        "loans and advances", "advance to",
        "inventories", "stock in trade",
        "other current assets",
    ]

    @staticmethod
    def parse(candidates: list[dict]) -> dict:
        results = {}
        trace = {}

        section_cands = filter_candidates_by_section(candidates, CurrentAssetParser.SECTION_KEYWORDS)
        if not section_cands:
            section_cands = candidates

        valid = []
        for c in section_cands:
            rej, reason = reject_candidate(c)
            if not rej and (c.get("candidate_type") or "").upper() in ("FINANCIAL_LINE_ITEM", "", "TOTAL_ROW"):
                valid.append(c)

        field_configs = {
            "Cash & Bank Balances": {
                "aliases": [
                    "cash and bank balances", "cash and cash equivalents",
                    "cash & bank", "cash in hand", "cash at bank",
                    "cash and bank", "bank balances", "cash balances",
                    "cash and bank balance", "balances with bank",
                ],
                "anti_aliases": ["fixed deposit", "fd", "deposit with bank", "term deposit", "deposit maturity more than"],
            },
            "Fixed Deposits with Banks": {
                "aliases": [
                    "fixed deposits with banks", "fixed deposit with bank",
                    "fd with bank", "fixed deposit", "bank fixed deposit",
                    "term deposit with bank", "deposits with banks",
                    "deposits with bank", "margin money",
                ],
                "anti_aliases": ["cash in hand", "current account", "saving account"],
            },
            "Deferred receivables": {
                "aliases": [
                    "deferred receivables", "deferred revenue", "deferred receivable",
                    "unbilled revenue", "unbilled receivables", "unbilled receivable",
                    "deferred trade receivables", "deferred debtors",
                    "deferred receivables (due within one year)",
                    "deferred receivables(due within one year)",
                ],
                "anti_aliases": ["advance to supplier", "advance to", "cash", "fixed deposit", "trade receivable", "trade receivables", "debtor", "debtors", "sundry debtor", "sundry debtors"],
            },
            "Advances to Suppliers": {
                "aliases": [
                    "advances to suppliers", "advance to suppliers",
                    "advance to supplier", "advances to vendors",
                    "advance to vendors", "supplier advances",
                    "advance to creditors",
                    "advances to suppliers/transport",
                ],
                "anti_aliases": ["receivable", "debtor", "unbilled", "deferred", "security deposit"],
            },
        }

        for field_name, config in field_configs.items():
            best = None
            best_score = 0.0
            best_match_type = "no_match"
            best_alternatives = []
            all_aliases = [field_name] + config["aliases"]
            anti_set = set(a.lower() for a in config.get("anti_aliases", []))

            for c in valid:
                lbl_clean = clean_text(c.get("label", ""))
                lbl_lower = c.get("label", "").lower()
                if anti_set:
                    has_anti = any(ak in lbl_lower for ak in anti_set)
                    if has_anti:
                        continue
                score, match_type = match_label(lbl_clean, field_name, all_aliases)
                
                # Apply current asset preference / Note 15/16 preference for Fixed Deposits
                if field_name == "Fixed Deposits with Banks" and score > 0:
                    ctx_lower = c.get("context_path", "").lower()
                    note = str(c.get("note_number") or "")
                    if any(w in ctx_lower for w in ["current asset", "cash", "bank balance", "note 15", "note 16"]) or note in ["15", "16"]:
                        score += 0.05

                # Apply short term / current preference for Advances to Suppliers
                if field_name == "Advances to Suppliers" and score > 0:
                    ctx_lower = c.get("context_path", "").lower()
                    if any(w in ctx_lower for w in ["current asset", "loans and advances", "short term"]):
                        score += 0.05

                if match_type == "exact" and score >= 1.0:
                    best = c
                    best_score = score
                    best_match_type = "exact"
                    break
                if score > best_score:
                    best_score = score
                    best = c
                    best_match_type = match_type
                if score > 0:
                    best_alternatives.append({
                        "label": c.get("label"),
                        "score": round(score, 3),
                        "match_type": match_type,
                        "page": c.get("page_number"),
                    })

            best_alternatives.sort(key=lambda x: -x["score"])
            confidence = best_score if best_score >= 0.7 else 0.0
            ftype = "CURRENT_ASSET"
            if best and confidence > 0:
                results[field_name] = build_result(field_name, best, confidence, best_match_type, ftype, best_alternatives)
            else:
                results[field_name] = build_not_found(field_name, ftype)

            trace[field_name] = {
                "field": field_name,
                "parser_used": "current_asset_parser",
                "candidate_selected": best.get("label") if best else None,
                "page": best.get("page_number") if best else None,
                "note": best.get("note_number") if best else None,
                "score": round(best_score, 3),
                "alternatives": best_alternatives[:5],
            }

        return results, trace


class FixedAssetParser:
    SECTION_KEYWORDS = [
        "fixed asset", "fixed assets", "property plant", "gross block",
        "net block", "cwip", "capital work", "depreciation",
        "tangible asset", "non-current asset", "non current asset",
        "capital expenditure",
    ]

    @staticmethod
    def parse(candidates: list[dict]) -> dict:
        results = {}
        trace = {}

        section_cands = filter_candidates_by_section(candidates, FixedAssetParser.SECTION_KEYWORDS)
        if not section_cands:
            section_cands = candidates

        valid = []
        for c in section_cands:
            rej, reason = reject_candidate(c)
            if not rej and (c.get("candidate_type") or "").upper() in ("FINANCIAL_LINE_ITEM", "", "TOTAL_ROW"):
                valid.append(c)

        field_configs = {
            "Gross Block": {
                "aliases": [
                    "gross block", "gross carrying amount", "gross carrying value",
                    "gross block of fixed assets", "gross fixed assets",
                    "cost of fixed assets",
                    "total gross block",
                    "property plant and equipment",
                    "total tangible assets",
                ],
                "anti_aliases": [
                    "net block", "depreciation", "accumulated",
                    "cwip", "capital work", "work in progress",
                ],
                "allow_total_row": True,
            },
            "Capital expenditure in work-in-process": {
                "aliases": [
                    "capital work-in-progress", "capital work in progress",
                    "capital wip", "cwip", "work in progress",
                    "capital expenditure in progress", "capital expenditure in work-in-process",
                    "capital expenditure in work in process",
                    "work-in-progress", "work in process",
                ],
                "anti_aliases": ["tangible", "intangible"],
            },
        }

        for field_name, config in field_configs.items():
            best = None
            best_score = 0.0
            best_match_type = "no_match"
            best_alternatives = []
            all_aliases = [field_name] + config["aliases"]
            anti_set = set(a.lower() for a in config.get("anti_aliases", []))
            allow_total = config.get("allow_total_row", False)

            # Build field-specific valid list respecting allow_total_row
            if allow_total:
                valid_for_field = []
                for c in section_cands:
                    rej, reason = reject_candidate(c)
                    if rej:
                        if allow_total and "TOTAL row" in reason:
                            valid_for_field.append(c)
                        continue
                    ct = (c.get("candidate_type") or "").upper()
                    if ct in ("FINANCIAL_LINE_ITEM", "", "TOTAL_ROW"):
                        valid_for_field.append(c)
            else:
                valid_for_field = valid

            for c in valid_for_field:
                lbl_clean = clean_text(c.get("label", ""))
                lbl_lower = c.get("label", "").lower()
                if anti_set:
                    has_anti = any(ak in lbl_lower for ak in anti_set)
                    if has_anti:
                        continue
                score, match_type = match_label(lbl_clean, field_name, all_aliases)

                # Apply closing cost / total row preference for Gross Block
                if field_name == "Gross Block" and score > 0:
                    if any(w in lbl_lower for w in ["total", "grand total", "closing"]):
                        score += 0.05

                if match_type == "exact" and score >= 1.0:
                    best = c
                    best_score = score
                    best_match_type = "exact"
                    break
                if score > best_score:
                    best_score = score
                    best = c
                    best_match_type = match_type
                if score > 0:
                    best_alternatives.append({
                        "label": c.get("label"),
                        "score": round(score, 3),
                        "match_type": match_type,
                        "page": c.get("page_number"),
                    })

            best_alternatives.sort(key=lambda x: -x["score"])
            confidence = best_score if best_score >= 0.7 else 0.0
            ftype = "FIXED_ASSET"
            if best and confidence > 0:
                results[field_name] = build_result(field_name, best, confidence, best_match_type, ftype, best_alternatives)
            else:
                results[field_name] = build_not_found(field_name, ftype)

            trace[field_name] = {
                "field": field_name,
                "parser_used": "fixed_asset_parser",
                "candidate_selected": best.get("label") if best else None,
                "page": best.get("page_number") if best else None,
                "note": best.get("note_number") if best else None,
                "score": round(best_score, 3),
                "alternatives": best_alternatives[:5],
            }

        return results, trace


class NonCurrentAssetParser:
    SECTION_KEYWORDS = [
        "non-current asset", "non current asset", "non-current assets",
        "non current assets", "other non current", "other non-current",
        "investment", "security deposit", "deferred tax",
        "advance tax", "tds",
        # NOTE: "current asset" / "current assets" intentionally removed --
        # those belong to CurrentAssetParser only.
        "tax asset", "tax assets", "notes to accounts",
    ]

    @staticmethod
    def parse(candidates: list[dict]) -> dict:
        results = {}
        trace = {}

        section_cands = filter_candidates_by_section(candidates, NonCurrentAssetParser.SECTION_KEYWORDS)
        if not section_cands:
            section_cands = candidates

        valid = []
        for c in section_cands:
            rej, reason = reject_candidate(c)
            if not rej and (c.get("candidate_type") or "").upper() in ("FINANCIAL_LINE_ITEM", "", "TOTAL_ROW"):
                valid.append(c)

        field_configs = {
            "Investment in Others": {
                "aliases": [
                    "investment in others", "investments in others",
                    "non-current investments", "non current investments",
                    "other investments", "other non current investments",
                    "investments others", "investment others",
                    "non current investment", "investment in mutual funds",
                ],
                "anti_aliases": ["security deposit", "deferred tax", "subsidiary", "group company", "investment in group companies"],
            },
            "Security Deposits": {
                "aliases": [
                    "security deposit", "security deposits", "rent deposit",
                    "rental deposit", "deposit with government",
                    "office deposit", "godown deposit",
                    "deposit for godown", "deposit for office",
                    "deposits for godown & office",
                ],
                "anti_aliases": [
                    "investment", "mutual fund", "share", "deferred tax", "advance tax", "tds",
                    "received",
                    "payable",
                    "refundable",
                ],
            },
            "Deferred Tax Asset": {
                "aliases": [
                    "deferred tax asset", "deferred tax assets", "dta",
                    "deferred tax asset (net)", "dta net",
                    "deferred tax asset net",
                ],
                "anti_aliases": ["advance tax", "tds", "current tax", "provision for tax", "deferred tax liability"],
            },
            "Advance Tax/TDS": {
                "aliases": [
                    "advance tax", "tds", "tax deducted at source",
                    "advance payment of tax", "advance tax / tds",
                    "advance tax/tds", "tds receivable", "advance income tax",
                    "tds refund", "advance tax and tds", "net advance payment of taxes",
                ],
                "anti_aliases": ["deferred tax", "provision for tax", "current tax", "deferred tax asset"],
            },
        }

        for field_name, config in field_configs.items():
            best = None
            best_score = 0.0
            best_match_type = "no_match"
            best_alternatives = []
            all_aliases = [field_name] + config["aliases"]
            anti_set = set(a.lower() for a in config.get("anti_aliases", []))

            for c in valid:
                lbl_clean = clean_text(c.get("label", ""))
                lbl_lower = c.get("label", "").lower()
                stmt_lower = (c.get("source_statement") or "").lower()
                ctx_lower = (c.get("context_path") or "").lower()

                # Hard-reject liability-section candidates for Security Deposits
                if field_name == "Security Deposits":
                    if any(k in ctx_lower or k in stmt_lower
                           for k in [
                               "current liabilit", "non-current liabilit",
                               "trade payable", "borrowing",
                           ]):
                        continue

                # Deferred Tax Asset must come from Balance Sheet, not P&L
                if field_name == "Deferred Tax Asset":
                    if any(k in stmt_lower for k in ["profit", "loss", "p&l", "revenue"]):
                        continue
                    if any(k in lbl_lower for k in ["expense", "current tax", "provision for tax", "provision for taxes"]):
                        continue

                # Advance Tax/TDS must not match deferred tax or provision rows
                if field_name == "Advance Tax/TDS":
                    if "deferred" in lbl_lower:
                        continue
                    if any(k in lbl_lower for k in ["provision", "current tax expense", "tax expense"]):
                        continue

                if anti_set:
                    has_anti = any(ak in lbl_lower for ak in anti_set)
                    if has_anti:
                        continue
                score, match_type = match_label(lbl_clean, field_name, all_aliases)
                if match_type == "exact" and score == 1.0:
                    best = c
                    best_score = 1.0
                    best_match_type = "exact"
                    break
                if score > best_score:
                    best_score = score
                    best = c
                    best_match_type = match_type
                if score > 0:
                    best_alternatives.append({
                        "label": c.get("label"),
                        "score": round(score, 3),
                        "match_type": match_type,
                        "page": c.get("page_number"),
                    })

            best_alternatives.sort(key=lambda x: -x["score"])
            confidence = best_score if best_score >= 0.7 else 0.0
            ftype = "NON_CURRENT_ASSET"
            if field_name == "Deferred Tax Asset":
                ftype = "TAX"
            elif field_name == "Advance Tax/TDS":
                ftype = "TAX"
            if best and confidence > 0:
                results[field_name] = build_result(field_name, best, confidence, best_match_type, ftype, best_alternatives)
            else:
                results[field_name] = build_not_found(field_name, ftype)

            trace[field_name] = {
                "field": field_name,
                "parser_used": "non_current_asset_parser",
                "candidate_selected": best.get("label") if best else None,
                "page": best.get("page_number") if best else None,
                "note": best.get("note_number") if best else None,
                "score": round(best_score, 3),
                "alternatives": best_alternatives[:5],
            }

        return results, trace


def run_priority_mapping(candidates: list[dict]) -> dict:
    results = {}
    full_trace = {}

    os_results, os_trace = OperatingStatementParser.parse(candidates)
    results.update(os_results)
    full_trace.update(os_trace)

    br_results, br_trace = BorrowingParser.parse(candidates)
    results.update(br_results)
    full_trace.update(br_trace)

    eq_results, eq_trace = EquityParser.parse(candidates)
    results.update(eq_results)
    full_trace.update(eq_trace)

    ca_results, ca_trace = CurrentAssetParser.parse(candidates)
    results.update(ca_results)
    full_trace.update(ca_trace)

    fa_results, fa_trace = FixedAssetParser.parse(candidates)
    results.update(fa_results)
    full_trace.update(fa_trace)

    nca_results, nca_trace = NonCurrentAssetParser.parse(candidates)
    results.update(nca_results)
    full_trace.update(nca_trace)

    try:
        output_dir = Path(__file__).parent.parent / "outputs"
        output_dir.mkdir(parents=True, exist_ok=True)
        with open(output_dir / "priority_field_trace.json", "w", encoding="utf-8") as f:
            json.dump(full_trace, f, indent=2, default=str)
    except Exception as e:
        logger.warning(f"Failed to write priority_field_trace.json: {e}")

    return results
