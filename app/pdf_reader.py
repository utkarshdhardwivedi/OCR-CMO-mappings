"""
PDF text extraction using PaddleOCR layout/table parsing.

The rest of the app expects this module to return:
    [{"page": 1, "text": "..."}]

Confidence, evidence, page numbers, and merge behavior are produced downstream
by extractor_ai.py. This layer only improves the source text/table structure.
"""
import hashlib
import json
import logging
import os
import re
import sys
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger(__name__)

# -----------------------------------------------------------------------
# Stub out `modelscope` before importing paddleocr/paddlex.
# Injecting a lightweight stub into sys.modules before the first
# `import paddleocr` prevents the real modelscope (and torch) from
# ever being imported, eliminating the cuDNN DLL conflict entirely on Windows.
# -----------------------------------------------------------------------
if "modelscope" not in sys.modules:
    import types
    _ms_stub = types.ModuleType("modelscope")
    _ms_stub.snapshot_download = lambda *a, **kw: (_ for _ in ()).throw(
        ImportError("modelscope stubbed out to avoid torch cuDNN conflict")
    )
    _ms_hub_stub = types.ModuleType("modelscope.hub")
    _ms_hub_errors_stub = types.ModuleType("modelscope.hub.errors")
    class _NotExistError(Exception): pass
    class _HTTPError(Exception): pass
    _ms_hub_errors_stub.NotExistError = _NotExistError
    _ms_hub_errors_stub.HTTPError = _HTTPError
    _ms_hub_stub.errors = _ms_hub_errors_stub
    _ms_stub.hub = _ms_hub_stub
    _ms_utils_stub = types.ModuleType("modelscope.utils")
    _ms_torch_utils_stub = types.ModuleType("modelscope.utils.torch_utils")
    _ms_utils_stub.torch_utils = _ms_torch_utils_stub
    _ms_stub.utils = _ms_utils_stub
    sys.modules["modelscope"] = _ms_stub
    sys.modules["modelscope.hub"] = _ms_hub_stub
    sys.modules["modelscope.hub.errors"] = _ms_hub_errors_stub
    sys.modules["modelscope.utils"] = _ms_utils_stub
    sys.modules["modelscope.utils.torch_utils"] = _ms_torch_utils_stub

# Set local paddlex cache home before any paddleocr import
if not os.environ.get("PADDLE_PDX_CACHE_HOME"):
    uploads_root = os.environ.get("UPLOADS_ROOT", "uploads")
    os.environ["PADDLE_PDX_CACHE_HOME"] = str(Path(uploads_root) / ".paddlex_cache")

# Import paddle first so it wins the cuDNN DLL namespace before any other CUDA library
try:
    import paddle
except Exception as _paddle_err:
    logger.warning(f"Could not import paddle on startup: {_paddle_err}")

# -- PaddleOCR module-level import -------------------------------------------
try:
    import paddleocr as _paddleocr_module
except Exception as _paddle_import_err:
    _paddleocr_module = None  # type: ignore
    logger.error(
        f"Failed to import paddleocr at module load: {_paddle_import_err}"
    )


# -- Cache ---------------------------------------------------------------------

OCR_ENGINE_VERSION = "paddleocr_ppstructure_v3"


def _cache_dir() -> Path:
    d = Path(os.environ.get("UPLOADS_ROOT", "uploads")) / ".ocr_cache"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _file_hash(path: Path) -> str:
    h = hashlib.sha256()
    h.update(str(path.stat().st_size).encode())
    # Include engine type in cache signature to avoid collisions
    use_light = os.environ.get("USE_LIGHT_OCR", "false").lower() == "true" or not _paddle_use_gpu()
    engine_name = "paddleocr_light" if use_light else OCR_ENGINE_VERSION
    h.update(engine_name.encode())
    # Bug fix #21: hash the full file — 64KB-only caused collisions on PDFs with
    # identical headers but different financial content.
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()[:32]


