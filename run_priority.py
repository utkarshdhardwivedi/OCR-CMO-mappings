r"""
run_priority.py — Priority Field Mapper (entry point 1)

Extracts only the 28 priority CMA fields from a financial PDF and outputs:
  - A JSON trace with per-field match details
  - A simplified Excel spreadsheet with just the priority fields

Usage:
    python run_priority.py -i inputs/CLL\ FY\ 2022-23\ Standalone\ Financials.pdf
    python run_priority.py -i inputs/your_file.pdf -o my_outputs
    python run_priority.py                          # auto-picks first PDF in inputs/
"""

import os, sys, json, time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

if "OPENAI_API_KEY" not in os.environ:
    os.environ["OPENAI_API_KEY"] = "mock"

from app.pdf_reader import extract_all_text, get_financial_year
from app.ocr_normalizer import normalize_ocr_output
from app.priority_mapper import run_priority_mapping, PRIORITY_FIELDS, PRIORITY_FIELD_STRATEGY
from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill, Alignment, Border, Side

PRIORITY_ORDER = [
    "Capital", "Share Premium", "Net Worth",
    "Term Loan from Bank", "Unsecured Loans from Directors", "Other term Liabilities",
    "Short Term loans from Applicant Bank", "Short Term loans From Other banks",
    "Other Statutory Liabilities",
    "Cash & Bank Balances", "Fixed Deposits with Banks", "Deferred receivables",
    "Advances to Suppliers",
    "Gross Block", "Capital expenditure in work-in-process",
    "Investment in Others", "Security Deposits", "Deferred Tax Asset", "Advance Tax/TDS",
    "Domestic Sale", "Freight & Handling Expenses", "Vehicle Running Expenses",
    "Insurance", "Selling Expenses", "Administrative Expenses",
    "Other interests", "Interest/Dividend/Royalties", "Other Income",
]

def clean_value(val):
    if val is None:
        return None
    try:
        return round(float(val), 2)
    except (ValueError, TypeError):
        return None

