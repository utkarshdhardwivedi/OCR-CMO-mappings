"""
CMA extraction orchestrator — v8.0

Pipeline:
  1. normalize_ocr_output() → structured candidates
  2. map_candidates_to_fields() → TF-IDF + dedicated parsers + priority field recovery
  3. _run_second_pass() → LLM recovery for null fields (if real API key available)
  4. _compute_for_year() → derive rollup/computed fields
"""

import json, logging, os, re, time
from pathlib import Path
from typing import Optional

from openai import OpenAI, InternalServerError, RateLimitError
from app.cma_fields import CMA_SECTIONS

logger = logging.getLogger(__name__)

CACHE_VERSION = "v10"


# ── Cache helpers ──────────────────────────────────────────────────────────────

def _ai_cache_dir() -> Path:
    d = Path(os.environ.get("UPLOADS_ROOT", "uploads")) / ".ai_cache"
    d.mkdir(parents=True, exist_ok=True)
    return d

def _load_ai_cache(doc_id: str) -> Optional[dict]:
    if not doc_id:
        return None
    try:
        cp = _ai_cache_dir() / f"{doc_id}.json"
        if cp.exists():
            data = json.loads(cp.read_text())
            if data.get("_cache_version") == CACHE_VERSION:
                logger.info(f"AI cache hit: {doc_id}")
                return data
            logger.info(f"Cache stale ({data.get('_cache_version')}) for {doc_id} — re-extracting")
    except Exception:
        pass
    return None

def _save_ai_cache(doc_id: str, data: dict) -> None:
    if not doc_id:
        return
    try:
        data["_cache_version"] = CACHE_VERSION
        (_ai_cache_dir() / f"{doc_id}.json").write_text(json.dumps(data))
    except Exception as e:
        logger.warning(f"AI cache save failed: {e}")

def clear_ai_cache(doc_id: str) -> bool:
    try:
        cp = _ai_cache_dir() / f"{doc_id}.json"
        if cp.exists():
            cp.unlink()
            return True
    except Exception:
        pass
    return False

def clear_all_ai_caches() -> int:
    count = 0
    try:
        for f in _ai_cache_dir().glob("*.json"):
            f.unlink()
            count += 1
    except Exception as e:
        logger.warning(f"AI cache clear failed: {e}")
    return count


# ── OpenAI client ─────────────────────────────────────────────────────────────

_client: Optional[OpenAI] = None

def _get_client() -> OpenAI:
    global _client
    if _client is None:
        key = os.environ.get("OPENAI_API_KEY", "")
        if not key:
            raise EnvironmentError("OPENAI_API_KEY not set")
        _client = OpenAI(api_key=key)
    return _client


# ── Unit detection ─────────────────────────────────────────────────────────────

def detect_unit(pages: list[dict]) -> str:
    """
    Detect whether the document reports figures in Lakhs, Crores, or Thousands.
    Scans the first 15 pages where the unit declaration typically appears.
    """
    sample = " ".join(p.get("text", "") for p in pages[:15]).lower()
    crore_signals  = ["in crores", "rs. in crores", "₹ in crores", "rupees in crores",
                      "(rs. crores)", "(₹ crores)", "amount in crore", "figures in crore"]
    lakh_signals   = ["in lakhs", "rs. in lakhs", "₹ in lakhs", "rupees in lakhs",
                      "(rs. lakhs)", "(₹ lakhs)", "amount in lakh", "figures in lakh"]
    thous_signals  = ["in thousands", "rs. in thousands", "₹ in thousands"]

    if any(x in sample for x in crore_signals):
        return "Crores"
    if any(x in sample for x in thous_signals):
        return "Thousands"
    if any(x in sample for x in lakh_signals):
        return "Lakhs"
    return "Lakhs"  # default — most Indian SME financials are in Lakhs





# ── Prompts ────────────────────────────────────────────────────────────────────

SYSTEM_MSG = """You are a senior financial analyst specializing in Indian company CMA (Credit Monitoring Arrangement) data extraction from audited financial statements.

You are expert at reading OCR-extracted text from Indian financial reports in Schedule III format and Ind AS standards.

ABSOLUTE RULES — follow these exactly:
1. NULL POLICY: If a field is NOT PRESENT in the document text, return {"value": null, "confidence": 0, "evidence": "not found", "page": null}. NEVER invent, estimate, or interpolate a value. Returning null is always correct when data is absent.
2. DIFFERENT VALUES: NEVER return the same non-zero value for both current and previous year unless the document explicitly shows the identical number in both columns. They will almost always be different.
3. NEGATIVE NUMBERS: Bracketed numbers are negative. (1,234.56) → -1234.56. Loss amounts in parentheses → negative.
4. PLAIN NUMBERS ONLY: Strip all currency symbols (₹, Rs.), commas, and unit labels. Return raw floats. "1,234.56 Lakhs" → 1234.56
5. CONFIDENCE SCORES: 0.95-1.0 = found directly in table. 0.80-0.94 = computed from nearby data. Below 0.80 = uncertain. 0 = not found."""







# ── Entry normalisation ────────────────────────────────────────────────────────