def _load_ocr_cache(path: Path) -> Optional[list]:
    try:
        cp = _cache_dir() / f"{_file_hash(path)}.json"
        if cp.exists():
            logger.info(f"OCR cache hit: {path.name}")
            return json.loads(cp.read_text())
    except Exception:
        pass
    return None


def _save_ocr_cache(path: Path, pages: list) -> None:
    try:
        cp = _cache_dir() / f"{_file_hash(path)}.json"
        cp.write_text(json.dumps(pages))
    except Exception as e:
        logger.warning(f"OCR cache save failed: {e}")


def clear_ocr_cache_for(path: Path) -> bool:
    try:
        cp = _cache_dir() / f"{_file_hash(path)}.json"
        if cp.exists():
            cp.unlink()
            return True
    except Exception:
        pass
    return False


def clear_all_ocr_caches() -> int:
    count = 0
    try:
        for f in _cache_dir().glob("*.json"):
            f.unlink()
            count += 1
    except Exception as e:
        logger.warning(f"OCR cache clear failed: {e}")
    return count


# -- PaddleOCR PPStructure OCR -------------------------------------------------

_table_engine = None
_table_engine_api = ""


def _paddle_cache_home() -> Path:
    """
    PaddleX defaults to ~/.paddlex. In restricted/containerized runtimes that can
    be unwritable, so set a local cache before importing paddleocr.
    """
    cache_home = Path(
        os.environ.get("PADDLE_PDX_CACHE_HOME")
        or (Path(os.environ.get("UPLOADS_ROOT", "uploads")) / ".paddlex_cache")
    )
    cache_home.mkdir(parents=True, exist_ok=True)
    os.environ.setdefault("PADDLE_PDX_CACHE_HOME", str(cache_home))
    return cache_home


def _paddle_use_gpu() -> bool:
    try:
        import paddle
        # Updated for PaddlePaddle 3.x API compatibility
        return bool(paddle.is_compiled_with_cuda() and paddle.device.device_count() > 0)
    except Exception as e:
        logger.warning(f"Unable to check Paddle CUDA support; using CPU. Error: {e}")
        return False


def _get_table_engine():
    global _table_engine, _table_engine_api
    if _table_engine is None:
        try:
            paddleocr = _paddleocr_module
            if paddleocr is None:
                raise ImportError("paddleocr module failed to load at module init")

            use_gpu = _paddle_use_gpu()
            logger.info(f"Initializing PaddleOCR structure engine. GPU support: {use_gpu}")

            if hasattr(paddleocr, "PPStructure"):
                engine_obj = paddleocr.PPStructure(
                    use_gpu=use_gpu,
                    lang="en",
                    show_log=False,
                )
                # Newer paddleocr wraps PPStructure with a paddlex pipeline
                # that exposes predict(); treat it identically to PPStructureV3.
                if hasattr(engine_obj, "predict"):
                    _table_engine_api = "ppstructure_v3"
                else:
                    _table_engine_api = "ppstructure"
                _table_engine = engine_obj
            elif hasattr(paddleocr, "PPStructureV3"):
                _table_engine_api = "ppstructure_v3"
                _table_engine = paddleocr.PPStructureV3(
                    device="gpu" if use_gpu else "cpu",
                    enable_mkldnn=False,
                    lang="en",
                    use_table_recognition=True,
                    use_doc_orientation_classify=False,
                    use_doc_unwarping=False,
                    use_textline_orientation=True,
                    format_block_content=True,
                )
            else:
                raise ImportError("Neither PPStructure nor PPStructureV3 is available in paddleocr")
        except ImportError as e:
            logger.error(f"Failed to initialize PaddleOCR structure engine: {e}")
            raise
    return _table_engine


_light_ocr_engine = None


