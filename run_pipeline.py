r"""
run_pipeline.py — Full CMA Pipeline (entry point 2)

Runs the complete extraction pipeline:
  OCR → AI extraction → CMA field mapping → merge → JSON + Excel output

Usage:
    python run_pipeline.py -i inputs/CLL\ FY\ 2022-23\ Standalone\ Financials.pdf
    python run_pipeline.py -i inputs/your_file.pdf -o my_outputs
    python run_pipeline.py                          # auto-picks first PDF in inputs/
    python run_pipeline.py --no-mock                 # use real OpenAI (requires API key)
"""

import os, sys, json, time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

from app.pdf_reader import extract_all_text, get_financial_year
from app.extractor_ai import extract_cma_fields, clear_all_ai_caches
from app.merger import merge_documents
from app.cma_reporter import generate_cma_excel


def run():
    import argparse
    parser = argparse.ArgumentParser(description="Full CMA Pipeline")
    parser.add_argument("--input", "-i", type=str, help="Path to input PDF")
    parser.add_argument("--output-dir", "-o", type=str, default="outputs",
                        help="Output directory (default: outputs/)")
    parser.add_argument("--no-mock", action="store_true",
                        help="Use real OpenAI API (requires OPENAI_API_KEY)")
    parser.add_argument("--clear-cache", action="store_true",
                        help="Clear OCR & AI caches before run")
    args = parser.parse_args()

    if args.no_mock:
        key = os.environ.get("OPENAI_API_KEY", "")
        if not key or key == "mock":
            print("Error: --no-mock requires OPENAI_API_KEY to be set in .env")
            sys.exit(1)
        print("LIVE OpenAI mode")
    else:
        os.environ["OPENAI_API_KEY"] = "mock"
        print("MOCK mode (no real AI calls)")

    input_dir = Path("inputs")
    output_dir = Path(args.output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)

    pdf_path = None
    if args.input:
        pdf_path = Path(args.input)
    else:
        pdfs = list(input_dir.glob("*.pdf"))
        if pdfs:
            pdf_path = pdfs[0]
            print(f"Auto-selected: {pdf_path.name}")
        else:
            print("Error: No PDF in inputs/. Use --input.")
            sys.exit(1)

    if not pdf_path.exists():
        print(f"Error: File not found: {pdf_path}")
        sys.exit(1)

    if args.clear_cache:
        clear_all_ai_caches()

    t0 = time.time()

    print(f"[1/3] OCR: {pdf_path.name}")
    pages = extract_all_text(pdf_path)
    print(f"       {len(pages)} pages")

    if not pages:
        print("Error: No text extracted.")
        sys.exit(1)

    current_fy, previous_fy = get_financial_year(pdf_path, pages)
    print(f"[2/3] FY: current={current_fy}, previous={previous_fy}")

    print(f"[3/3] AI extraction + CMA mapping...")
    t_extract = time.time()
    extraction = extract_cma_fields(
        pages=pages,
        source_file=pdf_path.name,
        doc_id=pdf_path.stem,
        current_fy=current_fy,
        previous_fy=previous_fy,
    )
    print(f"       Extraction done in {time.time()-t_extract:.1f}s")

    print("Merging...")
    doc_results = [{
        "doc_id": pdf_path.stem,
        "filename": pdf_path.name,
        "current_fy": current_fy,
        "previous_fy": previous_fy,
        "status": "success",
        "extraction": extraction,
    }]
    merged = merge_documents(
        company_slug=pdf_path.stem.lower().replace(" ", "_"),
        company_name=pdf_path.stem,
        doc_results=doc_results,
    )

    json_path = output_dir / f"{pdf_path.stem}_mapped.json"
    with open(json_path, "w", encoding="utf-8") as f:
        json.dump(merged, f, ensure_ascii=False, indent=2)
    print(f"JSON: {json_path}")

    excel_path = output_dir / f"{pdf_path.stem}_cma_report.xlsx"
    print("Generating CMA Excel...")
    generate_cma_excel(merged, output_path=str(excel_path))
    print(f"Excel: {excel_path}")

    meta = extraction.get("meta", {})
    found = meta.get("fields_found", 0)
    total = meta.get("total_fields", 0)
    print(f"\nDone in {time.time()-t0:.1f}s — {found}/{total} fields ({meta.get('coverage_pct',0)}%)")

if __name__ == "__main__":
    run()