def run():
    import argparse
    parser = argparse.ArgumentParser(description="Priority CMA Field Extractor")
    parser.add_argument("--input", "-i", type=str, help="Path to input PDF")
    parser.add_argument("--output-dir", "-o", type=str, default="outputs",
                        help="Directory for output files (default: outputs/)")
    parser.add_argument("--include-bs", action="store_true",
                        help="Include Balance Sheet & P&L overview columns in Excel")
    args = parser.parse_args()

    input_dir = Path("inputs")
    output_dir = Path(args.output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)

    # Determine PDF path
    pdf_path = None
    if args.input:
        pdf_path = Path(args.input)
    else:
        pdfs = list(input_dir.glob("*.pdf"))
        if pdfs:
            pdf_path = pdfs[0]
            print(f"Auto-selected: {pdf_path.name}")
        else:
            print("Error: No PDF found in inputs/. Use --input to specify.")
            sys.exit(1)

    if not pdf_path.exists():
        print(f"Error: File not found: {pdf_path}")
        sys.exit(1)

    t0 = time.time()
    print(f"[1/4] OCR: {pdf_path.name}")
    pages = extract_all_text(pdf_path)
    print(f"       {len(pages)} pages extracted")

    if not pages:
        print("Error: No text extracted.")
        sys.exit(1)

    current_fy, previous_fy = get_financial_year(pdf_path, pages)
    print(f"[2/4] FY detected: current={current_fy}, previous={previous_fy}")

    print("[3/4] Normalizing OCR output & running priority mapper...")
    norm = normalize_ocr_output(pages)
    candidates = norm.get("candidates", [])
    print(f"       {len(candidates)} candidates generated")

    if not candidates:
        print("Warning: No candidates from normalizer. Check OCR quality.")
        print("       Saving raw OCR text for debugging.")
        with open(output_dir / "raw_ocr_text.json", "w", encoding="utf-8") as f:
            json.dump(pages, f, indent=2, default=str)

    results = run_priority_mapping(candidates)

    # Save JSON trace
    trace_path = output_dir / "priority_field_trace.json"
    with open(trace_path, "w", encoding="utf-8") as f:
        json.dump(results, f, indent=2, default=str)
    print(f"       Trace saved: {trace_path}")

    # Build Excel
    print("[4/4] Generating priority fields Excel...")
    wb = Workbook()
    ws = wb.active
    ws.title = "Priority Fields"

    hdr_font = Font(bold=True, color="FFFFFF", size=11)
    hdr_fill = PatternFill("solid", fgColor="1F3864")
    hdr_align = Alignment(horizontal="center", vertical="center", wrap_text=True)
    cell_font = Font(size=10)
    cell_align = Alignment(horizontal="right", vertical="center")
    label_align = Alignment(horizontal="left", vertical="center")
    thin_border = Border(
        left=Side(style="thin", color="CCCCCC"),
        right=Side(style="thin", color="CCCCCC"),
        top=Side(style="thin", color="CCCCCC"),
        bottom=Side(style="thin", color="CCCCCC"),
    )
    found_fill = PatternFill("solid", fgColor="E2EFDA")
    nf_fill = PatternFill("solid", fgColor="FCE4EC")

    headers = ["#", "Priority Field", "Strategy / Section", "Value (Current FY)",
               "Matched Label", "Confidence", "Match Type", "Previous FY",
               "Page", "Note"]
    col_widths = [5, 38, 28, 18, 50, 10, 20, 18, 8, 8]

    for ci, (h, w) in enumerate(zip(headers, col_widths), 1):
        cell = ws.cell(row=1, column=ci, value=h)
        cell.font = hdr_font
        cell.fill = hdr_fill
        cell.alignment = hdr_align
        cell.border = thin_border
        ws.column_dimensions[chr(64 + ci)].width = w

    row = 2
    resolved_count = 0
    for i, field in enumerate(PRIORITY_ORDER, 1):
        r = results.get(field, {})
        val = clean_value(r.get("current_year_value"))
        prev_val = clean_value(r.get("previous_year_value"))
        label = r.get("matched_label", "")
        conf = r.get("confidence", 0)
        strategy = PRIORITY_FIELD_STRATEGY.get(field, "")
        page = r.get("page_number", "")
        note = r.get("note_number", "")

        audit = r.get("audit_trail", {})
        scores = audit.get("scores", {})
        match_type = scores.get("match_type", "")

        is_found = val is not None
        if is_found:
            resolved_count += 1

        vals = [i, field, strategy, val, label, round(conf, 2),
                match_type, prev_val, page, note]
        fill = found_fill if is_found else nf_fill
        for ci, v in enumerate(vals, 1):
            cell = ws.cell(row=row, column=ci, value=v if v is not None else "-")
            cell.font = cell_font
            cell.alignment = cell_align if ci in (4, 6, 8, 9, 10) else label_align
            cell.fill = fill
            cell.border = thin_border
        row += 1

    # Summary row
    row += 1
    ws.cell(row=row, column=1, value="RESOLVED").font = Font(bold=True, size=11)
    ws.cell(row=row, column=2, value=f"{resolved_count} / {len(PRIORITY_ORDER)}").font = Font(bold=True, size=11)
    row += 1
    ws.cell(row=row, column=1, value=f"Total time: {time.time() - t0:.1f}s")

    excel_path = output_dir / f"{pdf_path.stem}_priority_fields.xlsx"
    wb.save(str(excel_path))
    print(f"       Excel saved: {excel_path}")

    print(f"\nDone. {resolved_count}/{len(PRIORITY_ORDER)} priority fields resolved in {time.time()-t0:.1f}s")
    print(f"  JSON trace: {trace_path}")
    print(f"  Excel:      {excel_path}")

if __name__ == "__main__":
    run()
