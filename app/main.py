"""
CMA Extraction API v7.0

Cache strategy:
- Upload a doc → OCR cached immediately on first extraction
- On extract trigger → check AI cache first, skip if hit
- New file uploaded → old AI cache for that doc auto-invalidated
- DELETE /cache/all → wipe everything (OCR + AI)
"""
import logging, os, uuid, threading
from pathlib import Path
from datetime import datetime
from typing import Optional

from dotenv import load_dotenv
from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, Response

from app.cma_fields import CMA_SECTIONS, CMA_FIELDS_FLAT
from app.extractor_ai import extract_cma_fields, clear_ai_cache, clear_all_ai_caches
from app.merger       import merge_documents
from app.pdf_reader   import (
    extract_all_text, get_financial_year,
    clear_all_ocr_caches, clear_ocr_cache_for,
)
from app.storage      import (
    DuplicateDocumentError, delete_document, get_document_path,
    list_all_documents, list_company_documents, store_document,
)
from app.validator    import validate_extraction

load_dotenv()

# Normalize default key placeholder to mock mode
key = os.environ.get("OPENAI_API_KEY", "")
if not key or key == "your-api-key-here" or key.startswith("your-") or key.lower() == "mock":
    os.environ["OPENAI_API_KEY"] = "mock"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
)
logger = logging.getLogger(__name__)

# app = FastAPI(
#     title="CMA Extraction API",
#     description="Upload financial PDFs. AI extracts 67 raw CMA fields across financial years.",
#     version="7.0.0",
# )