def _norm_entry(entry) -> Optional[dict]:
    """Normalise a single year's field result to standard schema."""
    if entry is None:
        return None
    if not isinstance(entry, dict):
        logger.warning(f"_norm_entry received unexpected type: {type(entry)}")
        return None

    val  = entry.get("value")
    conf = float(entry.get("confidence") or 0)

    # Normalise numeric values
    if isinstance(val, (int, float)):
        # Preserve genuine zero (val == 0) — no suppression
        val = round(float(val), 4)
    elif val is not None:
        s = str(val).strip()
        if s in ("", "null", "None", "N/A", "NA", "-"):
            val = None
        else:
            # Try to parse string numbers like "1,234.56" or "(1,234.56)" (accounting negative)
            try:
                # Bug fix #16: detect parenthesized accounting negatives before stripping parens
                is_accounting_negative = s.startswith("(") and s.endswith(")")
                cleaned = re.sub(r"[^\d.\-]", "", s.replace(",", ""))
                if cleaned:
                    parsed = round(float(cleaned), 4)
                    val = -parsed if is_accounting_negative and parsed > 0 else parsed
                else:
                    val = None
            except (ValueError, TypeError):
                val = None

    return {
        "value":      val,
        "confidence": round(conf, 2),
        "evidence":   str(entry.get("evidence") or "")[:300],
        "page":       entry.get("page"),
        "note":       entry.get("note"),
    }





# ── Post-extraction computed fields ───────────────────────────────────────────

def _safe(val) -> Optional[float]:
    try:
        return float(val) if val is not None else None
    except (TypeError, ValueError):
        return None