def _get_light_ocr_engine():
    global _light_ocr_engine
    if _light_ocr_engine is None:
        try:
            paddleocr = _paddleocr_module
            if paddleocr is None:
                raise ImportError("paddleocr module failed to load at module init")
            if not hasattr(paddleocr, "PaddleOCR"):
                raise ImportError("PaddleOCR class not found in paddleocr module")

            use_gpu = _paddle_use_gpu()
            logger.info(f"Initializing lighter PaddleOCR engine. GPU support: {use_gpu}")
            _light_ocr_engine = paddleocr.PaddleOCR(
                device="gpu" if use_gpu else "cpu",
                enable_mkldnn=False,
                lang="en",
                use_doc_orientation_classify=False,
                use_doc_unwarping=False,
                use_textline_orientation=False,
            )
        except ImportError as e:
            logger.error(f"Failed to initialize lighter PaddleOCR engine: {e}")
            raise
    return _light_ocr_engine


class HTMLTableToPipeParser(HTMLParser):
    """Parse Paddle table HTML into pipe-delimited text."""

    def __init__(self):
        super().__init__()
        self.rows = []
        self.current_row = []
        self.current_cell = []
        self.in_cell = False

    def handle_starttag(self, tag, attrs):
        if tag in ("td", "th"):
            self.in_cell = True
            self.current_cell = []
        elif tag == "tr":
            self.current_row = []

    def handle_endtag(self, tag):
        if tag in ("td", "th"):
            self.in_cell = False
            cell_text = "".join(self.current_cell).strip().replace("\n", " ")
            self.current_row.append(cell_text)
        elif tag == "tr" and self.current_row:
            self.rows.append(self.current_row)

    def handle_data(self, data):
        if self.in_cell:
            self.current_cell.append(data)


def html_table_to_pipe_delimited(html_str: str) -> str:
    parser = HTMLTableToPipeParser()
    try:
        parser.feed(html_str)
        return "\n".join(" | ".join(r) for r in parser.rows)
    except Exception as e:
        logger.warning(f"Error parsing HTML table: {e}")
        return ""


def _bbox_from_region(region: Any) -> list[int]:
    if not isinstance(region, dict):
        return [0, 0, 0, 0]
    bbox = (
        region.get("bbox")
        or region.get("box")
        or region.get("coordinate")
        or region.get("layout_bbox")
        or [0, 0, 0, 0]
    )
    try:
        if len(bbox) == 4 and all(isinstance(v, (int, float)) for v in bbox):
            return [int(v) for v in bbox]
        if bbox and isinstance(bbox[0], (list, tuple)):
            xs = [p[0] for p in bbox if len(p) >= 2]
            ys = [p[1] for p in bbox if len(p) >= 2]
            if xs and ys:
                return [int(min(xs)), int(min(ys)), int(max(xs)), int(max(ys))]
    except Exception:
        pass
    return [0, 0, 0, 0]


