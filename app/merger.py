"""
Merges CMA extraction results from multiple documents into one year-wise table.

New extraction format per field:
  { "current": {value, confidence, evidence, page},
    "previous": {value, confidence, evidence, page} }

Each doc has current_fy and previous_fy.
The merger maps: doc.current → doc.current_fy, doc.previous → doc.previous_fy
"""
import logging
import re

from app.cma_fields import CMA_SECTIONS

logger = logging.getLogger(__name__)


def _canonical_fy(fy_string: str) -> str:
    """
    Normalize any FY string to canonical "YYYY-YY" form.

    Examples:
      "2024"       → "2023-24"   (bare end-year: assume Indian April-March FY)
      "2023-24"    → "2023-24"   (already canonical)
      "2023-2024"  → "2023-24"   (long form)
      "FY2024"     → "2023-24"
      "FY 2023-24" → "2023-24"
      "2024-25"    → "2024-25"
    """
    if not fy_string or fy_string.strip().lower() == "unknown":
        return fy_string

    s = fy_string.strip().upper().replace("FY", "").strip()

    # Pattern: "2023-24" or "2023-2024"
    m = re.match(r"^(\d{4})-(\d{2,4})$", s)
    if m:
        start = int(m.group(1))
        end_2 = m.group(2)[-2:]          # last 2 digits handle both "24" and "2024"
        return f"{start}-{end_2}"

    # Pattern: bare 4-digit year — interpret as the end year of the Indian FY
    m = re.match(r"^(\d{4})$", s)
    if m:
        end = int(m.group(1))
        start = end - 1
        return f"{start}-{str(end)[-2:]}"

    logger.warning(f"Could not canonicalize FY string: '{fy_string}'")
    return fy_string


def _fy_sort_key(fy: str) -> int:
    """Sort key for canonical FY strings. Returns a comparable int from start year + end digits."""
    m = re.match(r"^(\d{4})-(\d{2})$", fy)
    if m:
        return int(m.group(1)) * 100 + int(m.group(2))
    # Fallback: parse start year only
    try:
        return int(fy.split("-")[0]) * 100
    except Exception:
        return 0


def _empty_entry() -> dict:
    return {
        "value": None, "confidence": None,
        "evidence": None, "page": None,
        "source_doc_id": None, "source_filename": None, "is_primary": False,
    }


def _should_replace(existing: dict, candidate: dict, is_primary: bool) -> bool:
    """Return True if candidate is better than existing."""
    if existing.get("value") is None:
        return candidate.get("value") is not None
    if is_primary and not existing.get("is_primary", False):
        return True
    if is_primary == existing.get("is_primary", False):
        return float(candidate.get("confidence") or 0) > float(existing.get("confidence") or 0)
    return False


def merge_documents(
    company_slug: str,
    company_name: str,
    doc_results:  list[dict],
    raw: bool = False,
) -> dict:
    """
    Merge per-document extraction results into a single year-wise CMA table.

    Each doc_result must have:
      doc_id, filename, current_fy, previous_fy (or primary_fy/secondary_fy),
      status, extraction (or None)
    """
    sections_def = CMA_SECTIONS

    # Initialise scaffold
    cma_data: dict = {
        sk: {"label": sm["label"], "fields": {f: {} for f in sm["fields"]}}
        for sk, sm in sections_def.items()
    }

    all_fys:  list[str] = []
    warnings: list[str] = []
    docs_out: list[dict] = []

    for doc in doc_results:
        doc_id     = doc.get("doc_id") or doc.get("id") or "unknown"
        filename   = doc.get("filename") or doc.get("name") or "unknown"
        # Support both old primary_fy and new current_fy keys
        current_fy  = doc.get("current_fy") or doc.get("primary_fy") or "unknown"
        previous_fy = doc.get("previous_fy") or doc.get("secondary_fy") or "unknown"
        status      = doc.get("status", "unknown")
        extraction  = doc.get("extraction")

        fields_found = 0
        if extraction:
            fields_found = extraction.get("meta", {}).get("fields_found", 0)

        docs_out.append({
            "doc_id":       doc_id,
            "filename":     filename,
            "primary_fy":   current_fy,
            "secondary_fy": previous_fy,
            "status":       status,
            "fields_found": fields_found,
        })

        if not extraction or status != "success":
            warnings.append(f"{filename}: skipped ({status})")
            continue

        # Normalize FY strings to canonical "YYYY-YY" form so that "2024"
        # and "2023-24" are treated as the same key, not two separate columns.
        canonical_current  = _canonical_fy(current_fy)
        canonical_previous = _canonical_fy(previous_fy)
        if canonical_current != current_fy:
            logger.info(f"FY string normalized: '{current_fy}' → '{canonical_current}'")
            current_fy = canonical_current
        if canonical_previous != previous_fy:
            logger.info(f"FY string normalized: '{previous_fy}' → '{canonical_previous}'")
            previous_fy = canonical_previous

        if current_fy  != "unknown": all_fys.append(current_fy)
        if previous_fy != "unknown": all_fys.append(previous_fy)

        for sk, section_data in extraction.get("sections", {}).items():
            if sk not in cma_data:
                continue
            for field_name, fv in section_data.get("fields", {}).items():
                if field_name not in cma_data[sk]["fields"]:
                    continue

                bucket = cma_data[sk]["fields"][field_name]

                def _try_set(fy: str, year_key: str, is_primary: bool):
                    if not fy or fy == "unknown":
                        return
                    year_data = fv.get(year_key, {})
                    if not isinstance(year_data, dict):
                        return
                    candidate = {
                        "value":           year_data.get("value"),
                        "confidence":      year_data.get("confidence"),
                        "evidence":        year_data.get("evidence"),
                        "page":            year_data.get("page"),
                        "source_doc_id":   doc_id,
                        "source_filename": filename,
                        "is_primary":      is_primary,
                    }
                    if candidate["value"] is None:
                        return
                    existing = bucket.get(fy)
                    if existing is None or _should_replace(existing, candidate, is_primary):
                        bucket[fy] = candidate

                _try_set(current_fy,  "current",  is_primary=True)
                _try_set(previous_fy, "previous", is_primary=False)

    financial_years = sorted(
        set(fy for fy in all_fys if fy != "unknown"),
        key=_fy_sort_key
    )

    # Fill missing year slots with empty entry
    for sk in cma_data:
        for fn in cma_data[sk]["fields"]:
            bucket = cma_data[sk]["fields"][fn]
            for fy in financial_years:
                if fy not in bucket:
                    bucket[fy] = _empty_entry()

    return {
        "company_slug":    company_slug,
        "company_name":    company_name,
        "financial_years": financial_years,
        "documents":       docs_out,
        "cma_data":        cma_data,
        "field_mode":      "full_199",
        "warnings":        warnings,
    }