def _compute_for_year(fields_by_section: dict, year_key: str) -> dict:
    """
    Compute derived fields for one year (current / previous).
    Only fills fields that are null but calculable from already-extracted values.
    """
    def _get(sk: str, fn: str):
        return _safe(fields_by_section.get(sk, {}).get(fn, {}).get(year_key, {}).get("value"))

    def _set(sk: str, fn: str, val: float, ev: str):
        if sk in fields_by_section and fn in fields_by_section[sk]:
            existing = fields_by_section[sk][fn].get(year_key, {})
            if existing.get("value") is None and val is not None:
                fields_by_section[sk][fn][year_key] = {
                    "value":      round(val, 4),
                    "confidence": 0.92,
                    "evidence":   f"[COMPUTED] {ev}",
                    "page":       None,
                }

    ns   = _get("sales",               "Net Sales")
    pat  = _get("pnl",                 "Net Profit/Loss (PAT)")
    pbt  = _get("pnl",                 "Profit before Tax")
    dep  = _get("cost_of_sales",       "Depreciation")
    if dep is None:
        dep = _get("pnl", "Depreciation adjustments")
    int_ = _get("interest",            "Total Interest")
    ca   = _get("current_assets",      "Total Current Assets")
    cl   = _get("current_liabilities", "Total Current Liabilities")
    tl   = _get("term_liabilities",    "Total Term Liabilities")
    tol  = _get("term_liabilities",    "Total Outside Liabilities")
    nw   = _get("net_worth",           "Net Worth")
    ta   = _get("intangibles",         "Total Assets")
    intg = _get("intangibles",         "Total Intangible Assets")
    op   = _get("cost_of_sales",       "Total Cost of Sales")
    div  = _get("pnl",                 "Dividend paid")
    if div is None:
        div = 0
    sc   = _get("net_worth",           "Capital")
    res  = _get("net_worth",           "Other reserves")
    dr   = _get("current_assets",      "Domestic Receivables")
    tp   = _get("current_liabilities", "Sundry Creditors (Trade)")
    ocl  = _get("current_liabilities", "Other current Liabilities")

    # ── Net Worth from components ─────────────────────────────────────────────
    # Always compute/overwrite Net Worth from components if Capital (Share Capital) is available
    if sc is not None:
        # Try direct total first (Reserves and Surplus rollup)
        reserves_total = res  # "Other reserves" maps to the Reserves & Surplus total

        if reserves_total is not None:
            # Total is available — simple sum
            computed_nw = sc + reserves_total
            if "net_worth" in fields_by_section and "Net Worth" in fields_by_section["net_worth"]:
                fields_by_section["net_worth"]["Net Worth"][year_key] = {
                    "value":      round(computed_nw, 4),
                    "confidence": 0.95,
                    "evidence":   f"[COMPUTED] Capital({sc})+OtherReserves({reserves_total})",
                    "page":       None,
                }
        else:
            # Total null — fall back to summing individual reserve sub-components
            share_premium   = _get("net_worth", "Share Premium")
            if share_premium is None: share_premium = 0
            general_reserve = _get("net_worth", "General Reserve")
            if general_reserve is None: general_reserve = 0
            surplus_pl      = _get("net_worth",
                                   "Surplus or deficit in Profit & Loss account")
            if surplus_pl is None: surplus_pl = 0
            reval_reserve   = _get("net_worth", "Revaluation Reserve")
            if reval_reserve is None: reval_reserve = 0

            sub_components = [
                _get("net_worth", "Share Premium"),
                _get("net_worth", "General Reserve"),
                _get("net_worth", "Surplus or deficit in Profit & Loss account"),
                _get("net_worth", "Revaluation Reserve"),
            ]
            all_sub_null = all(v is None for v in sub_components)

            if all_sub_null:
                # No component data at all — use Share Capital as floor
                logger.warning(
                    f"Net Worth ({year_key}): Share Capital found but all reserve "
                    f"sub-components are null; using Share Capital as minimum."
                )
                if "net_worth" in fields_by_section and "Net Worth" in fields_by_section["net_worth"]:
                    fields_by_section["net_worth"]["Net Worth"][year_key] = {
                        "value":      round(sc, 4),
                        "confidence": 0.95,
                        "evidence":   f"[COMPUTED] Capital({sc}) only — reserves not found",
                        "page":       None,
                    }
            else:
                components_sum = share_premium + general_reserve + surplus_pl + reval_reserve
                computed_nw    = sc + components_sum
                if "net_worth" in fields_by_section and "Net Worth" in fields_by_section["net_worth"]:
                    fields_by_section["net_worth"]["Net Worth"][year_key] = {
                        "value":      round(computed_nw, 4),
                        "confidence": 0.95,
                        "evidence":   f"[COMPUTED] Capital({sc})+SharePremium({share_premium})+GenReserve({general_reserve})+SurplusPL({surplus_pl})+RevalRes({reval_reserve})",
                        "page":       None,
                    }
                logger.debug(
                    f"Net Worth ({year_key}) from sub-components: "
                    f"SC={sc} + Premium={share_premium} + GenRes={general_reserve} "
                    f"+ SurplusPL={surplus_pl} + Reval={reval_reserve} = {computed_nw}"
                )

        # Validate against Balance Sheet Shareholders' Funds total if available
        bs_nw = _get("net_worth", "Net Worth")
        total_liabilities = _get("net_worth", "Total Liabilities")
        if bs_nw is not None and total_liabilities is not None and total_liabilities != 0:
            diff_pct = abs(bs_nw - total_liabilities) / abs(total_liabilities)
            if diff_pct > 0.02:
                logger.warning(
                    f"Net Worth mismatch ({year_key}): computed={bs_nw:.2f} "
                    f"vs Total Liabilities={total_liabilities:.2f} "
                    f"({diff_pct:.1%} diff)"
                )

    nw_from_bs = _get("net_worth", "Net Worth")
    if nw_from_bs is not None:
        nw = nw_from_bs

    # Cash Accruals = PAT + Depreciation
    if pat is not None and dep is not None:
        _set("pnl", "Cash Accruals", pat + dep, f"PAT({pat})+Dep({dep})")
    cash_acc = _get("pnl", "Cash Accruals")

    # Retained Profit / Retained Cash Profits
    if pat is not None:
        _set("pnl", "Retained Profit", pat - div, f"PAT({pat})-Div({div})")
    if cash_acc is not None:
        _set("pnl", "Retained Cash Profits", cash_acc - div, f"CashAcc({cash_acc})-Div({div})")

    # ── PBDIT = PBT + Interest + Depreciation ± Exceptional Items ───────────────
    # CMA convention: PBDIT includes Other Income (it's already in PBT).
    # Standard formula: PBT + Interest + Dep  (correct for most Indian companies).
    # Adjustment: if Exceptional Items exist in PBT they distort it — reverse them.
    # "Exceptional Items" is not a standard CMA field, so _get returns None for
    # normal companies (no-op). Only fires when the field is explicitly extracted.
    if pbt is not None:
        _int  = 0 if int_ is None else int_
        _dep  = 0 if dep  is None else dep
        pbdit_raw = pbt + _int + _dep

        _set("pnl", "PBDIT", pbdit_raw,
             f"PBT({pbt})+Int({_int})+Dep({_dep})")

        # ── Top-down cross-check (log only, never overwrites) ─────────────────
        # PBDIT ≈ Net Sales + Other Income − Cost of Sales − Selling − Admin − Other Exp
        oth_inc  = _get("other_income_expenses", "Other Income") or 0
        sell_exp = _get("profitability",          "Selling Expenses") or 0
        adm_exp  = _get("profitability",          "Administrative Expenses") or 0
        oth_exp  = _get("other_income_expenses",  "Other Expenses") or 0
        if ns is not None and op is not None:
            pbdit_top = ns + oth_inc - op - sell_exp - adm_exp - oth_exp
            pbdit_bottom = _get("pnl", "PBDIT")
            if pbdit_bottom is not None:
                base = max(abs(pbdit_bottom), abs(pbdit_top), 1.0)
                diff_pct = abs(pbdit_bottom - pbdit_top) / base
                if diff_pct > 0.05:
                    logger.warning(
                        f"PBDIT cross-check ({year_key}): bottom-up={pbdit_bottom:.2f} "
                        f"top-down={pbdit_top:.2f} diff={diff_pct:.1%} "
                        f"(top-down: Sales({ns})+OthInc({oth_inc})"
                        f"-COS({op})-Sell({sell_exp})-Adm({adm_exp})-OthExp({oth_exp}))"
                    )

    pbdit = _get("pnl", "PBDIT")

    # Operating Profit before interest
    if pbt is not None and int_ is not None:
        _set("profitability", "Operating Profit before interest", pbt + int_, f"PBT({pbt})+Int({int_})")

    # Gross Profit = Net Sales - Cost of Sales
    if ns is not None and op is not None:
        _set("profitability", "Gross profit", ns - op, f"Sales({ns})-CostOfSales({op})")
    gp = _get("profitability", "Gross profit")

    # Ratio calculations
    if ns and ns != 0:
        if gp is not None:
            _set("profitability", "Gross Profit/Sales",      round(gp / ns, 4),     f"GP({gp})/Sales({ns})")
        if pbdit is not None:
            _set("pnl",           "PBDIT/Sales",             round(pbdit / ns, 4),  f"PBDIT({pbdit})/Sales({ns})")
        opbi = _get("profitability", "Operating Profit before interest")
        if opbi is not None:
            _set("pnl",           "Operating Profits/Sales", round(opbi / ns, 4),   f"OpProfit({opbi})/Sales({ns})")
        if pbt is not None:
            _set("pnl",           "PBT/Sales",               round(pbt / ns, 4),    f"PBT({pbt})/Sales({ns})")
        if pat is not None:
            _set("pnl",           "PAT/Sales",               round(pat / ns, 4),    f"PAT({pat})/Sales({ns})")
        ca2 = _get("pnl", "Cash Accruals")
        if ca2 is not None:
            _set("pnl",           "Cash Accruals/Sales",     round(ca2 / ns, 4),    f"CashAcc({ca2})/Sales({ns})")
        if op is not None:
            _set("pnl",           "RM Content in sales",     round(op / ns, 4),     f"CostOfSales({op})/Sales({ns})")
        if dr is not None:
            _set("working_capital", "Domestic receivables - Days Gross Domestic Sales",
                 round(dr / ns * 365, 1), f"({dr}/{ns})*365")
        total_recv = _get("working_capital", "Total Receivables") or dr
        if total_recv is not None:
            _set("working_capital", "Total Receivables/Gross Sales",
                 round(total_recv / ns * 365, 1), f"({total_recv}/{ns})*365 days")

    # Tangible Net Worth
    tnw = (nw - intg) if (nw is not None and intg is not None) else nw
    if tnw is not None:
        _set("ratios", "Tangible Net Worth", tnw, f"NetWorth({nw})-Intangibles({intg or 0})")

    # Working capital metrics
    if ca is not None and cl is not None:
        nwc = ca - cl
        _set("ratios", "Net Working Capital", nwc, f"CA({ca})-CL({cl})")
        if cl != 0:
            _set("ratios", "Current Ratio", round(ca / cl, 2), f"CA({ca})/CL({cl})")
        nwc2 = _get("ratios", "Net Working Capital")
        if nwc2 is not None and ca != 0:
            _set("working_capital", "NWC % to Current Assets",
                 round(nwc2 / ca * 100, 2), f"NWC({nwc2})/CA({ca})*100")

    # Leverage ratios
    tnw_val = _get("ratios", "Tangible Net Worth") or tnw
    if tl is not None and tnw_val is not None and tnw_val != 0:
        _set("ratios", "Debt/Equity",  round(tl  / tnw_val, 2), f"TermLiab({tl})/TNW({tnw_val})")
    if tol is not None and tnw_val is not None and tnw_val != 0:
        _set("ratios", "TOL/Equity",   round(tol / tnw_val, 2), f"TOL({tol})/TNW({tnw_val})")
    if pbdit is not None and ta is not None and ta != 0:
        _set("ratios", "ROCE",         round(pbdit / ta * 100, 2), f"PBDIT({pbdit})/TotalAssets({ta})*100")

    # Working capital gap
    if ca is not None and tp is not None:
        other = ocl or 0
        _set("working_capital", "Working Capital gap",
             round(ca - tp - other, 2), f"CA({ca})-TradePay({tp})-OtherCL({other})")

    # Break-even analysis
    sales_be = _get("break_even", "Sales") or ns
    vc       = _get("break_even", "Total Variable Costs")
    fc       = _get("break_even", "Fixed Costs")
    dep_be   = dep or 0
    if sales_be and vc and fc and sales_be != 0:
        contrib = sales_be - vc
        _set("break_even", "Contribution", contrib, f"Sales({sales_be})-VarCosts({vc})")
        if contrib > 0:
            pvr = contrib / sales_be
            bep = fc / pvr
            _set("break_even", "Break Even Level of Sales",
                 round(bep, 2), f"FC({fc})/PVR({round(pvr,4)})")
            _set("break_even", "Cash Break Even of Sales",
                 round((fc - dep_be) / pvr, 2), f"(FC({fc})-Dep({dep_be}))/PVR({round(pvr,4)})")

    # Depreciation adjustments default
    if dep is not None:
        _set("pnl", "Depreciation adjustments", dep, f"Same as Depreciation({dep})")

    # Transfer to Reserves default 0 when not mentioned
    if fields_by_section.get("pnl", {}).get("Transfer to Reserves", {}).get(year_key, {}).get("value") is None:
        _set("pnl", "Transfer to Reserves", 0, "Not mentioned — defaulted to 0")

    return fields_by_section