app = FastAPI(
    title="CMA Extraction API",
    description="Upload financial PDFs. AI extracts 199 CMA fields across financial years.",
    version="7.0.0",
    docs_url=None,  # disabled so we can serve custom docs with binary response handling
    servers=[
        # {"url": "https://pcredpoc-production.up.railway.app", "description": "Production"},
        {"url": "http://localhost:8000", "description": "Local"},
    ]
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

TEMP_DIR = Path(os.environ.get("TEMP_DIR", "temp"))
TEMP_DIR.mkdir(parents=True, exist_ok=True)

# Injected into FastAPI's Swagger UI HTML to intercept binary file responses
# before Swagger's React renderer touches them (prevents "Could not render" crash).
_RESPONSE_INTERCEPTOR = """
    responseInterceptor: function(response) {
      var ct = ((response.headers && response.headers["content-type"]) || "").toLowerCase();
      var binary = ["spreadsheetml","octet-stream","zip","pdf","msword","excel"];
      var isBin = binary.some(function(t){ return ct.indexOf(t) !== -1; });
      if (isBin) {
        response.text = "\\u2705 Binary file received. Open this URL directly in your browser or use curl to download:\\n" + response.url;
        response.data = response.text;
        response.ok = true;
      }
      return response;
    },
"""

# ── In-memory job store ───────────────────────────────────────────────────────
_jobs: dict = {}
_jobs_lock = threading.Lock()

def _job_get(job_id: str) -> Optional[dict]:
    with _jobs_lock:
        return _jobs.get(job_id)

def _job_set(job_id: str, data: dict):
    with _jobs_lock:
        _jobs[job_id] = data

def _job_update(job_id: str, **kwargs):
    with _jobs_lock:
        if job_id in _jobs:
            _jobs[job_id].update(kwargs)

# ── Pipeline ──────────────────────────────────────────────────────────────────

def _run_pipeline(pdf_path: Path, filename: str, doc_id: str = "", raw: bool = False) -> dict:
    """
    Full pipeline: PDF → text (cached) → FY detection → AI extraction (cached).
    Second call on same doc_id is instant — everything served from cache.
    """
    pages = extract_all_text(pdf_path)
    current_fy, previous_fy = get_financial_year(pdf_path, pages)
    logger.info(f"{filename}: FY={current_fy} prev={previous_fy} pages={len(pages)}")

    extraction = extract_cma_fields(
        pages       = pages,
        source_file = filename,
        doc_id      = doc_id,
        current_fy  = current_fy,
        previous_fy = previous_fy,
    )
    return {
        "current_fy":   current_fy,
        "previous_fy":  previous_fy,
        "extraction":   extraction,
    }

def _save_pipeline_outputs(company_slug: str, merged: dict):
    try:
        import json
        out_dir = Path("outputs")
        out_dir.mkdir(parents=True, exist_ok=True)
        
        # Save JSON
        json_path = out_dir / f"{company_slug}_mapped.json"
        with open(json_path, "w", encoding="utf-8") as f:
            json.dump(merged, f, ensure_ascii=False, indent=2)
        logger.info(f"Saved merged JSON output to: {json_path}")
        
        # Save Excel
        excel_path = out_dir / f"{company_slug}_cma_report.xlsx"
        from app.cma_reporter import generate_cma_excel
        xlsx_bytes = generate_cma_excel(merged)
        with open(excel_path, "wb") as f:
            f.write(xlsx_bytes)
        logger.info(f"Saved Excel report to: {excel_path}")
    except Exception as e:
        logger.error(f"Failed to save pipeline outputs to disk: {e}")

# ── Background extraction worker ──────────────────────────────────────────────

def _extraction_worker(job_id: str, company_slug: str, company_name: str, documents: list, raw: bool = False):
    total = len(documents)
    _job_update(job_id, status="running", total=total, progress=0)

    doc_results = []
    for i, doc in enumerate(documents):
        doc_id   = doc.get("doc_id") or doc.get("id") or "unknown"
        filename = doc.get("filename") or doc.get("name") or "unknown"
        _job_update(job_id, progress=i,
                    message=f"Processing {i+1}/{total}: {filename}")

        path = get_document_path(company_slug, doc_id)
        if path is None:
            doc_results.append({"doc_id": doc_id, "filename": filename,
                "status": "error_file_missing", "current_fy": None,
                "previous_fy": None, "extraction": None})
            continue

        try:
            res = _run_pipeline(path, filename, doc_id=doc_id, raw=raw)
            doc_results.append({
                "doc_id":     doc_id,
                "filename":   filename,
                "status":     "success",
                "current_fy":  res["current_fy"],
                "previous_fy": res["previous_fy"],
                "extraction":  res["extraction"],
            })
            logger.info(f"Job {job_id}: done {filename} ({i+1}/{total})")
        except Exception as exc:
            logger.exception(f"Job {job_id}: failed {filename}")
            doc_results.append({"doc_id": doc_id, "filename": filename,
                "status": f"error: {exc}", "current_fy": None,
                "previous_fy": None, "extraction": None})

    try:
        merged = validate_extraction(merge_documents(company_slug, company_name, doc_results))
        _save_pipeline_outputs(company_slug, merged)
        _job_update(job_id, status="done", progress=total,
                    message="Extraction complete",
                    result=merged,
                    finished_at=datetime.utcnow().isoformat())
        logger.info(f"Job {job_id}: COMPLETE for {company_slug}")
    except Exception as exc:
        logger.exception(f"Job {job_id}: merge failed")
        _job_update(job_id, status="error", error=str(exc))

# ── Helpers ───────────────────────────────────────────────────────────────────

def _require_pdf(file: UploadFile):
    if not file.filename.lower().endswith(".pdf"):
        raise HTTPException(400, "Only PDF files accepted.")

MAX_UPLOAD_BYTES = 100 * 1024 * 1024  # 100 MB

def _read_bytes(file: UploadFile) -> bytes:
    # Bug fix #26: check size before reading to prevent OOM on multi-GB uploads
    if hasattr(file, "size") and file.size is not None and file.size > MAX_UPLOAD_BYTES:
        raise HTTPException(413, f"File too large ({file.size:,} bytes). Maximum allowed: {MAX_UPLOAD_BYTES:,} bytes.")
    data = file.file.read(MAX_UPLOAD_BYTES + 1)
    if len(data) > MAX_UPLOAD_BYTES:
        raise HTTPException(413, f"File exceeds maximum allowed size of {MAX_UPLOAD_BYTES:,} bytes.")
    if not data:
        raise HTTPException(400, "Empty file.")
    return data

# ── System ────────────────────────────────────────────────────────────────────

@app.get("/docs", include_in_schema=False)
def custom_swagger_docs():
    from fastapi.openapi.docs import get_swagger_ui_html
    html = get_swagger_ui_html(
        openapi_url="/openapi.json",
        title="CMA Extraction API",
    ).body.decode()
    # Inject responseInterceptor before the presets array
    html = html.replace("presets: [", _RESPONSE_INTERCEPTOR + "    presets: [", 1)
    return HTMLResponse(content=html)

@app.get("/health", tags=["System"])
def health():
    return {"status": "ok", "version": "7.0.0"}

@app.get("/fields", tags=["System"])
def list_fields():
    return {
        "field_mode": "full_199",
        "total_fields": len(CMA_FIELDS_FLAT),
        "sections": {k: {"label": v["label"], "fields": v["fields"]} for k, v in CMA_SECTIONS.items()},
    }

# ── Documents ─────────────────────────────────────────────────────────────────

@app.post("/documents/upload", status_code=201, tags=["Documents"])
async def upload_document(
    company_name: str = Form(..., min_length=2, max_length=200),
    file: UploadFile = File(...),
):
    """
    Upload a PDF. On duplicate content (same SHA-256), returns 409.
    Clears AI cache for doc_id if re-uploading same filename to force re-extraction.
    """
    _require_pdf(file)
    data = _read_bytes(file)
    try:
        meta = store_document(company_name, file.filename, data)
    except DuplicateDocumentError as e:
        raise HTTPException(409, str(e))
    except Exception as e:
        logger.exception("Storage failed")
        raise HTTPException(500, str(e))

    # Clear any stale AI cache for this doc so new upload triggers fresh extraction
    clear_ai_cache(meta["doc_id"])
    logger.info(f"Uploaded: {meta['company_slug']}/{meta['doc_id']} — {meta['filename']}")

    return JSONResponse(status_code=201, content={
        "message":      "Uploaded successfully.",
        "doc_id":       meta["doc_id"],
        "company_slug": meta["company_slug"],
        "company_name": meta["company_name"],
        "filename":     meta["filename"],
        "size_bytes":   meta["size_bytes"],
        "uploaded_at":  meta["uploaded_at"],
    })

@app.get("/documents", tags=["Documents"])
def get_all_documents():
    return list_all_documents()

@app.get("/documents/{company_slug}", tags=["Documents"])
def get_company_documents(company_slug: str):
    r = list_company_documents(company_slug)
    if r is None:
        raise HTTPException(404, f"Company '{company_slug}' not found.")
    return r

@app.delete("/documents/{company_slug}/{doc_id}", tags=["Documents"])
def remove_document(company_slug: str, doc_id: str):
    """Delete document and its AI cache."""
    if not delete_document(company_slug, doc_id):
        raise HTTPException(404, f"Document '{doc_id}' not found.")
    clear_ai_cache(doc_id)
    return {"message": f"Document '{doc_id}' deleted."}

# ── Cache management ──────────────────────────────────────────────────────────

@app.delete("/cache/all", tags=["Cache"],
            summary="Clear ALL caches (OCR + AI) — forces full re-extraction")
def clear_all_caches():
    """
    Wipes every cached result. Use when:
    - Extraction logic has been updated
    - You want completely fresh results
    - Something looks wrong in outputs
    """
    ai_count  = clear_all_ai_caches()
    ocr_count = clear_all_ocr_caches()
    return {
        "message":       "All caches cleared.",
        "ai_caches_cleared":  ai_count,
        "ocr_caches_cleared": ocr_count,
    }

@app.delete("/cache/ai", tags=["Cache"],
            summary="Clear only AI extraction caches (keeps OCR cache)")
def clear_all_ai():
    count = clear_all_ai_caches()
    return {"message": "AI caches cleared.", "cleared": count}

@app.delete("/cache/ai/{doc_id}", tags=["Cache"],
            summary="Clear AI cache for one document")
def clear_one_ai_cache(doc_id: str):
    cleared = clear_ai_cache(doc_id)
    return {"cleared": cleared, "doc_id": doc_id}

# ── Async extraction (recommended) ───────────────────────────────────────────

@app.post("/extract/trigger/{company_slug}", tags=["Extraction"],
          summary="Trigger background extraction → returns job_id instantly")
def trigger_extraction(company_slug: str, raw: bool = False):
    """
    Starts extraction in a background thread. Returns job_id immediately.
    Cached docs return instantly; only new/changed docs hit OpenAI.

    Poll: GET /extract/status/{job_id}
    Get result: GET /extract/result/{job_id}
    """
    info = list_company_documents(company_slug)
    if info is None:
        raise HTTPException(404, f"Company '{company_slug}' not found.")
    docs = info.get("documents", [])
    if not docs:
        raise HTTPException(404, f"No documents uploaded for '{company_slug}'.")

    # Return existing running job if one exists
    with _jobs_lock:
        for jid, job in _jobs.items():
            if job.get("company_slug") == company_slug and job.get("status") in ("pending", "running"):
                return {"job_id": jid, "status": job["status"], "message": "Job already running"}

    job_id = uuid.uuid4().hex
    _job_set(job_id, {
        "job_id":       job_id,
        "company_slug": company_slug,
        "company_name": info["display_name"],
        "status":       "pending",
        "progress":     0,
        "total":        len(docs),
        "message":      "Starting...",
        "raw":          raw,
        "result":       None,
        "error":        None,
        "started_at":   datetime.utcnow().isoformat(),
        "finished_at":  None,
    })

    t = threading.Thread(
        target=_extraction_worker,
        args=(job_id, company_slug, info["display_name"], docs, raw),
        daemon=True,
    )
    t.start()

    logger.info(f"Started job {job_id} for {company_slug} ({len(docs)} docs) raw={raw}")
    return {
        "job_id": job_id, "status": "pending", "total": len(docs),
        "message": f"Started for {len(docs)} doc(s). Poll /extract/status/{job_id}",
    }


@app.get("/extract/status/{job_id}", tags=["Extraction"])
def get_job_status(job_id: str):
    """Poll every 5 seconds. status: pending | running | done | error"""
    job = _job_get(job_id)
    if job is None:
        raise HTTPException(404, f"Job '{job_id}' not found.")
    total   = job.get("total", 1) or 1
    prog    = job.get("progress", 0)
    return {
        "job_id":       job_id,
        "company_slug": job.get("company_slug"),
        "status":       job.get("status"),
        "progress":     prog,
        "total":        total,
        "percent":      round(prog / total * 100),
        "message":      job.get("message"),
        "started_at":   job.get("started_at"),
        "finished_at":  job.get("finished_at"),
        "error":        job.get("error"),
        "raw":          job.get("raw", True),
    }


@app.get("/extract/result/{job_id}", tags=["Extraction"])
def get_job_result(job_id: str):
    """Get full CMA result. Returns 202 if still running."""
    job = _job_get(job_id)
    if job is None:
        raise HTTPException(404, f"Job '{job_id}' not found.")
    if job.get("status") == "error":
        raise HTTPException(500, f"Extraction failed: {job.get('error')}")
    if job.get("status") in ("pending", "running"):
        total = job.get("total", 1) or 1
        return JSONResponse(status_code=202, content={
            "message": f"Still processing. Check /extract/status/{job_id}",
            "status":  job.get("status"),
            "percent": round(job.get("progress", 0) / total * 100),
        })
    return JSONResponse(content=job["result"])


@app.get("/extract/jobs", tags=["Extraction"])
def list_jobs():
    with _jobs_lock:
        return [
            {"job_id": jid, "company_slug": j.get("company_slug"),
             "status": j.get("status"), "progress": j.get("progress"),
             "total": j.get("total"), "started_at": j.get("started_at"),
             "finished_at": j.get("finished_at")}
            for jid, j in _jobs.items()
        ]

# ── Sync extraction (for cached results — instant) ────────────────────────────

@app.get("/extract/stored/{company_slug}", tags=["Extraction"],
         summary="Sync extract (instant if cached, may timeout on first run)")
def extract_company_sync(company_slug: str, raw: bool = False):
    """
    Synchronous. Use after jobs complete or when all docs are already cached.
    For first-time extraction of many docs, use POST /extract/trigger instead.
    """
    info = list_company_documents(company_slug)
    if info is None:
        raise HTTPException(404, f"Company '{company_slug}' not found.")
    docs = info.get("documents", [])
    if not docs:
        raise HTTPException(404, f"No documents found for '{company_slug}'.")

    doc_results = []
    for doc in docs:
        path = get_document_path(company_slug, doc["doc_id"])
        if path is None:
            doc_results.append({"doc_id": doc["doc_id"], "filename": doc["filename"],
                "status": "error_file_missing", "current_fy": None,
                "previous_fy": None, "extraction": None})
            continue
        try:
            res = _run_pipeline(path, doc["filename"], doc_id=doc["doc_id"], raw=raw)
            doc_results.append({"doc_id": doc["doc_id"], "filename": doc["filename"],
                "status": "success", "current_fy": res["current_fy"],
                "previous_fy": res["previous_fy"], "extraction": res["extraction"]})
        except Exception as exc:
            logger.exception(f"Failed: {doc['filename']}")
            doc_results.append({"doc_id": doc["doc_id"], "filename": doc["filename"],
                "status": f"error: {exc}", "current_fy": None,
                "previous_fy": None, "extraction": None})

    merged = validate_extraction(merge_documents(
        company_slug=company_slug,
        company_name=info["display_name"],
        doc_results=doc_results,
    ))
    _save_pipeline_outputs(company_slug, merged)
    return JSONResponse(content=merged)


@app.get("/extract/stored/{company_slug}/{doc_id}", tags=["Extraction"])
def extract_single_doc(company_slug: str, doc_id: str, raw: bool = False):
    """Extract one stored document. Returns from cache if available."""
    path = get_document_path(company_slug, doc_id)
    if path is None:
        raise HTTPException(404, f"Document '{doc_id}' not found.")
    try:
        res = _run_pipeline(path, path.name, doc_id=doc_id, raw=raw)
        return JSONResponse(content={
            "current_fy":   res["current_fy"],
            "previous_fy":  res["previous_fy"],
            **res["extraction"],
        })
    except Exception as exc:
        logger.exception("Single doc extraction failed")
        raise HTTPException(500, str(exc))
    
from app.cma_reporter import generate_cma_excel


# ── ROUTE 1: sync (your existing workflow) ───────────────────────────────
@app.get(
    "/extract/excel/{company_slug}",
    tags=["Extraction"],
    summary="Download CMA Excel for a company (sync, uses cache)",
    response_class=Response,
    responses={
        200: {
            "description": "CMA Excel file (.xlsx)",
            "content": {
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": {}
            },
        },
        404: {"description": "Company or documents not found"},
        500: {"description": "Excel generation failed"},
    },
)
def download_cma_excel(company_slug: str, raw: bool = False):
    """
    Same as GET /extract/stored/{company_slug} but returns an Excel file
    instead of JSON.  Uses the same OCR + AI cache — instant if already
    extracted before.

    **Your workflow (nothing changes):**
    1. `POST /documents/upload`              — upload PDFs as before
    2. `GET  /extract/stored/{slug}`         — get JSON (unchanged)
    3. `GET  /extract/excel/{slug}`          — **NEW** get Excel download

    You can also skip step 2 and call step 3 directly.
    """
    info = list_company_documents(company_slug)
    if info is None:
        raise HTTPException(404, f"Company '{company_slug}' not found.")
    docs = info.get("documents", [])
    if not docs:
        raise HTTPException(404, f"No documents found for '{company_slug}'.")

    doc_results = []
    for doc in docs:
        path = get_document_path(company_slug, doc["doc_id"])
        if path is None:
            doc_results.append({
                "doc_id": doc["doc_id"], "filename": doc["filename"],
                "status": "error_file_missing",
                "current_fy": None, "previous_fy": None, "extraction": None,
            })
            continue
        try:
            res = _run_pipeline(path, doc["filename"], doc_id=doc["doc_id"], raw=raw)
            doc_results.append({
                "doc_id":      doc["doc_id"],
                "filename":    doc["filename"],
                "status":      "success",
                "current_fy":  res["current_fy"],
                "previous_fy": res["previous_fy"],
                "extraction":  res["extraction"],
            })
        except Exception as exc:
            logger.exception(f"Pipeline failed for {doc['filename']}")
            doc_results.append({
                "doc_id": doc["doc_id"], "filename": doc["filename"],
                "status": f"error: {exc}",
                "current_fy": None, "previous_fy": None, "extraction": None,
            })

    merged = validate_extraction(merge_documents(company_slug, info["display_name"], doc_results))
    _save_pipeline_outputs(company_slug, merged)

    try:
        xlsx_bytes = generate_cma_excel(merged)
    except Exception as exc:
        logger.exception("Excel generation failed")
        raise HTTPException(500, f"Excel generation failed: {exc}")

    suffix = "_CMA.xlsx"
    return Response(
        content=xlsx_bytes,
        media_type=(
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        ),
        headers={
            "Content-Disposition": (
                f'attachment; filename="{company_slug}{suffix}"'
            ),
            "Content-Length": str(len(xlsx_bytes)),
        },
    )


# ── ROUTE 2: async job version ───────────────────────────────────────────
@app.get(
    "/extract/excel/job/{job_id}",
    tags=["Extraction"],
    summary="Download CMA Excel from a completed async job",
    response_class=Response,
    responses={
        200: {
            "description": "CMA Excel file (.xlsx)",
            "content": {
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": {}
            },
        },
        202: {"description": "Job still running — poll /extract/status/{job_id}"},
        404: {"description": "Job not found"},
        500: {"description": "Job failed or Excel generation error"},
    },
)
def download_cma_excel_from_job(job_id: str, raw: Optional[bool] = None):
    """
    Downloads Excel from a completed async extraction job.

    **Async workflow:**
    1. `POST /extract/trigger/{slug}`         — start job, get job_id
    2. `GET  /extract/status/{job_id}`        — poll until `"status": "done"`
    3. `GET  /extract/excel/job/{job_id}`     — download Excel (no reprocessing)
    """
    job = _job_get(job_id)
    if job is None:
        raise HTTPException(404, f"Job '{job_id}' not found.")
    if job.get("status") in ("pending", "running"):
        return JSONResponse(
            status_code=202,
            content={
                "message": f"Job still running ({job.get('status')}). Poll /extract/status/{job_id} first.",
                "status": job.get("status"),
            },
        )
    if job.get("status") == "error":
        raise HTTPException(500, f"Job failed: {job.get('error')}")

    merged = job["result"]
    slug   = job.get("company_slug", "company")
    raw_mode = job.get("raw", True) if raw is None else raw

    try:
        xlsx_bytes = generate_cma_excel(merged)
    except Exception as exc:
        logger.exception("Excel generation failed")
        raise HTTPException(500, f"Excel generation failed: {exc}")

    suffix = "_CMA.xlsx"
    return Response(
        content=xlsx_bytes,
        media_type=(
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        ),
        headers={
            "Content-Disposition": f'attachment; filename="{slug}{suffix}"',
            "Content-Length": str(len(xlsx_bytes)),
        },
    )