def sort_regions(regions: list[dict]) -> list[dict]:
    """Sort detected layout regions top-to-bottom, then left-to-right."""

    def sort_key(r):
        bbox = _bbox_from_region(r)
        return (bbox[1] // 15, bbox[0])

    return sorted(regions, key=sort_key)


def _render_pdf_pages(pdf_path: Path, dpi: int = 200) -> list[Any]:
    """Render PDF pages as PIL images, preferring pdf2image and falling back to pypdfium2."""
    logger.info(f"Converting PDF {pdf_path.name} to images...")
    try:
        from pdf2image import convert_from_path  # type: ignore[import-not-found]

        images = convert_from_path(pdf_path, dpi=dpi)
        logger.info(f"Rendered {len(images)} pages with pdf2image")
        return images
    except ImportError:
        logger.info("pdf2image not installed; using pypdfium2 renderer")
    except Exception as e:
        logger.warning(f"pdf2image rendering failed; trying pypdfium2. Error: {e}")

    try:
        import pypdfium2 as pdfium

        doc = pdfium.PdfDocument(str(pdf_path))
        scale = dpi / 72
        images = []
        for page in doc:
            bitmap = page.render(scale=scale)
            images.append(bitmap.to_pil())
        logger.info(f"Rendered {len(images)} pages with pypdfium2")
        return images
    except Exception as e:
        logger.exception(f"Failed to render PDF pages: {e}")
        raise RuntimeError(f"Failed to render PDF pages: {e}")


def _run_structure_engine(img_bgr: Any) -> list[Any]:
    engine = _get_table_engine()
    # Always prefer predict() — both PPStructureV3 and newer PPStructure
    # (which wraps paddlex pipelines) expose it and return LayoutParsingResultV2.
    # The legacy callable path engine(img) returns a different shallow format.
    if hasattr(engine, "predict"):
        return list(engine.predict(img_bgr))
    return engine(img_bgr)


def _text_from_ocr_res(res: Any) -> str:
    """Extract text from common Paddle OCR/list result shapes."""
    if not res:
        return ""
    if isinstance(res, str):
        return res.strip()
    if isinstance(res, dict):
        for key in ("rec_text", "text", "content"):
            val = res.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
        if isinstance(res.get("rec_texts"), list):
            return "\n".join(str(x) for x in res["rec_texts"] if str(x).strip())
        return ""
    if isinstance(res, (list, tuple)):
        if len(res) >= 2 and isinstance(res[1], (list, tuple)):
            pieces = []
            for item in res[1]:
                if isinstance(item, str):
                    pieces.append(item)
                elif isinstance(item, (list, tuple)) and item:
                    pieces.append(str(item[0]))
            if pieces:
                return "\n".join(p for p in pieces if p.strip())
        pieces = [_text_from_ocr_res(item) for item in res]
        return "\n".join(p for p in pieces if p)
    return ""


def _markdown_from_result(result: Any) -> str:
    try:
        markdown = getattr(result, "markdown", None)
        if isinstance(markdown, dict):
            return str(markdown.get("markdown_texts") or markdown.get("text") or "").strip()
        if isinstance(markdown, str):
            return markdown.strip()
        if isinstance(result, dict):
            markdown = result.get("markdown")
            if isinstance(markdown, dict):
                return str(markdown.get("markdown_texts") or markdown.get("text") or "").strip()
            if isinstance(markdown, str):
                return markdown.strip()
    except Exception as e:
        logger.debug(f"Could not read Paddle markdown result: {e}")
    return ""


def _table_text_from_region(region: dict) -> str:
    res = region.get("res", {})
    html = ""
    if isinstance(res, dict):
        html = res.get("html") or res.get("pred_html") or ""
    html = html or region.get("html") or region.get("pred_html") or ""
    if isinstance(html, dict):
        html = html.get("pred") or html.get("html") or ""
    if html:
        table_text = html_table_to_pipe_delimited(str(html))
        if table_text:
            return f"=== TABLE ===\n{table_text}\n=== END TABLE ==="
    return _text_from_ocr_res(res or region.get("content"))


def _to_region_dict(x: Any) -> Optional[dict]:
    """Convert a region item (LayoutBlock, dict, or dict-like) to a plain dict."""
    if isinstance(x, dict):
        return x
    # paddlex LayoutBlock has a to_dict() method
    if hasattr(x, "to_dict"):
        try:
            return x.to_dict()
        except Exception:
            pass
    # Dict-like objects that support .get() and iteration
    try:
        return dict(x)
    except Exception:
        pass
    return None


def _regions_from_result(result: Any) -> list[dict]:
    # Try dict-like access (LayoutParsingResultV2 supports this)
    getter = result.get if hasattr(result, "get") else None
    if getter:
        for key in ("parsing_res_list", "layout_parsing_res", "blocks", "regions"):
            val = getter(key)
            if isinstance(val, list) and val:
                converted = [_to_region_dict(x) for x in val]
                converted = [d for d in converted if d is not None]
                if converted:
                    return converted
        res_val = getter("res")
        if isinstance(res_val, list) and res_val:
            converted = [_to_region_dict(x) for x in res_val]
            return [d for d in converted if d is not None]
    if isinstance(result, list):
        # Flat list of region dicts or LayoutBlock objects
        converted = [_to_region_dict(x) for x in result]
        converted = [d for d in converted if d is not None]
        if converted:
            return converted
    return []


def _text_from_structure_result(result: Any) -> str:
    markdown = _markdown_from_result(result)
    if markdown:
        return markdown

    regions = _regions_from_result(result)
    if not regions:
        return _text_from_ocr_res(result)

    parts = []
    for region in sort_regions(regions):
        label = str(
            region.get("type") or region.get("label") or region.get("block_label") or ""
        ).lower()
        if "table" in label:
            text = _table_text_from_region(region)
        else:
            text = (
                str(region.get("content") or "").strip()
                or _text_from_ocr_res(region.get("res"))
                or _text_from_ocr_res(region.get("ocr_res"))
            )
        if text:
            parts.append(text)
    return "\n\n".join(parts).strip()


def _ocr_pages_ppstructure(pdf_path: Path) -> list[dict]:
    """Convert PDF to images and run PaddleOCR PPStructure on all pages."""
    import cv2
    import numpy as np

    images = _render_pdf_pages(pdf_path, dpi=200)
    pages = []
    for i, img in enumerate(images, 1):
        try:
            logger.info(f"Running PPStructure on page {i}/{len(images)}...")
            img_np = np.array(img)
            img_bgr = cv2.cvtColor(img_np, cv2.COLOR_RGB2BGR)
            result_list = _run_structure_engine(img_bgr)
            # engine.predict() returns a list with one LayoutParsingResultV2 per image.
            # Pass the first element so _text_from_structure_result can access
            # .markdown and .parsing_res_list directly on the result object.
            page_result = result_list[0] if result_list else {}
            combined_text = _text_from_structure_result(page_result)
            pages.append({"page": i, "text": combined_text})
            logger.info(f"Page {i} OCR complete: {len(combined_text)} chars")
        except Exception as e:
            logger.exception(f"Error running PPStructure on page {i}: {e}")
            pages.append({"page": i, "text": ""})
    return pages


def _ocr_pages_light(pdf_path: Path) -> list[dict]:
    """Convert PDF to images and run lighter PaddleOCR on all pages."""
    import cv2
    import numpy as np

    images = _render_pdf_pages(pdf_path, dpi=150)
    pages = []
    ocr_engine = _get_light_ocr_engine()
    for i, img in enumerate(images, 1):
        try:
            logger.info(f"Running light PaddleOCR on page {i}/{len(images)}...")
            img_np = np.array(img)
            img_bgr = cv2.cvtColor(img_np, cv2.COLOR_RGB2BGR)
            res = ocr_engine.predict(img_bgr)
            combined_text = ""
            if res and len(res) > 0:
                combined_text = "\n".join(res[0].get("rec_texts", []))
            pages.append({"page": i, "text": combined_text})
            logger.info(f"Page {i} light OCR complete: {len(combined_text)} chars")
        except Exception as e:
            logger.exception(f"Error running light PaddleOCR on page {i}: {e}")
            pages.append({"page": i, "text": ""})
    return pages


def _extract_text_direct(pdf_path: Path) -> list[dict]:
    """Extract text directly from digital PDF using pypdfium2 (no OCR needed)."""
    import pypdfium2 as pdfium

    doc = pdfium.PdfDocument(str(pdf_path))
    pages = []
    for i in range(len(doc)):
        page = doc[i]
        tp = page.get_textpage()
        text = tp.get_text_range()
        pages.append({"page": i + 1, "text": text or ""})
        logger.info(f"Direct text page {i+1}: {len(text or '')} chars")
    return pages


def _ocr_pages_easyocr(pdf_path: Path) -> list[dict]:
    """Convert PDF to images and run EasyOCR on all pages."""
    import cv2
    import numpy as np
    import easyocr

    reader = easyocr.Reader(["en"], gpu=False)
    images = _render_pdf_pages(pdf_path, dpi=150)
    pages = []
    for i, img in enumerate(images, 1):
        try:
            logger.info(f"Running EasyOCR on page {i}/{len(images)}...")
            img_np = np.array(img)
            img_bgr = cv2.cvtColor(img_np, cv2.COLOR_RGB2BGR)
            results = reader.readtext(img_bgr)
            combined_text = "\n".join(text for _, text, _ in results)
            pages.append({"page": i, "text": combined_text})
            logger.info(f"Page {i} EasyOCR complete: {len(combined_text)} chars")
        except Exception as e:
            logger.exception(f"Error running EasyOCR on page {i}: {e}")
            pages.append({"page": i, "text": ""})
    return pages


def extract_all_text(pdf_path: Path) -> list[dict]:
    """
    Extract text from all PDF pages.
    Uses PaddleOCR when available, falls back to pypdfium2 direct extraction
    for digital PDFs, then EasyOCR for scanned PDFs.
    Caches result to disk so repeat calls are fast.
    """
    pdf_path = Path(pdf_path)
    cached = _load_ocr_cache(pdf_path)
    if cached:
        return cached

    # If PaddleOCR is not available, fall back to direct text + EasyOCR
    if _paddleocr_module is None:
        # First try fast direct text extraction for digital PDFs
        logger.info("PaddleOCR unavailable; trying direct pypdfium2 text extraction")
        pages = _extract_text_direct(pdf_path)
        useful = [p for p in pages if len(p["text"].strip()) > 10]

        if not useful:
            # Scanned PDF — use EasyOCR instead
            logger.info("Direct extraction yielded no text; falling back to EasyOCR")
            pages = _ocr_pages_easyocr(pdf_path)
            engine_name = "easyocr"
        else:
            pages = useful
            engine_name = "pypdfium2_direct"
    else:
        # Check environment variable for lighter OCR or CPU fallback
        use_light = os.environ.get("USE_LIGHT_OCR", "false").lower() == "true"
        # Auto-fallback to light OCR on CPU if not specified otherwise
        if not use_light and not _paddle_use_gpu():
            logger.info("Auto-fallback to lighter PaddleOCR because CUDA is not available on this CPU environment.")
            use_light = True

        if use_light:
            pages = _ocr_pages_light(pdf_path)
            engine_name = "lighter PaddleOCR"
        else:
            pages = _ocr_pages_ppstructure(pdf_path)
            engine_name = "PPStructure"

    result = [
        {"page": p["page"], "text": p["text"]}
        for p in pages
        if len(p["text"].strip()) > 10
    ]

    _save_ocr_cache(pdf_path, result)
    logger.info(f"{pdf_path.name}: extracted {len(result)} pages using {engine_name}")
    return result


# -- Financial page scoring (used only by sync route, not main pipeline) --------

FINANCIAL_KEYWORDS = [
    "balance sheet", "profit and loss", "profit & loss", "statement of profit",
    "income statement", "cash flow statement", "revenue from operations",
    "shareholders fund", "share capital", "reserves and surplus",
    "total assets", "total liabilities", "fixed assets", "current assets",
    "current liabilities", "long term borrowings", "short term borrowings",
    "trade payables", "trade receivables", "depreciation",
    "profit before tax", "profit after tax", "net profit", "gross profit",
    "earnings per share", "ebitda", "pbdit",
    "lakhs", "crores", "rs.", "inr",
    "march 31", "march 2", "31st march",
    "note no", "schedule", "particulars",
]

NON_FINANCIAL_KEYWORDS = [
    "director's report", "directors report", "auditor's report", "auditors report",
    "corporate governance", "management discussion", "notice of",
    "chairman", "board of directors", "annual general meeting",
    "csr report", "secretarial audit", "nomination committee",
]


def _score_page(text: str) -> int:
    """Score a page for financial content relevance (0-100)."""
    t = text.lower()
    score = 0
    for kw in FINANCIAL_KEYWORDS:
        if kw in t:
            score += 8
    for kw in NON_FINANCIAL_KEYWORDS:
        if kw in t:
            score -= 15
    nums = re.findall(r"\b\d{1,3}(?:,\d{3})*(?:\.\d+)?\b", text)
    if len(nums) > 20:
        score += 15
    elif len(nums) > 10:
        score += 8
    return max(0, min(100, score))


def filter_financial_pages(pages: list[dict], min_score: int = 3) -> list[dict]:
    """
    Very lenient filter, only removing truly blank/cover pages.
    min_score=3 keeps Notes to Accounts continuation pages which score low on
    keywords but contain critical CMA field data.
    """
    scored = [{**p, "_score": _score_page(p["text"])} for p in pages]
    filtered = [p for p in scored if p["_score"] >= min_score]

    if not filtered:
        filtered = [p for p in pages if len(p.get("text", "")) > 20]

    filtered = sorted(filtered, key=lambda x: x["page"])
    logger.info(f"Page filter: {len(pages)} -> {len(filtered)} kept (min_score={min_score})")
    return filtered


# -- Financial year detection --------------------------------------------------

def detect_fy(pages: list[dict], filename: str = "") -> tuple[str, str]:
    """
    Detect (current_fy, previous_fy) from document text, then filename fallback.
    Indian financials: "Year ended March 31, 2024" means FY 2023-24.
    All returned strings are normalized to canonical "YYYY-YY" form via
    merger._canonical_fy() so downstream keys are always consistent.
    """
    from app.merger import _canonical_fy
    patterns = [
        r"year\s+ended\s+(?:march|mar)[\s,]+31[,\s]+(\d{4})",
        r"march\s+31[,\s]+(\d{4})",
        r"31\s*(?:st|nd|rd|th)?\s*(?:march|mar)[,\s]+(\d{4})",
        r"as\s+at\s+(?:march|mar)[\s,]+31[,\s]+(\d{4})",
        r"for\s+the\s+year\s+ended.*?(\d{4})",
        r"year\s+ended.*?31.*?(\d{4})",
    ]
    years_found = []
    for p in pages:
        t = p["text"].lower()
        for pat in patterns:
            for m in re.finditer(pat, t):
                yr = int(m.group(1))
                if 2010 <= yr <= 2035:
                    years_found.append(yr)

    if years_found:
        from collections import Counter

        yr = Counter(years_found).most_common(1)[0][0]
        current = f"{yr - 1}-{str(yr)[-2:]}"
        previous = f"{yr - 2}-{str(yr - 1)[-2:]}"
        logger.info(f"FY detected from text: {current} / {previous}")
        return _canonical_fy(current), _canonical_fy(previous)

    m = re.search(r"(?:fy|ay)[_\s-]?(\d{4})[_\-](\d{2,4})", filename, re.I)
    if m:
        start = int(m.group(1))
        end_str = m.group(2)
        end = int(end_str) if len(end_str) == 4 else start + 1
        current = f"{start}-{str(end)[-2:]}"
        previous = f"{start - 1}-{str(start)[-2:]}"
        logger.info(f"FY from filename: {current}")
        return _canonical_fy(current), _canonical_fy(previous)

    m = re.search(r"(\d{4})[_\-](\d{2})\b", filename)
    if m:
        start = int(m.group(1))
        current = f"{start}-{m.group(2)}"
        previous = f"{start - 1}-{str(start)[-2:]}"
        return _canonical_fy(current), _canonical_fy(previous)

    m = re.search(r"\b(20\d{2})\b", filename)
    if m:
        yr = int(m.group(1))
        return _canonical_fy(f"{yr - 1}-{str(yr)[-2:]}"), _canonical_fy(f"{yr - 2}-{str(yr - 1)[-2:]}")

    return "unknown", "unknown"


def get_financial_year(pdf_path: Path, pages: list[dict]) -> tuple[str, str]:
    return detect_fy(pages, pdf_path.name)