# ── Targeted second-pass: hunt for null fields ────────────────────────────────

# Per-field search terms for the targeted pass.
# Maps CMA field name → list of strings to search in document text.
FIELD_SEARCH_TERMS: dict[str, list[str]] = {
    # Sales
    "Domestic Sale":         ["domestic sale", "sale of products", "freight & handling income", "freighl & handling"],
    "Export Sale":           ["export sale", "export revenue", "foreign revenue"],
    "Net Sales":             ["revenue from operations", "net revenue", "net sales", "total revenue from operations", "turnover"],
    "Trade Discount":        ["trade discount", "rebate"],
    # Cost of Sales
    "Purchases":             ["cost of materials consumed", "purchases of stock-in-trade", "raw material consumed", "material consumed", "operating expenses", "freight & handling expenses"],
    "Services":              ["service expenses", "subcontracting", "contract labour"],
    "Freight & Handling Expenses": ["freight & handling","freight and handling","freight charges","handling charges","freight expenses"],
    "Vehicle Running Expenses":    ["vehicle running","vehicle expenses","motor vehicle expenses","vehicle maintenance"],
    "Insurance":             ["insurance","insurance expenses","insurance charges","insurance premium"],
    "Depreciation":          ["depreciation and amortization", "depreciation expense", "depreciation for the year"],
    "Transport Expenses":    ["transport expenses", "freight charges", "vehicle running", "transport", "transportation charges"],
    "Fuel Expenses":         ["fuel expenses", "power and fuel", "fuel cost"],
    "Repair & Maintenance":  ["repair & maintenance", "repairs and maintenance"],
    "Total Cost of Sales":   ["total operating expenses", "total cost of sales", "total expenses"],
    # P&L
    "Profit before Tax":     ["profit before tax", "profit/(loss) before tax", "profit before exceptional items and tax"],
    "Provision for Taxes":   ["tax expense", "provision for tax", "current tax"],
    "Net Profit/Loss (PAT)": ["profit for the year", "profit after tax", "net profit/(loss)", "profit/(loss) for the year"],
    "Total Interest":        ["finance costs", "interest expense", "finance charges", "bank interest"],
    "PBDIT":                 ["pbdit", "ebitda", "earnings before interest"],
    "Dividend paid":         ["dividend paid", "interim dividend", "final dividend"],
    "Other Income":          ["other income","miscellaneous income","non operating income","non-operating income"],
    "Other interests":       ["other interests","interest income","interest earned","interest received","other interest"],
    "Interest/Dividend/Royalties": ["dividend income","royalty income","dividend received","interest and dividend income"],
    # Balance Sheet — Liabilities
    "Capital":               ["equity share capital", "share capital", "paid-up share capital"],
    "Share Premium":         ["share premium","securities premium","share premium account","securities premium reserve"],
    "Other reserves":        ["reserves and surplus", "other equity", "securities premium", "surplus in statement"],
    "Net Worth":             ["total equity", "shareholders' funds", "net worth", "shareholders equity"],
    "Total Current Liabilities":  ["total current liabilities"],
    "Total Term Liabilities":     ["total long-term liabilities", "total non-current liabilities"],
    "Short Term loans from Applicant Bank": ["cash credit from bank", "cc from bank", "cash credit", "working capital loan"],
    "Short Term loans From Other banks":    ["short term borrowings from others","borrowings from other banks","other bank loans","working capital loan from other banks" ],
    "Sundry Creditors (Trade)":   ["trade payables", "sundry creditors", "creditors for goods"],
    "Installments of term Loan":  ["current maturities of", "current maturity of long term", "installment due"],
    "Other current Liabilities":  ["other current liabilities"],
    "Other Statutory Liabilities": ["other statutory liabilities","statutory liabilities","statutory dues payable","government dues payable"],
    "Long Term provisions":       ["long term provisions", "provision for gratuity", "provision for leave"],
    "Term Loan from Bank":        ["term loan from bank", "term loan", "long term borrowings"],
    "Unsecured Loans":            ["unsecured loans", "loan from director", "inter corporate deposit"],
    "Unsecured Loans from Directors": ["loan from directors","directors loan","loans from directors"],
    "Total Outside Liabilities":  ["total outside liabilities", "total debt", "total liabilities"],
    # Balance Sheet — Assets
    "Total Current Assets":   ["total current assets"],
    "Total Assets":           ["total assets", "total net assets"],
    "Cash & Bank Balances":   ["cash and cash equivalents", "cash in hand", "bank balances"],
    "Deferred receivables":   ["deferred receivables","current deferred receivables"],
    "Domestic Receivables":   ["trade receivables", "sundry debtors", "debtors"],
    "Finished Goods":         ["finished goods", "stock of finished goods"],
    "Stock in Process":       ["work in progress", "work-in-progress", "wip"],
    "Imported Raw Material":  ["imported raw material", "imported rm"],
    "Indigenous Rawmaterial": ["indigenous raw material", "indigenous rm", "domestic raw material"],
    "Advances to Suppliers":  ["advances to suppliers", "advance to vendor", "capital advance", "supplier advances", "advance to vendors", "vendor advances"],
    "Other Current Assets":   ["other current assets", "prepaid expenses"],
    # Fixed Assets
    "Gross Block":            ["gross block", "cost of assets", "total gross block", "property plant and equipment"],
    "Net Block":              ["net block", "written down value", "net carrying value", "property plant"],
    "Depreciation to Date":   ["accumulated depreciation", "depreciation to date", "total depreciation till"],
    "Deferred Tax Asset":     ["deferred tax asset", "dta", "deferred tax"],
    "Fixed Deposits with Banks": ["fixed deposits","bank fixed deposits","term deposits"],
    "Deferred Receivables":   ["long term deferred receivables","non current deferred receivables"],
    "Security Deposits":      ["security deposit","security deposits","deposit for office","deposit for godown","rental deposit"],
    "Advance Tax/TDS":        ["advance tax","advance tax tds","taxes paid in advance","income tax receivable"],
    "Capital expenditure in work-in-process": ["capital work in progress", "cwip"],
    # Ratios
    "Net Working Capital":    ["net working capital", "nwc"],
    "Current Ratio":          ["current ratio"],
    "Debt/Equity":            ["debt equity ratio", "debt/equity"],
    # Additional
    "Contingent Liabilities": ["contingent liabilities", "contingencies", "off balance sheet"],
    "Gratuity Liability":     ["gratuity liability", "provision for gratuity", "gratuity"],
    # Interest
    "Interest on TL":         ["interest on term loan", "interest on tl", "bank interest"],
    "Interest on CC":         ["interest on cc", "interest on cash credit", "interest on working capital"],
    # Administrative
    "Selling Expenses":       ["selling expenses", "selling & distribution", "marketing expenses"],
    "Administrative Expenses": ["administrative expenses", "general and admin", "general & administration"],
}


