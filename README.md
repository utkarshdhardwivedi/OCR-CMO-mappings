# CMA Financial Statement Extractor

Extracts 199+ CMA (Credit Monitoring Arrangement) fields from scanned financial statement PDFs using OCR + AI extraction + priority field mapping.

## Quick Start

```bash
# 1. Setup
pip install -r requirements.txt
cp .env.example .env    # add your OPENAI_API_KEY

# 2. Two entry points:

# Entry point 1 — Priority fields only (28 priority CMA fields → Excel)
python run_priority.py -i inputs/your_financials.pdf

# Entry point 2 — Full pipeline (all 199+ CMA fields → JSON + Excel)
python run_pipeline.py -i inputs/your_financials.pdf
```

## Entry Points

### `run_priority.py` — Priority Field Mapper

Extracts only the 28 priority CMA fields using dedicated parsers (bypasses generic TF-IDF matching). Outputs:
- `outputs/priority_field_trace.json` — per-field match debug trace
- `outputs/<pdf>_priority_fields.xlsx` — single-sheet Excel with match details

```bash
python run_priority.py                          # auto-pick PDF in inputs/
python run_priority.py -i path/to/file.pdf      # specific file
python run_priority.py -i file.pdf -o my_out    # custom output dir
```

### `run_pipeline.py` — Full CMA Pipeline

Runs the complete pipeline: OCR → AI extraction → CMA field mapping → merge → report. Outputs:
- `outputs/<pdf>_mapped.json` — full extraction result
- `outputs/<pdf>_cma_report.xlsx` — formatted CMA Excel

```bash
python run_pipeline.py                          # auto-pick PDF
python run_pipeline.py -i path/to/file.pdf      # specific file
python run_pipeline.py --no-mock                # real OpenAI (requires .env key)
python run_pipeline.py --clear-cache            # force re-OCR + re-extraction
```

> **Note:** `--no-mock` requires a valid `OPENAI_API_KEY`. Without it, mock data is returned.

## OCR: Scanned PDF Support

All PDFs (including scanned/image-based) are handled via **PaddleOCR** (light engine). The first run on a PDF takes 1-3 minutes per page on CPU. Results are cached automatically so subsequent runs are instant.

```bash
# Force light OCR (faster, CPU-friendly)
export USE_LIGHT_OCR=true
# Or: set USE_LIGHT_OCR=true in .env
```

## Project Structure

```
├── run_priority.py          # Entry point 1: priority field extraction
├── run_pipeline.py          # Entry point 2: full CMA pipeline
├── pytest.ini               # Pytest configuration (tests/)
├── requirements.txt
├── .env.example
├── app/
│   ├── priority_mapper.py   # 28 priority field parsers (6 specialized parsers)
│   ├── cma_mapper.py        # Generic TF-IDF mapper (fallback after priority mapper)
│   ├── cma_reporter.py      # CMA Excel report generator
│   ├── cma_fields.py        # Field definitions (199+ fields)
│   ├── extractor_ai.py      # AI extraction pipeline (OpenAI)
│   ├── ocr_normalizer.py    # OCR output → structured candidates
│   ├── pdf_reader.py        # PaddleOCR PDF text extraction
│   ├── merger.py            # Multi-document year-wise merger
│   ├── main.py              # FastAPI server (optional)
│   ├── storage.py           # Document storage
│   └── validator.py         # Extraction validation
├── config/
│   ├── cma_aliases.json     # Field alias definitions
│   └── settings.json        # Pipeline settings
├── inputs/                  # Place PDFs here
├── outputs/                 # Generated reports
├── tests/                   # Test suite
├── uploads/                 # Runtime cache (OCR models, results)
└── excluded_files/          # Non-contributing/scratch files (ignored)
```

## Priority Fields (28)

| # | Field | Parser | Source Section |
|---|-------|--------|---------------|
| 1 | Capital | equity | Balance Sheet > Shareholders' Funds |
| 2 | Share Premium | equity | Balance Sheet > Shareholders' Funds |
| 3 | Net Worth | equity | Balance Sheet > Net Worth |
| 4 | Term Loan from Bank | borrowing | Balance Sheet > Non-Current Liabilities |
| 5 | Unsecured Loans from Directors | borrowing | Balance Sheet > Non-Current Liabilities |
| 6 | Other term Liabilities | borrowing | Balance Sheet > Non-Current Liabilities |
| 7 | Short Term loans from Applicant Bank | borrowing | Balance Sheet > Current Liabilities |
| 8 | Short Term loans From Other banks | borrowing | Balance Sheet > Current Liabilities |
| 9 | Other Statutory Liabilities | borrowing | Balance Sheet > Current Liabilities |
| 10 | Cash & Bank Balances | current_asset | Balance Sheet > Current Assets |
| 11 | Fixed Deposits with Banks | current_asset | Balance Sheet > Current Assets |
| 12 | Deferred receivables | current_asset | Balance Sheet > Current Assets |
| 13 | Advances to Suppliers | current_asset | Balance Sheet > Current Assets |
| 14 | Gross Block | fixed_asset | Balance Sheet > Non-Current Assets |
| 15 | Capital expenditure in work-in-process | fixed_asset | Balance Sheet > Non-Current Assets |
| 16 | Investment in Others | non_current_asset | Balance Sheet > Non-Current Assets |
| 17 | Security Deposits | non_current_asset | Balance Sheet > Non-Current Assets |
| 18 | Deferred Tax Asset | non_current_asset | Balance Sheet > Non-Current Assets |
| 19 | Advance Tax/TDS | non_current_asset | Balance Sheet > Non-Current Assets |
| 20 | Domestic Sale | operating_statement | P&L > Revenue |
| 21 | Freight & Handling Expenses | operating_statement | P&L > Expenses |
| 22 | Vehicle Running Expenses | operating_statement | P&L > Expenses |
| 23 | Insurance | operating_statement | P&L > Expenses |
| 24 | Selling Expenses | operating_statement | P&L > Expenses |
| 25 | Administrative Expenses | operating_statement | P&L > Expenses |
| 26 | Other interests | operating_statement | P&L > Finance Cost |
| 27 | Interest/Dividend/Royalties | operating_statement | P&L > Other Income |
| 28 | Other Income | operating_statement | P&L > Other Income |

## How the Priority Mapper Works

1. **Route to parser** — each field is assigned to 1 of 6 specialized parsers based on its financial statement section
2. **Section filter** — candidates are filtered by section keywords (e.g., "profit", "loss", "revenue" for P&L)
3. **Anti-alias rejection** — candidates matching known confusing aliases are skipped
4. **Label matching** — candidate label is checked against: exact → alias exact → alias substring → token overlap (no TF-IDF, no embeddings)
5. **Hard rejection** — TOTAL rows, section headers, NOTE_HEADER, YEAR_HEADER, PAGE_ARTIFACT, NARRATIVE_DISCLOSURE are always rejected
6. **Fallback** — fields not resolved by priority mapper (confidence < 0.7) fall through to the generic TF-IDF mapper