def _find_field_snippets(pages: list[dict], fields: list[str]) -> dict[str, str]:
    """
    Search ALL pages for text matching each field name or its synonyms.
    Returns {field_name: "snippet text with page numbers"}.

    Only returns results for fields that are found somewhere in the document.

    Improvements over naïve approach:
    - Collects ALL matches per page (no break after first hit).
    - Merges overlapping/adjacent windows into one contiguous block so that
      Notes tables where the heading is on line 1 and values on lines 15-25
      are captured in a single snippet rather than being truncated.
    - Uses a larger window for fields that are typically disclosed in long
      Notes tables (Other Income, Finance Costs, Employee Benefits, etc.).
    """
    # Fields whose values appear in long Notes breakdowns — use a wider window
    # so the full table is captured in one snippet pass.
    LARGE_WINDOW_FIELDS = {
        "Other Income", "Other Expenses", "Other interests",
        "Total Interest", "Interest on TL", "Interest on CC",
        "Administrative Expenses", "Selling Expenses",
        "Purchases", "Services",
        "Short Term loans from Applicant Bank", "Short Term loans From Other banks",
        "Unsecured Loans", "Unsecured Loans from Directors",
        "Long Term provisions", "Other current Liabilities",
        "Other Statutory Liabilities",
        "Deferred Tax Asset",
    }
    DEFAULT_WINDOW = 5   # lines before + after for Balance Sheet rows
    LARGE_WINDOW   = 25  # lines before + after for Notes tables

    results: dict[str, str] = {}
    full_pages = sorted(pages, key=lambda p: p["page"])

    for field in fields:
        window = LARGE_WINDOW if field in LARGE_WINDOW_FIELDS else DEFAULT_WINDOW
        search_terms = [field.lower()] + [t.lower() for t in FIELD_SEARCH_TERMS.get(field, [])]
        matches = []

        for page in full_pages:
            lines = page["text"].split("\n")
            n = len(lines)

            # Collect all hit line indices on this page first
            hit_indices = [
                i for i, line in enumerate(lines)
                if any(term in line.lower() for term in search_terms)
            ]
            if not hit_indices:
                continue

            # Convert hit indices → (start, end) windows, then merge overlapping ranges
            # so a Note heading on line 1 and sub-lines on lines 15-25 become one block.
            windows = [(max(0, i - window), min(n, i + window + 1)) for i in hit_indices]
            merged: list[tuple[int, int]] = []
            for ws, we in sorted(windows):
                if merged and ws <= merged[-1][1]:          # overlaps or adjacent
                    merged[-1] = (merged[-1][0], max(merged[-1][1], we))
                else:
                    merged.append((ws, we))

            for ws, we in merged:
                snippet = "\n".join(lines[ws:we]).strip()
                if snippet:
                    matches.append(f"[Page {page['page']}]\n{snippet}")

        logger.debug(
            f"_find_field_snippets('{field}'): "
            f"{len(matches)} snippet(s) across {len(full_pages)} pages, "
            f"window={window}"
        )

        if matches:
            results[field] = "\n\n".join(matches[:6])  # top 6 merged blocks

    return results


SECOND_PASS_TEMPLATE = """You are extracting SPECIFIC MISSING fields from targeted document snippets.

FINANCIAL YEARS: Current = {current_fy} (LEFT column) | Previous = {previous_fy} (RIGHT column)
DOCUMENT UNIT: ₹ {unit}
SECTION: {section}

FIELDS TO EXTRACT (these were null in the first pass — find them now):
{fields}

TARGETED TEXT SNIPPETS (found by searching document for each field name):
{snippets}

TWO-COLUMN RULE: LEFT column = {current_fy}, RIGHT column = {previous_fy}.
NEGATIVE NUMBERS: (485.16) → -485.16.
NULL POLICY: Return null only if genuinely not present in the snippets.

Return ONLY valid JSON:
{{
  "FieldName": {{
    "current":  {{"value": <number|null>, "confidence": <0-1>, "evidence": "<exact quote>", "page": <int|null>}},
    "previous": {{"value": <number|null>, "confidence": <0-1>, "evidence": "<exact quote>", "page": <int|null>}}
  }}
}}"""


def _run_second_pass(
    sections_out:  dict,
    pages:         list[dict],
    current_fy:    str,
    previous_fy:   str,
    unit:          str,
) -> dict:
    """
    For every field that is null in BOTH years after main extraction,
    search the document for targeted text snippets and run a focused AI call.
    Updates sections_out in-place. Returns sections_out.
    """
    if os.environ.get("OPENAI_API_KEY", "").lower() == "mock":
        return sections_out

    # Filter pages to only active pages
    try:
        from app.ocr_normalizer import classify_and_split_pages
        splits = classify_and_split_pages(pages)
        active_page_nums = set(
            splits["balance_sheet_pages"] +
            splits["profit_loss_pages"] +
            splits["cashflow_pages"] +
            splits["notes_pages"]
        )
        pages = [p for p in pages if p["page"] in active_page_nums]
    except Exception as e:
        logger.warning(f"Failed to split/filter pages in second pass: {e}")

    client = _get_client()
    model  = os.environ.get("OPENAI_MODEL", "gpt-4o")

    for section_key, section_data in sections_out.items():
        label  = section_data["label"]
        fields = section_data["fields"]

        # Find fields that are still null for both years
        null_fields = [
            fn for fn, fv in fields.items()
            if fv.get("current",  {}).get("value") is None
            and fv.get("previous", {}).get("value") is None
        ]
        if not null_fields:
            continue

        logger.info(f"Second pass: {label} — {len(null_fields)} null fields")

        # Search document for snippets near each null field
        snippets = _find_field_snippets(pages, null_fields)
        if not snippets:
            logger.info(f"  → no snippets found for any null field in {label}")
            continue

        # Only attempt fields we actually found snippets for
        fields_with_snippets = [f for f in null_fields if f in snippets]
        if not fields_with_snippets:
            continue

        snippet_text = "\n\n---\n\n".join(
            f"FIELD: {fn}\n{snippets[fn]}"
            for fn in fields_with_snippets
        )

        # Split into batches of 8 to keep calls focused
        BATCH = 8
        for batch_start in range(0, len(fields_with_snippets), BATCH):
            batch_fields = fields_with_snippets[batch_start: batch_start + BATCH]
            batch_snips  = "\n\n---\n\n".join(
                f"FIELD: {fn}\n{snippets[fn]}" for fn in batch_fields
            )
            batch_prompt = SECOND_PASS_TEMPLATE.format(
                current_fy  = current_fy,
                previous_fy = previous_fy,
                unit        = unit,
                section     = label,
                fields      = "\n".join(f"- {f}" for f in batch_fields),
                snippets    = batch_snips,
            )

            for attempt in range(3):
                try:
                    resp = client.chat.completions.create(
                        model           = model,
                        messages        = [
                            {"role": "system", "content": SYSTEM_MSG},
                            {"role": "user",   "content": batch_prompt},
                        ],
                        temperature     = 0,
                        response_format = {"type": "json_object"},
                        timeout         = 90,
                    )
                    raw = json.loads(resp.choices[0].message.content)

                    # Merge results back into sections_out
                    for fn in batch_fields:
                        entry = raw.get(fn, {})
                        if not isinstance(entry, dict):
                            continue
                        cur = _norm_entry(entry.get("current",  {}))
                        pre = _norm_entry(entry.get("previous", {}))
                        if cur and cur.get("value") is not None:
                            fields[fn]["current"]  = cur
                        if pre and pre.get("value") is not None:
                            fields[fn]["previous"] = pre

                    found_now = sum(
                        1 for fn in batch_fields
                        if fields[fn].get("current",  {}).get("value") is not None
                        or fields[fn].get("previous", {}).get("value") is not None
                    )
                    logger.info(f"  Second pass batch {batch_start//BATCH+1}: {found_now}/{len(batch_fields)} recovered")
                    break

                except (InternalServerError, RateLimitError) as e:
                    time.sleep(5 * (attempt + 1))
                except Exception as e:
                    logger.error(f"Second pass error for {label}: {e}")
                    break

    return sections_out


# ── Public extraction API ──────────────────────────────────────────────────────

def extract_cma_fields(
    pages:        list[dict],
    source_file:  str = "",
    doc_id:       str = "",
    current_fy:   str = "unknown",
    previous_fy:  str = "unknown",
) -> dict:
    """
    Extract all CMA fields for BOTH years from a document.

    Uses the full document — no page filtering, no character truncation.
    Text is split into overlapping 20k-char chunks and each section is
    routed to its most-relevant chunks. Best confidence wins at merge.

    Returns:
    {
      meta: { source_file, doc_id, current_fy, previous_fy, unit, coverage_pct, ... },
      sections: {
        section_key: {
          label: str,
          fields: {
            field_name: {
              "current":  { value, confidence, evidence, page },
              "previous": { value, confidence, evidence, page }
            }
          }
        }
      }
    }
    """
    # Return immediately on cache hit
    cache_key = doc_id
    cached = _load_ai_cache(cache_key)
    if cached:
        return cached

    # Detect reporting unit (Lakhs / Crores / Thousands)
    unit = detect_unit(pages)
    logger.info(f"{source_file}: unit={unit}, pages={len(pages)}")

    # Run normalizer to get candidate hints from table data
    try:
        from app.ocr_normalizer import normalize_ocr_output
        candidates = normalize_ocr_output(pages).get("candidates", [])
    except Exception as e:
        logger.warning(f"Failed to run normalizer: {e}")
        candidates = []

    # Run mapping engine to align candidates to fields
    from app.cma_mapper import map_candidates_to_fields
    mapped_fields = map_candidates_to_fields(candidates, current_fy, previous_fy, unit)

    sections_out = {}
    total_fields = 0

    for section_key, meta in CMA_SECTIONS.items():
        section_fields = {}
        for field in meta["fields"]:
            section_fields[field] = mapped_fields.get(field, {
                "current": {"value": None, "confidence": 0.0, "evidence": "not found", "page": None, "note": None},
                "previous": {"value": None, "confidence": 0.0, "evidence": "not found", "page": None, "note": None}
            })
            total_fields += 1

        sections_out[section_key] = {
            "label":  meta["label"],
            "fields": section_fields,
        }


    # ── Post-computation ───────────────────────────────────────────────────────
    # Build flat lookup for computed fields
    fields_lookup: dict = {
        sk: {fn: sv["fields"][fn] for fn in sv["fields"]}
        for sk, sv in sections_out.items()
    }

    # Compute derived fields for both years
    for year_key in ("current", "previous"):
        _compute_for_year(fields_lookup, year_key)

    # Write computed values back into sections_out
    for sk in sections_out:
        for fn in sections_out[sk]["fields"]:
            sections_out[sk]["fields"][fn] = fields_lookup[sk][fn]

    # --- SECOND PASS ---
    # Log the primary pass null fields
    null_fields_count = sum(
        1 for sv in sections_out.values()
        for fv in sv["fields"].values()
        if fv.get("current", {}).get("value") is None
        and fv.get("previous", {}).get("value") is None
    )
    logger.info(f"Primary pass: {null_fields_count} null fields, running second pass")

    # Run second pass
    _run_second_pass(sections_out, pages, current_fy, previous_fy, unit)

    # Re-run post-computation now that new fields might be populated
    fields_lookup = {
        sk: {fn: sv["fields"][fn] for fn in sv["fields"]}
        for sk, sv in sections_out.items()
    }
    for year_key in ("current", "previous"):
        _compute_for_year(fields_lookup, year_key)
    for sk in sections_out:
        for fn in sections_out[sk]["fields"]:
            sections_out[sk]["fields"][fn] = fields_lookup[sk][fn]

    # Log final null count
    null_after = sum(
        1 for sec in sections_out.values()
        for entry in sec["fields"].values()
        if entry is None or (
            entry.get("current", {}).get("value") is None and
            entry.get("previous", {}).get("value") is None
        )
    )
    logger.info(f"Final null field count: {null_after} / {total_fields}")
    # --- END SECOND PASS ---

    # Final count after computation
    found_after = sum(
        1 for sv in sections_out.values()
        for fv in sv["fields"].values()
        if fv.get("current", {}).get("value") is not None
        or fv.get("previous", {}).get("value") is not None
    )

    result = {
        "meta": {
            "source_file":      source_file,
            "doc_id":           doc_id,
            "current_fy":       current_fy,
            "previous_fy":      previous_fy,
            "unit":             unit,
            "total_fields":     total_fields,
            "fields_found":     found_after,
            "fields_not_found": total_fields - found_after,
            "coverage_pct":     round(found_after / total_fields * 100, 1) if total_fields else 0,
            "chunks_used":      len(pages),
            "total_pages":      len(pages),
        },
        "sections": sections_out,
    }

    _save_ai_cache(cache_key, result)
    logger.info(f"{source_file}: extraction complete — {found_after}/{total_fields} fields ({result['meta']['coverage_pct']}%)")
    return result
