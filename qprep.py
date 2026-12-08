#!/usr/bin/env python3
"""qprep - preprocess a Konkur exam PDF into a structured, reusable question store.

Pipeline (one pre-pass per PDF, so later question selection is instant):
  1. Render every page to a downscaled JPEG.
  2. Send each page to a vision model (default glm-5.3-flash on avalai) and ask
     for a strict JSON description: for every question on the page -> number,
     statement text, options, whether it has a figure, and normalized bounding
     boxes for the figure and the whole question.
  3. Crop the figure and the question region from the page image and save them.
  4. Persist everything under the store directory:

       prep/
         index.json                 # summary of all processed PDFs
         <slug>/
           meta.json                # source, pages, questions (the store)
           pages/page-0004.jpg
           questions/q004_p04.jpg
           figures/q004_p04.jpg
           raw/page-0004.json       # raw model reply, for debugging

Nothing is recomputed on later runs: selecting questions just reads meta.json.

Usage:
  qprep.py process EXAM.pdf [-o prep] [--model glm-5.3-flash] [--dpi 150] [--force]
  qprep.py list [-o prep]
  qprep.py show <slug> [-o prep]
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import re
import shutil
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

DEFAULT_MODEL = os.environ.get("QPREP_MODEL", "glm-5.3-flash")
DEFAULT_STORE = Path(os.environ.get("QPREP_STORE", "prep"))
DEFAULT_DPI = 150
MAX_IMAGE_DIM = 1600
REQUEST_TIMEOUT = int(os.environ.get("QPREP_TIMEOUT", "300"))
MAX_ATTEMPTS = int(os.environ.get("QPREP_ATTEMPTS", "2"))
DEFAULT_CONCURRENCY = int(os.environ.get("QPREP_CONCURRENCY", "4"))
API_TXT = Path.home() / "api.txt"

TAG_SUBJECTS = [
    "ریاضی", "حسابان", "هندسه", "آمار و احتمال", "فیزیک", "شیمی",
    "زیست‌شناسی", "ادبیات فارسی", "عربی", "زبان انگلیسی", "دین و زندگی",
    "زمین‌شناسی", "اقتصاد", "تاریخ", "جغرافیا", "فلسفه", "منطق", "روان‌شناسی",
]
DIFFICULTY_LEVELS = ["easy", "medium", "hard", "very_hard"]
DIFFICULTY_LABELS = {
    "آسان": "easy", "easy": "easy",
    "متوسط": "medium", "medium": "medium",
    "سخت": "hard", "hard": "hard",
    "خیلی سخت": "very_hard", "very_hard": "very_hard", "very hard": "very_hard",
}
LOCAL_API_TXT = Path(__file__).resolve().parent / "api.txt"  # e.g. next to start.bat
AVALAI_BASE_URL = "https://api.avalai.ir/v1"

# ---------------------------------------------------------------------------
# avalai / vision-model client
# ---------------------------------------------------------------------------


class QPrepError(RuntimeError):
    pass


def _read_api_txt() -> str:
    """Content of the first existing api.txt: next to the sources, then home."""
    for path in (LOCAL_API_TXT, API_TXT):
        try:
            if path.is_file():
                return path.read_text(encoding="utf-8")
        except OSError:
            continue
    return ""


def _avalai_block(content: str) -> str:
    """Return only the text of the avalai provider block in ~/api.txt.

    The file may contain other providers (e.g. a nested `zai` block). This must
    never leak into the config used for extraction.
    """
    if "provider:" not in content:
        return ""
    tail = content.split("provider:", 1)[1]
    # avalai is the first provider block; cut at the next provider
    return tail.split("provider:", 1)[0]


def load_avalai_config() -> tuple[str | None, str | None]:
    """Parse api.txt (next to the sources first, then ~/api.txt) and return
    (api_key, base_url) for the avalai provider.

    Takes the FIRST apikey/baseURL of the avalai block (nested blocks such as
    `zai` must not override them) and refuses to return a non-avalai base.
    """
    content = _read_api_txt()
    if not content:
        return None, None
    block = _avalai_block(content)
    api_key = base = None
    for line in block.splitlines():
        if api_key is None:
            m = re.search(r'apikey"?\s*[:=]\s*"?([^"\s]+)"?', line, re.I)
            if m:
                api_key = m.group(1)
        if base is None:
            m = re.search(r'baseURL"?\s*[:=]\s*"?([^"\s]+)"?', line, re.I)
            if m:
                base = m.group(1).rstrip("/")
    # hard guard: never fall through to another provider (e.g. z.ai)
    if base and "avalai" not in base:
        base = None
    return api_key, base


def list_vlm_models() -> list[str]:
    """Return vision-model ids listed under VLM_Models of the avalai block."""
    content = _read_api_txt()
    if not content:
        return []
    m = re.search(r'"?VLM_Models"?\s*:\s*\{(.*)', _avalai_block(content), re.S)
    if not m:
        return []
    block = m.group(1)
    nxt = re.search(r'\n\s*"[A-Za-z_]+"\s*:\s*\{', block)
    if nxt:
        block = block[:nxt.start()]
    return re.findall(r'"([^"]+)"\s*:\s*\{', block)


def _api_key_base() -> tuple[str, str]:
    file_key, file_base = load_avalai_config()
    api_key = os.environ.get("OPENAI_API_KEY") or file_key
    base = (os.environ.get("OPENAI_BASE_URL") or file_base or AVALAI_BASE_URL).rstrip("/")
    if "avalai" not in base:
        base = AVALAI_BASE_URL
    if not api_key:
        raise QPrepError("no API key: put api.txt (avalai block) next to qprep.py or in ~, or set OPENAI_API_KEY")
    return api_key, base


def vlm_json(image_path: Path, prompt: str, model: str, timeout: int = REQUEST_TIMEOUT) -> str:
    """Send one image + prompt to the vision model, return the raw text reply."""
    api_key, base = _api_key_base()
    b64 = base64.b64encode(image_path.read_bytes()).decode()
    payload = {
        "model": model,
        "messages": [{
            "role": "user",
            "content": [
                {"type": "text", "text": prompt},
                {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + b64}},
            ],
        }],
        "temperature": 0,
    }
    req = urllib.request.Request(
        base + "/chat/completions",
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {api_key}"},
    )
    last_err: Exception | None = None
    import time as _time

    for attempt in range(max(1, MAX_ATTEMPTS)):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                data = json.loads(r.read().decode("utf-8"))
            return data["choices"][0]["message"]["content"]
        except urllib.error.HTTPError as e:
            last_err = e
            # 429 (rate limited) / 5xx are worth backing off and retrying
            if e.code in (429, 500, 502, 503, 504) and attempt + 1 < max(1, MAX_ATTEMPTS):
                _time.sleep(min(2 ** attempt * 2, 15))
                continue
            raise QPrepError(f"vision request failed ({e.code}): {e.read().decode('utf-8', 'ignore')[:200]}")
        except Exception as e:  # noqa: BLE001 - retry transient errors
            last_err = e
            if attempt + 1 < max(1, MAX_ATTEMPTS):
                _time.sleep(min(2 ** attempt * 2, 15))
                continue
    raise QPrepError(f"vision request failed: {last_err}")


def vlm_json_images(image_paths: list[Path], prompt: str, model: str,
                    timeout: int = REQUEST_TIMEOUT) -> str:
    """Send several images + one prompt to the vision model, return the reply."""
    api_key, base = _api_key_base()
    content: list[dict] = [{"type": "text", "text": prompt}]
    for path in image_paths:
        mime = "image/png" if str(path).lower().endswith(".png") else "image/jpeg"
        b64 = base64.b64encode(Path(path).read_bytes()).decode()
        content.append({"type": "image_url",
                        "image_url": {"url": f"data:{mime};base64," + b64}})
    payload = {
        "model": model,
        "messages": [{"role": "user", "content": content}],
        "temperature": 0,
    }
    req = urllib.request.Request(
        base + "/chat/completions",
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {api_key}"},
    )
    last_err: Exception | None = None
    import time as _time

    for attempt in range(max(1, MAX_ATTEMPTS)):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                data = json.loads(r.read().decode("utf-8"))
            return data["choices"][0]["message"]["content"]
        except urllib.error.HTTPError as e:
            last_err = e
            if e.code in (429, 500, 502, 503, 504) and attempt + 1 < max(1, MAX_ATTEMPTS):
                _time.sleep(min(2 ** attempt * 2, 15))
                continue
            raise QPrepError(f"review request failed ({e.code}): {e.read().decode('utf-8', 'ignore')[:200]}")
        except Exception as e:  # noqa: BLE001
            last_err = e
            if attempt + 1 < max(1, MAX_ATTEMPTS):
                _time.sleep(min(2 ** attempt * 2, 15))
                continue
    raise QPrepError(f"review request failed: {last_err}")


def chat_json(prompt: str, model: str, timeout: int = REQUEST_TIMEOUT) -> str:
    """Send a text-only prompt to the OpenAI-compatible endpoint."""
    api_key, base = _api_key_base()
    payload = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0,
    }
    req = urllib.request.Request(
        base + "/chat/completions",
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {api_key}"},
    )
    last_err: Exception | None = None
    import time as _time

    for attempt in range(max(1, MAX_ATTEMPTS)):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                data = json.loads(r.read().decode("utf-8"))
            return data["choices"][0]["message"]["content"]
        except urllib.error.HTTPError as e:
            last_err = e
            if e.code in (429, 500, 502, 503, 504) and attempt + 1 < max(1, MAX_ATTEMPTS):
                _time.sleep(min(2 ** attempt * 2, 15))
                continue
            raise QPrepError(f"tag request failed ({e.code}): {e.read().decode('utf-8', 'ignore')[:200]}")
        except Exception as e:  # noqa: BLE001
            last_err = e
            if attempt + 1 < max(1, MAX_ATTEMPTS):
                _time.sleep(min(2 ** attempt * 2, 15))
                continue
    raise QPrepError(f"tag request failed: {last_err}")


def normalize_subject(value) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    compact = text.replace("‌", "").replace(" ", "")
    for subject in TAG_SUBJECTS:
        if subject.replace("‌", "").replace(" ", "") == compact:
            return subject
    aliases = {
        "زیست": "زیست‌شناسی",
        "زیست شناسی": "زیست‌شناسی",
        "دینی": "دین و زندگی",
        "دین": "دین و زندگی",
        "زبان": "زبان انگلیسی",
        "ادبیات": "ادبیات فارسی",
        "ریاضیات": "ریاضی",
        "حساب": "حسابان",
    }
    return aliases.get(text, text)


def normalize_difficulty(value) -> str:
    text = str(value or "").strip().lower()
    return DIFFICULTY_LABELS.get(text, "medium" if text else "")


TAG_PROMPT = """این سوال‌های یک آزمون فارسی را دسته‌بندی کن. برای هر سوال فقط درس و سطح سختی را بده، JSON:
{"tags":[{"index":0,"subject":"زیست‌شناسی","difficulty":"medium"}]}

قواعد:
۱) subject فقط یکی از این‌ها: {subjects}
۲) difficulty فقط یکی از: easy (آسان), medium (متوسط), hard (سخت), very_hard (خیلی سخت)
۳) index همان شمارهٔ ترتیب سوال در ورودی است.
۴) بدون توضیح، فقط JSON.

سوال‌ها:
{questions}"""


def tag_questions(records: list[dict], model: str, progress=None) -> None:
    """Fill missing subject/difficulty tags on extracted question records."""
    pending = [r for r in records if not r.get("subject") or not r.get("difficulty")]
    if not pending:
        return
    chunk = 25
    for start in range(0, len(pending), chunk):
        batch = pending[start:start + chunk]
        lines = []
        for i, rec in enumerate(batch):
            options = " | ".join(str(o) for o in (rec.get("options") or []))
            lines.append(f"[{i}] {rec.get('text', '')}\nگزینه‌ها: {options}")
        prompt = TAG_PROMPT.replace("{subjects}", "، ".join(TAG_SUBJECTS)).replace("{questions}", "\n\n".join(lines))
        try:
            reply = chat_json(prompt, model)
            data = json.loads(re.sub(r"^```(?:json)?|```$", "", reply.strip(), flags=re.M).strip())
            tags = data.get("tags", []) if isinstance(data, dict) else []
        except Exception:  # noqa: BLE001 - tagging must never break extraction
            continue
        for item in tags:
            if not isinstance(item, dict):
                continue
            try:
                idx = int(item.get("index"))
            except (TypeError, ValueError):
                continue
            if 0 <= idx < len(batch):
                subject = normalize_subject(item.get("subject"))
                difficulty = normalize_difficulty(item.get("difficulty"))
                if subject and not batch[idx].get("subject"):
                    batch[idx]["subject"] = subject
                if difficulty and not batch[idx].get("difficulty"):
                    batch[idx]["difficulty"] = difficulty
        if progress:
            progress("tag", min(start + chunk, len(pending)), len(pending), "تگ‌گذاری سوال‌ها…")


def retag_exam(store: Path, slug: str, model: str | None = None) -> dict:
    """Re-run subject/difficulty tagging on every question of a stored exam."""
    meta = load_meta(store, slug)
    model = model or meta.get("model") or DEFAULT_MODEL
    for rec in meta.get("questions", []):
        rec.pop("subject", None)
        rec.pop("difficulty", None)
    tag_questions(meta.get("questions", []), model)
    meta["tagged_count"] = sum(1 for r in meta.get("questions", []) if r.get("subject"))
    (store / slug / "meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=1), encoding="utf-8")
    _update_index(store, meta)
    return meta


# ---------------------------------------------------------------------------
# page rendering
# ---------------------------------------------------------------------------


PYMUPDF_ERROR = ""  # why pymupdf is unavailable (set by _pymupdf)


def _pymupdf():
    """Return the pymupdf module (or fitz), or None if unavailable."""
    global PYMUPDF_ERROR
    try:
        import pymupdf
        return pymupdf
    except ImportError as e:
        PYMUPDF_ERROR = str(e)
    try:
        import fitz
        return fitz
    except ImportError as e:
        PYMUPDF_ERROR = str(e)
        return None


def render_pages(pdf: Path, pages_dir: Path, dpi: int,
                 first: int | None = None, last: int | None = None) -> int:
    """Rasterize the PDF to page-NNNN.jpg (downscaled). Returns page count.

    ``first``/``last`` are a 1-based inclusive page range; None means the whole
    document. Files are named by their original 1-based page number (minus 1),
    so a range keeps the real page identity.
    """
    from PIL import Image

    import tempfile

    pages_dir.mkdir(parents=True, exist_ok=True)
    limit = (["-f", str(first), "-l", str(last)]
             if first or last else [])
    if shutil.which("pdftoppm"):
        offset = (first - 1) if first else 0
        with tempfile.TemporaryDirectory() as td:
            subprocess.run(
                ["pdftoppm", "-r", str(dpi), "-png", *limit, str(pdf), f"{td}/pg"],
                check=True, capture_output=True,
            )
            rasters = sorted(Path(td).glob("pg-*.png"))
            for j, ras in enumerate(rasters):
                i = offset + j
                im = Image.open(ras).convert("RGB")
                if max(im.size) > MAX_IMAGE_DIM:
                    ratio = MAX_IMAGE_DIM / max(im.size)
                    im = im.resize((int(im.width * ratio), int(im.height * ratio)))
                im.save(pages_dir / f"page-{i:04d}.jpg", quality=85)
            return len(rasters)
    # fallback: PyMuPDF rasterization (used when poppler-utils is absent)
    pm = _pymupdf()
    if pm is None:
        detail = f" (import failed: {PYMUPDF_ERROR})" if PYMUPDF_ERROR else ""
        raise QPrepError(
            "need pdftoppm (poppler-utils) or the pymupdf package to render pages" + detail
        )
    doc = pm.open(pdf)
    try:
        indices = range((first or 1) - 1, min(last or doc.page_count, doc.page_count))
        count = 0
        for i in indices:
            page = doc[i]
            pix = page.get_pixmap(dpi=dpi, alpha=False)
            im = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
            if max(im.size) > MAX_IMAGE_DIM:
                ratio = MAX_IMAGE_DIM / max(im.size)
                im = im.resize((int(im.width * ratio), int(im.height * ratio)))
            im.save(pages_dir / f"page-{i:04d}.jpg", quality=85)
            count += 1
        return count
    finally:
        doc.close()


# ---------------------------------------------------------------------------
# embedded text layer (poppler bbox-layout)
#
# The exam PDFs use fonts with broken ToUnicode maps, so Persian/letter glyphs
# come out garbled. But digits, operators and *positions* are reliable. We use
# the text layer as a cheap, free second source to cross-check the VLM: the
# option values and the numeric tokens of each question body are extracted and
# compared with the model output; disagreements flag a question as suspect.
# ---------------------------------------------------------------------------

FA_DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")
_WORD_RE = re.compile(
    r'<word xMin="([\d.eE+-]+)" yMin="([\d.eE+-]+)" '
    r'xMax="([\d.eE+-]+)" yMax="([\d.eE+-]+)">(.*?)</word>'
)
_PAGE_RE = re.compile(r'<page width="([\d.eE+-]+)" height="([\d.eE+-]+)">(.*?)</page>', re.S)
_NUMERIC_RE = re.compile(r"^[0-9()/\-+=−–.√²³]+$")


def to_ascii_digits(s: str) -> str:
    return s.translate(FA_DIGITS)


def _voverlap(a, b) -> float:
    return max(0.0, min(a[3], b[3]) - max(a[1], b[1])) / max(1.0, min(a[3] - a[1], b[3] - b[1]))


def page_text_words(pdf: Path, page_no: int) -> tuple[float, float, list[tuple[float, float, float, float, str]]]:
    """Return (width, height, words) with PDF-point coords for a 1-based page."""
    import html as _html

    if shutil.which("pdftotext"):
        out = subprocess.run(
            ["pdftotext", "-bbox-layout", "-f", str(page_no), "-l", str(page_no), str(pdf), "-"],
            capture_output=True,
        ).stdout.decode("utf-8", "replace")
        pm = _PAGE_RE.search(out)
        if not pm:
            return 0.0, 0.0, []
        width, height = float(pm.group(1)), float(pm.group(2))
        words = []
        for m in _WORD_RE.finditer(pm.group(3)):
            words.append((
                float(m.group(1)), float(m.group(2)),
                float(m.group(3)), float(m.group(4)),
                _html.unescape(m.group(5)),
            ))
        return width, height, words
    # fallback: PyMuPDF word boxes (used when poppler-utils is absent)
    pmmod = _pymupdf()
    if pmmod is None:
        return 0.0, 0.0, []
    doc = pmmod.open(pdf)
    try:
        if not (1 <= page_no <= doc.page_count):
            return 0.0, 0.0, []
        page = doc[page_no - 1]
        rect = page.rect
        words = [(float(w[0]), float(w[1]), float(w[2]), float(w[3]), str(w[4]))
                 for w in page.get_text("words")]
        return rect.width, rect.height, words
    finally:
        doc.close()


def _layer_markers(width: float, words) -> list[tuple[int, tuple]]:
    """Question markers: a lone 1-3 digit number with a dash on its left, near
    the right edge. Returns [(number, word)] sorted top-down."""
    marks = []
    for w in words:
        if not re.fullmatch(r"[0-9۰-۹]{1,3}", w[4].strip()):
            continue
        if w[0] < 0.72 * width:
            continue
        has_dash = any(
            abs(v[3] - w[3]) < 6 and -3 < (w[0] - v[2]) < 3 and v[4].strip() in ("-", "–")
            for v in words
        )
        if has_dash:
            marks.append((int(to_ascii_digits(w[4].strip())), w))
    marks.sort(key=lambda z: z[1][1])
    return marks


def _option_labels(width: float, words, y0: float, y1: float) -> list[tuple[int, tuple]]:
    """Option markers '(' + digit 1..4 in the right column between y0..y1."""
    labels = []
    for w in words:
        if w[4].strip() != "(" or w[0] < 0.80 * width:
            continue
        if not (y0 - 3 <= w[1] <= y1 - 3):
            continue
        for v in words:
            if v is w:
                continue
            if abs(v[1] - w[1]) < 4 and -1 < (v[0] - w[2]) < 3 and v[4].strip() in "1234":
                labels.append((int(v[4]), w))
    labels.sort(key=lambda z: z[1][1])
    # dedupe by label number keeping first
    seen = {}
    for n, w in labels:
        seen.setdefault(n, w)
    return sorted(seen.items(), key=lambda z: z[1][1])


def _clean_numeric(s: str) -> str:
    s = to_ascii_digits(s).strip()
    s = re.sub(r"\s*/\s*", "/", s)
    s = re.sub(r"\s+", " ", s)
    return s


def _numbers_in(text: str) -> set[str]:
    """Extract numeric-ish tokens from a free-text formula."""
    toks = re.findall(r"[0-9]+(?:/[0-9]+)?", to_ascii_digits(text))
    return set(toks)


_LABEL_RE = re.compile(r"^\s*[\(\[]?\s*(?:[1-4]|[۰-۴])\s*[\)\]]\s*")


def _strip_option_label(s: str) -> str:
    """Drop a leading option label like '۱)', '(۲)' from a model option value."""
    return _LABEL_RE.sub("", to_ascii_digits(s)).strip()


def textlayer_for_page(pdf: Path, page_no: int) -> dict:
    """Extract per-question option values and body numbers from the text layer.

    Returns {number: {"options": {1..4: "value"}, "body_numbers": [..]}} keyed by
    the question number printed on the page.
    """
    width, height, words = page_text_words(pdf, page_no)
    if not words:
        return {}
    marks = _layer_markers(width, words)
    result: dict[int, dict] = {}
    for i, (qno, mw) in enumerate(marks):
        y0 = mw[1]
        y1 = marks[i + 1][1][1] if i + 1 < len(marks) else height
        labels = _option_labels(width, words, y0, y1)
        band_words = [w for _, w in labels]

        options: dict[int, str] = {}
        for n, lab in labels:
            row = lab
            vals = [
                t for t in words
                if t is not lab and _voverlap(t, row) >= 0.5
                and t[2] <= lab[0] + 1 and t[0] > lab[0] - 170
            ]
            vals.sort(key=lambda t: t[0])
            val = " ".join(t[4].strip() for t in vals).strip()
            if val:
                options[n] = _clean_numeric(val)

        body: list[str] = []
        for w in words:
            if w[2] >= 0.72 * width:
                continue
            if not (y0 - 3 <= w[1] <= y1 - 3):
                continue
            if not re.fullmatch(r"[0-9۰-۹]{1,3}", w[4].strip()):
                continue
            if any(_voverlap(w, b) >= 0.5 for b in band_words):
                continue
            body.append(to_ascii_digits(w[4].strip()))

        result[qno] = {
            "options": options,
            "body_numbers": sorted(set(body), key=lambda s: (len(s), s)),
        }
    return result


# ---------------------------------------------------------------------------
# question markers + band planning (text layer, no model calls)
# ---------------------------------------------------------------------------

_EDGE_DASHES = {"-", "–", "—", "ـ"}
_MARKER_TOKEN = re.compile(r"^\s*[-–—ـ]?\s*([0-9۰-۹]{1,3})\s*[-–—ـ]?\s*$")


def _near_dash(w, words) -> bool:
    text = w[4].strip()
    if text and (text[0] in _EDGE_DASHES or text[-1] in _EDGE_DASHES):
        return True
    for v in words:
        if v is w:
            continue
        if v[4].strip() not in _EDGE_DASHES:
            continue
        if abs(v[3] - w[3]) < 6:
            if -4 < (w[0] - v[2]) < 4 or -4 < (v[0] - w[2]) < 4:
                return True
    return False


def markers_from_words(width: float, height: float, words) -> list[dict]:
    """Find dashed question markers near a page edge, top-down.

    Accepts ``-12`` as one token and ``-`` + ``12`` as two adjacent tokens.
    Returns ``[{"number": int, "y": 0..1, "x": 0..1}]``.
    """
    if not width or not height:
        return []
    found: list[dict] = []
    for w in words:
        text = w[4].strip()
        if not text or len(text) > 6:
            continue
        m = _MARKER_TOKEN.match(text)
        if not m:
            continue
        yn = (w[1] + w[3]) / 2.0 / height
        if not (0.04 <= yn <= 0.90):
            continue
        cx = (w[0] + w[2]) / 2.0 / width
        if not (cx <= 0.26 or cx >= 0.68):
            continue
        if not _near_dash(w, words):
            continue
        found.append({"number": int(to_ascii_digits(m.group(1))),
                      "y": round(yn, 4), "x": round(cx, 4)})
    seen: dict[int, dict] = {}
    for m in sorted(found, key=lambda z: z["y"]):
        seen.setdefault(m["number"], m)
    return sorted(seen.values(), key=lambda z: z["y"])


def page_markers(pdf: Path, page_no: int) -> list[dict]:
    width, height, words = page_text_words(pdf, page_no)
    return markers_from_words(width, height, words)


def pdf_is_text_based(pdf: Path, sample: int = 6) -> bool:
    """True for born-digital PDFs with a real text layer.

    Screenshot-based sheets have almost no text (only a few dashes/numbers), so
    their marker bands are the only reliable structure. Text PDFs have hundreds
    of characters per page; for those, whole-page extraction is much safer than
    treating every dashed number near an edge as a question marker.
    """
    pm = _pymupdf()
    if pm is not None:
        doc = pm.open(pdf)
        try:
            lengths = [len(doc[i].get_text("text").strip())
                       for i in range(min(sample, doc.page_count))]
        finally:
            doc.close()
    else:
        lengths = []
        for i in range(1, sample + 1):
            try:
                out = subprocess.run(
                    ["pdftotext", "-f", str(i), "-l", str(i), str(pdf), "-"],
                    capture_output=True, timeout=20).stdout
                lengths.append(len(out.decode("utf-8", "ignore").strip()))
            except (OSError, subprocess.SubprocessError):
                break
    if not lengths:
        return False
    lengths.sort()
    return lengths[len(lengths) // 2] >= 300


def renumber_sequential(records: list[dict]) -> list[dict]:
    """Assign 1..N in PDF reading order (used when the user knows the count)."""
    ordered = document_order(records)
    for n, rec in enumerate(ordered, start=1):
        rec["number"] = n
    return ordered


def page_has_content_above(pdf: Path, page_no: int, y_norm: float) -> bool:
    """True when a page starts with content before its first marker (=> continuation)."""
    pm = _pymupdf()
    if pm is None:
        return False
    doc = pm.open(pdf)
    try:
        if not (1 <= page_no <= doc.page_count):
            return False
        page = doc[page_no - 1]
        H = page.rect.height
        cut = y_norm * H
        for img in page.get_images(full=True):
            try:
                r = page.get_image_bbox(img)
            except Exception:  # noqa: BLE001
                continue
            if r.y1 <= cut + 2 and (r.y1 - r.y0) > 40 and (r.x1 - r.x0) > 30:
                return True
        words = [w for w in page.get_text("words")
                 if w[1] >= 0.06 * H and w[3] <= cut - 2]
        return len(words) >= 15
    finally:
        doc.close()


def plan_bands(markers_by_page: dict[int, list[dict]],
               continuation_pages: set[int]) -> list[dict]:
    """Turn marker positions into full-width crop bands in reading order.

    A band is ``{"page","y0","y1","number","continuation"}``; the first band of
    a page whose top contains content is a continuation of the previous one.
    """
    bands: list[dict] = []
    last_primary: int | None = None
    for page in sorted(markers_by_page):
        marks = sorted(markers_by_page[page], key=lambda m: m["y"])
        if not marks:
            continue
        if page in continuation_pages and last_primary is not None:
            y1 = max(0.0, marks[0]["y"] - 0.003)
            if y1 > 0.03:
                bands.append({"page": page, "y0": 0.0, "y1": y1,
                              "number": None, "continuation": True,
                              "owner": last_primary})
        for i, m in enumerate(marks):
            y0 = max(0.0, m["y"] - 0.003)
            y1 = (marks[i + 1]["y"] - 0.003) if i + 1 < len(marks) else 1.0
            if y1 <= y0 + 0.004:
                y1 = min(1.0, y0 + 0.02)
            bands.append({"page": page, "y0": y0, "y1": y1,
                          "number": None, "continuation": False,
                          "owner": None})
            last_primary = len(bands) - 1
    n = 0
    for b in bands:
        if not b["continuation"]:
            n += 1
            b["number"] = n
    for b in bands:
        if b["continuation"]:
            owner = b.get("owner")
            b["number"] = bands[owner]["number"] if owner is not None else None
    return [b for b in bands if b["number"] is not None]


def _garbled_ratio(text: str) -> float:
    """Fraction of letters that are Arabic presentation forms (broken ToUnicode)."""
    letters = [c for c in text or "" if c.isalpha()]
    if not letters:
        return 0.0
    bad = sum(1 for c in letters
              if 0xFB50 <= ord(c) <= 0xFDFF or 0xFE70 <= ord(c) <= 0xFEFF)
    return bad / len(letters)


def _table_is_useful(rows: list[list[str]]) -> bool:
    if not rows:
        return False
    ncols = max(len(r) for r in rows)
    nonempty = sum(1 for row in rows for c in row if c and str(c).strip())
    if len(rows) < 2 or ncols < 2 or nonempty < 4:
        return False
    text = " ".join(str(c) for row in rows for c in row if c)
    return _garbled_ratio(text) <= 0.35


def page_tables(pdf: Path, page_no: int) -> list[dict]:
    """Extract textual tables (PyMuPDF) as normalized rows; [] for image PDFs."""
    pm = _pymupdf()
    if pm is None:
        return []
    doc = pm.open(pdf)
    try:
        page = doc[page_no - 1]
        W, H = page.rect.width, page.rect.height
        if len(page.get_text("text").strip()) < 40:
            return []  # image-only page: no textual tables to rebuild
        try:
            finder = page.find_tables()
        except Exception:  # noqa: BLE001 - optional detector
            return []
        out: list[dict] = []
        for t in getattr(finder, "tables", []):
            try:
                rows = t.extract()
            except Exception:  # noqa: BLE001
                continue
            rows = [["" if c is None else str(c).strip() for c in row]
                    for row in (rows or [])]
            if not _table_is_useful(rows):
                continue
            x0, y0, x1, y1 = t.bbox
            out.append({"bbox": [x0 / W, y0 / H, x1 / W, y1 / H], "rows": rows})
        return out
    finally:
        doc.close()


def cross_check(rec: dict, layer: dict) -> list[str]:
    """Compare a VLM question record with its text-layer counterpart.

    Returns a list of human-readable warning strings (empty = consistent).
    """
    warnings: list[str] = []
    vlm_opts = rec.get("options") or []
    lay_opts = (layer or {}).get("options") or {}

    for i, val in enumerate(vlm_opts, start=1):
        if i not in lay_opts:
            continue
        lay_nums = _numbers_in(lay_opts[i])
        vlm_nums = _numbers_in(_strip_option_label(val))
        if not lay_nums or not vlm_nums:
            continue
        # numeric mismatch, or one side has extra distinct numbers
        if not (_numbers_in(lay_opts[i]) <= vlm_nums and vlm_nums <= _numbers_in(lay_opts[i])):
            warnings.append(f"گزینه {i}: لایه={lay_opts[i]!r} ولی VLM={val!r}")

    lay_body = set((layer or {}).get("body_numbers") or [])
    vlm_body = _numbers_in(rec.get("text", ""))
    missing = lay_body - vlm_body
    if missing:
        warnings.append(f"اعداد صورت در VLM غایب: {sorted(missing)} (لایه: {sorted(lay_body)})")
    return warnings


# ---------------------------------------------------------------------------
# per-page extraction
# ---------------------------------------------------------------------------

PAGE_PROMPT = """این تصویر یک صفحه از یک آزمون فارسی است. همهٔ سوال‌های آن را استخراج کن، فقط JSON:
{"questions":[{"number":101,"text":"صورت کامل سوال","options":["گزینه۱","گزینه۲","گزینه۳","گزینه۴"],"subject":"زیست‌شناسی","difficulty":"medium","has_figure":true,"question_bbox":[0.05,0.10,0.95,0.30],"figure_bbox":[0.10,0.15,0.40,0.28]}]}

قواعد:
۱) شمارهٔ سوال را دقیقاً همان‌طور که چاپ شده بخوان:
   - «۱۰-۱» یعنی سوال ۱۰۱ ، «۱۰-۲» یعنی ۱۰۲ ، «۲-۵» یعنی ۲۰۵. شماره را همیشه به صورت عدد کامل ساده بنویس (۱۰۱ نه ۱ و نه "10-1").
   - ترتیب صعودی.
۲) همهٔ فرمول‌های ریاضی و شیمی را با LaTeX و داخل $...$ بنویس (مثل $y=3-2f(-2x)$ ، $\\frac{8}{5}$ ، $KMnO_4 \\xrightarrow{\\Delta} K_2MnO_4+O_2$ ، $\\int_0^1 x^2\\,dx$ ، $g\\cdot mol^{-1}$). در JSON هر بک‌اسلش را دوبار بنویس ($\\\\frac$). متن فارسی بیرون از $...$ بماند.
۳) مختصات bbox را همیشه نرمال‌شده بین ۰ و ۱ بده (۰=چپ/بالا، ۱=راست/پایین). هرگز مختصات پیکسلی نده. مثال درست: [0.1, 0.2, 0.5, 0.4].
۴) اگر سوالی شکل/نمودار دارد، حتماً has_figure را true بگذار و figure_bbox دقیقاً دور همان شکل باشد (شامل شکل و محورها، بدون متن سوال). اگر شکل ندارد، has_figure=false و figure_bbox=null.
۵) question_bbox دور کل سوال (شماره + صورت + گزینه‌ها + شکل).
۶) subject را از میان این درس‌ها انتخاب کن: {subjects}.
۷) difficulty را فقط یکی از این چهار سطح بنویس: easy (آسان)، medium (متوسط)، hard (سخت)، very_hard (خیلی سخت).
۸) صفحهٔ بدون سوال: {"questions":[]}.

بدون توضیح، بدون فرایند فکر، فقط JSON."""


def _double_latex_backslashes(text: str) -> str:
    """Escape single backslashes before letters so LaTeX survives JSON.

    The model is asked to emit ``\\\\frac`` but often writes ``\\frac``; JSON then
    either errors (``\\int``) or mangles it (``\\frac`` -> form-feed). Doubling a
    single backslash before a letter fixes both, without touching already doubled
    ones. ``\\uXXXX`` (unicode escapes such as the Persian ZWNJ ``\\u200c``) is
    left intact.
    """
    return re.sub(r"(?<!\\)\\(?!u[0-9a-fA-F]{4})([a-zA-Z])", r"\\\\\1", text)


def _repair_json_text(text: str) -> str:
    """Fix the most common small JSON mistakes a model makes.

    Known offender: a missing comma between fields, e.g. ``"number":77"text"``.
    """
    # missing comma between a value and the next key:  77"text"  /  null"options"
    text = re.sub(r'(\d)\s*"(\w+)"\s*:', r'\1,"\2":', text)
    text = re.sub(r'(null|true|false)\s*"(\w+)"\s*:', r'\1,"\2":', text)
    # stray quote after a value:  77","text":   ->  77,"text":
    text = re.sub(r'(\d)"\s*,\s*"(\w+)"\s*:', r'\1,"\2":', text)
    text = re.sub(r'"\s*"(\w+)"\s*:', r'","\1":', text)
    # trailing comma before } or ]
    text = re.sub(r",\s*([}\]])", r"\1", text)
    return text


def _iter_question_objects(text: str) -> list[str]:
    """Yield balanced {...} substrings that look like question objects.

    Scans from each ``{"number"`` marker (not the outer wrapper) so one broken
    object cannot swallow the rest.
    """
    objs: list[str] = []
    n = len(text)
    for m in re.finditer(r'\{\s*"number"', text):
        i = m.start()
        depth = 0
        in_str = False
        esc = False
        for j in range(i, n):
            c = text[j]
            if in_str:
                if esc:
                    esc = False
                elif c == "\\":
                    esc = True
                elif c == '"':
                    in_str = False
                continue
            if c == '"':
                in_str = True
            elif c == "{":
                depth += 1
            elif c == "}":
                depth -= 1
                if depth == 0:
                    objs.append(text[i:j + 1])
                    break
    return objs


def parse_json_reply(reply: str) -> dict:
    """Best-effort extraction of the JSON object from a model reply.

    Tries strict parsing first, then a repair pass, and finally salvages as many
    complete question objects as possible so one bad field cannot discard a
    whole page.
    """
    text = reply.strip()
    text = re.sub(r"^```(?:json)?", "", text).strip()
    text = re.sub(r"```$", "", text).strip()

    for candidate in (_double_latex_backslashes(text), text, _repair_json_text(text)):
        try:
            return json.loads(candidate)
        except json.JSONDecodeError:
            pass

    start = text.find("{")
    if start == -1:
        raise QPrepError(f"no JSON object in reply: {reply[:200]!r}")

    # salvage: parse each balanced {...} and keep those with a "number"
    salvaged: list[dict] = []
    for obj in _iter_question_objects(_repair_json_text(text[start:])):
        try:
            q = json.loads(obj)
        except json.JSONDecodeError:
            continue
        if isinstance(q, dict) and "number" in q:
            salvaged.append(q)
    if salvaged:
        return {"questions": salvaged}
    raise QPrepError(f"could not parse reply: {reply[:200]!r}")



def parse_question_number(raw) -> int | None:
    """Parse a question number that may be printed as '۱۰-۱' (=101) or '10-2'.

    A dash between digits means the parts concatenate (chapter-ish numbering),
    not subtraction.
    """
    s = to_ascii_digits(str(raw)).strip()
    if not s:
        return None
    m = re.fullmatch(r"(\d+)\s*[-–]\s*(\d+)", s)
    if m:
        return int(m.group(1) + m.group(2))
    m = re.search(r"\d+", s)
    return int(m.group()) if m else None


def normalize_bbox(bbox, w: int, h: int, pad_frac: float = 0.02) -> tuple[int, int, int, int] | None:
    """Normalized (0..1) bbox -> pixel box with a little padding, clamped.

    If the model returned pixel coordinates by mistake, detect and convert them.
    """
    if not bbox or len(bbox) != 4:
        return None
    try:
        x0, y0, x1, y1 = (float(v) for v in bbox)
    except (TypeError, ValueError):
        return None
    if x1 <= x0 or y1 <= y0:
        return None
    # pixel-like: any value exceeds 1 (allow small overshoot for rounding)
    if max(abs(x0), abs(y0), abs(x1), abs(y1)) > 1.5:
        if x1 > w or y1 > h or max(x1, y1) > 2.0 * max(w, h):
            return None
        x0, y0, x1, y1 = x0 / w, y0 / h, x1 / w, y1 / h
    pad = pad_frac
    x0 = max(0.0, x0 - pad)
    y0 = max(0.0, y0 - pad)
    x1 = min(1.0, x1 + pad)
    y1 = min(1.0, y1 + pad)
    if x1 <= x0 or y1 <= y0:
        return None
    return (int(x0 * w), int(y0 * h), int(x1 * w), int(y1 * h))


def extract_page(page_img: Path, model: str, raw_dir: Path,
                 expected_total: int | None = None) -> list[dict]:
    """Return the list of question dicts found on one page image."""
    prompt = PAGE_PROMPT.replace("{subjects}", "، ".join(TAG_SUBJECTS))
    if expected_total:
        prompt += (f"\nتوجه: تعداد کل سوال‌های این فایل {expected_total} است؛ "
                   "همهٔ سوال‌های این صفحه را کامل و بدون ادغام استخراج کن.")
    reply = vlm_json(page_img, prompt, model)
    raw_dir.mkdir(parents=True, exist_ok=True)
    raw_dir.joinpath(page_img.stem + ".json").write_text(reply, encoding="utf-8")

    data = parse_json_reply(reply)
    questions = data.get("questions", []) if isinstance(data, dict) else []
    if not isinstance(questions, list):
        return []

    from PIL import Image

    with Image.open(page_img) as im:
        w, h = im.size
        page = im.copy()

    page_no = int(page_img.stem.split("-")[1])
    out: list[dict] = []
    for q in questions:
        if not isinstance(q, dict) or "number" not in q:
            continue
        text = str(q.get("text", "")).strip()
        # Prefer a numbering printed at the start of the statement, which is more
        # reliable than the model's own "number" field for chapter-style ids
        # (e.g. text begins "۱۰-۳ ..." => 103, even if the model wrote 3).
        prefix = re.match(r"^\s*[(\[]?\s*(\d{1,3}\s*[-–]\s*\d{1,3})\s*[)\]]?\s+", text)
        num = parse_question_number(prefix.group(1)) if prefix else None
        if num is None:
            num = parse_question_number(q["number"])
        if num is None:
            continue
        rec = {
            "number": num,
            "page": page_no,
            "text": str(q.get("text", "")).strip(),
            "options": [str(o).strip() for o in (q.get("options") or [])],
            "subject": normalize_subject(q.get("subject")),
            "difficulty": normalize_difficulty(q.get("difficulty")),
            "has_figure": bool(q.get("has_figure")),
            "question_bbox": q.get("question_bbox"),
            "figure_bbox": q.get("figure_bbox"),
            "question_image": None,
            "figure_image": None,
        }
        out.append(rec)
    return out


# ---------------------------------------------------------------------------
# per-page extraction (answer sheets)
# ---------------------------------------------------------------------------

ANSWER_PROMPT = """این تصویر یک صفحه از «پاسخ‌نامهٔ» یک آزمون تستی فارسی است. همهٔ پاسخ‌های آن را استخراج کن، فقط JSON:
{"answers":[{"number":2,"correct":4,"question_text":"صورت سوال اگر در پاسخ‌نامه چاپ شده یا null","options":["گزینه۱","گزینه۲","گزینه۳","گزینه۴"] یا null,"has_figure":false,"figure_bbox":null,"answer_bbox":[0.03,0.36,0.97,0.95],"explanation":"شرح کامل حل"}]}

قواعد:
۱) شمارهٔ سوال فقط عددی است که در حاشیهٔ راست صفحه، قبل از خط تیره، در شروع بلوک چاپ شده (مثل «۲۷-») و معمولاً ۱ یا ۲ رقم است؛ «۱۰۰-۱» در این آزمون‌ها وجود ندارد. «۱۰-۱» یعنی ۱۰۱. همیشه عدد کامل ساده بنویس. ترتیب صعودی.
۲) سربرگ «پاسخ: گزینهٔ ...» (نوار رنگی) شروع سوال جدید نیست؛ متعلق به سوالِ بلافاصله بالای خودش است. اگر سوالِ بالای سربرگ در همین صفحه نبود (ادامه از صفحهٔ قبل)، آن سربرگ را یک بلوک جدا با شمارهٔ همان سوال حساب کن. شمارهٔ صفحهٔ کتاب درسیِ داخل سربرگ (مثل «صفحهٔ ۱۶۲۰-۱۶۲») هرگز شمارهٔ سوال نیست.
۳) correct: گزینهٔ صحیح را از سربرگ «پاسخ: گزینهٔ ...» بگیر و همیشه به صورت عدد ۱ تا ۴ بنویس. اگر در بلوک اصلاً اشاره‌ای به گزینهٔ صحیح نشده بود null.
۴) question_text: فقط اگر صورت سوال واقعاً در پاسخ‌نامه تکرار شده پر کن؛ وگرنه null. هرگز صورت سوال را از حفظ نساز.
۵) options: فقط اگر هر چهار گزینه با مقدارشان چاپ شده (گاهی به شکل فشرده «(۱) ۲ (۲) ۳ ...»)؛ مقدار هر گزینه را جدا بنویس. وگرنه null.
۶) explanation: کل مراحل حل و توضیح بعد از سربرگ «پاسخ» را بنویس. همهٔ فرمول‌های ریاضی و شیمی را با LaTeX و داخل $...$ بنویس (مثل $y=3-2f(-2x)$ ، $\\\\frac{8}{5}$ ، $\\\\int_0^1 x^2\\\\,dx$). در JSON هر بک‌اسلش را دوبار بنویس. متن فارسی بیرون از $...$ بماند.
۷) جعبه‌های دانش و کارت‌های حاشیه‌ای («کارت زرد»، «کارت سبز»، «نکته»، «به نمونهٔ حل ببین»، «هشدار») و مثال‌ها و تست‌های داخل آنها جزو آزمون نیستند؛ استخراج نکن.
۸) اگر بالای صفحه فقط ادامهٔ حل سوالِ صفحهٔ قبل است (بدون شمارهٔ چاپ‌شدهٔ جدید)، آن را با number=null و explanation بنویس.
۹) مختصات bbox را همیشه نرمال‌شده بین ۰ و ۱ بده (۰=چپ/بالا، ۱=راست/پایین). هرگز مختصات پیکسلی نده.
۱۰) answer_bbox دور کل بلوک پاسخ (از شمارهٔ سوال تا انتهای حل همان سوال در همین صفحه، شامل صورت و گزینه‌ها اگر چاپ شده).
۱۱) اگر در بلوک شکل/نمودار/جدولِ ضروری برای فهم پاسخ هست، has_figure=true و figure_bbox دقیقاً دور همان شکل؛ وگرنه has_figure=false و figure_bbox=null.
۱۲) صفحهٔ بدون پاسخ (مثل صفحهٔ اول با فقط جدول اطلاعات): {"answers":[]}.

بدون توضیح، بدون فرایند فکر، فقط JSON."""


def _parse_correct(raw) -> int | None:
    """Parse a correct-option marker into 1..4 (accepts ۳, '2', 'گزینه ۳')."""
    if raw is None:
        return None
    m = re.search(r"[0-9۰-۹]", to_ascii_digits(str(raw)))
    if not m:
        return None
    v = int(m.group())
    return v if 1 <= v <= 4 else None


def _correct_from_explanation(text: str) -> int | None:
    """Best-effort correct-option extraction from a solution's wording."""
    text = text or ""
    patterns = [
        r"پاسخ\s*:?\s*گزین(?:ه|ۀ|هٔ)\s*[«\"”']?\s*([1-4۱-۴])",
        r"گزین(?:ه|ۀ|هٔ)\s*[«\"”']?\s*([1-4۱-۴])\s*[»\"”']?\s*(?:صحیح|درست)",
        r"گزین(?:ه|ۀ|هٔ)\s*[«\"”']?\s*([1-4۱-۴])\s*[»\"”']?\s*:?\s*(?:کاملاً\s*)?(?:درست|صحیح)",
    ]
    for pat in patterns:
        m = re.search(pat, text)
        if m:
            return _parse_correct(m.group(1))
    return None


def extract_answer_page(page_img: Path, model: str, raw_dir: Path,
                         expected_total: int | None = None) -> list[dict]:
    """Return the list of answer-sheet records found on one page image."""
    prompt = ANSWER_PROMPT
    if expected_total:
        prompt += (f"\nتوجه: تعداد کل پاسخ‌های این فایل {expected_total} است؛ "
                   "همهٔ پاسخ‌های این صفحه را کامل و بدون ادغام استخراج کن.")
    reply = vlm_json(page_img, prompt, model)
    raw_dir.mkdir(parents=True, exist_ok=True)
    raw_dir.joinpath(page_img.stem + ".json").write_text(reply, encoding="utf-8")

    data = parse_json_reply(reply)
    items = []
    if isinstance(data, dict):
        for key in ("answers", "questions"):
            if isinstance(data.get(key), list):
                items = data[key]
                break

    out: list[dict] = []
    pageno = int(page_img.stem.split("-")[1])
    for q in items:
        if not isinstance(q, dict):
            continue
        text = str(q.get("question_text") or "").strip()
        prefix = re.match(r"^\s*[(\[]?\s*(\d{1,3}\s*[-–]\s*\d{1,3})\s*[)\]]?\s+", text)
        num = parse_question_number(prefix.group(1)) if prefix else None
        if num is None and q.get("number") is not None:
            num = parse_question_number(q["number"])
        opts = [str(o).strip() for o in (q.get("options") or []) if str(o).strip()]
        expl = str(q.get("explanation") or "").strip()
        correct = _parse_correct(q.get("correct"))
        if correct is None:
            correct = _correct_from_explanation(expl)
        if num is None:
            if correct is None and not text and not opts:
                # no printed number and no answer marker: a continuation of
                # the previous question's solution; keep only if it actually
                # carries content
                if not expl:
                    continue
                out.append({
                    "number": None,
                    "continuation": True,
                    "page": pageno,
                    "correct": None,
                    "text": "",
                    "options": [],
                    "explanation": expl,
                    "has_figure": False,
                    "question_bbox": None,
                    "figure_bbox": None,
                    "question_image": None,
                    "figure_image": None,
                })
                continue
            # a numberless block that still names the correct option: some
            # sheets print no question numbers at all — keep it standalone
        if not text and not opts and not expl:
            continue  # nothing usable (junk band misread)
        out.append({
            "number": num,
            "page": pageno,
            "correct": correct,
            "text": text,
            "options": opts,
            "explanation": expl,
            "has_figure": bool(q.get("has_figure")),
            "question_bbox": q.get("answer_bbox") or q.get("question_bbox"),
            "figure_bbox": q.get("figure_bbox"),
            "question_image": None,
            "figure_image": None,
        })
    return out


# ---------------------------------------------------------------------------
# band extraction (one question per VLM call, guided by text-layer markers)
# ---------------------------------------------------------------------------

BAND_EXAM_PROMPT = """این تصویر فقط یک سوال از یک آزمون فارسی است. شمارهٔ ترتیبی این سوال {number} است (شمارهٔ چاپ‌شدهٔ داخل تصویر ممکن است چیز دیگری باشد؛ آن را نادیده بگیر). فقط JSON:
{"text":"صورت کامل سوال بدون شماره","options":["گزینه۱","گزینه۲","گزینه۳","گزینه۴"],"subject":"زیست‌شناسی","difficulty":"medium","figure_bboxes":[[0.1,0.2,0.5,0.4]],"table_bboxes":[]}

قواعد:
۱) فقط همین یک سوال را استخراج کن؛ به سوال بعدی یا قبلی کاری نداشته باش.
۲) فرمول‌ها را با LaTeX و داخل $...$ بنویس؛ در JSON هر بک‌اسلش را دوبار بنویس.
۳) bboxها نرمال‌شده بین ۰ و ۱ و **نسبت به همین تصویر** هستند (۰=چپ/بالا).
۴) اگر چند شکل/نمودار تصویری دارد، همه را در «figure_bboxes» بده. اگر جدول تصویری دارد، bbox آن را در «table_bboxes» بده. اگر هیچ‌کدام نیست، آرایهٔ خالی بده.
۵) subject را از این درس‌ها انتخاب کن: {subjects}.
۶) difficulty فقط یکی از: easy، medium، hard، very_hard.
۷) بدون توضیح، فقط JSON."""

BAND_EXAM_CONT_PROMPT = """این تصویر «ادامهٔ سوال شماره {number}» است که از صفحهٔ قبل شروع شده. فقط JSON:
{"text":"ادامهٔ صورت سوال","options":["ادامهٔ گزینه‌ها اگر هست"],"figure_bboxes":[],"table_bboxes":[]}
قواعد: فقط بخش ادامه را بنویس؛ فرمول‌ها داخل $...$؛ bboxها نسبت به همین تصویر؛ بدون توضیح."""

BAND_ANSWER_PROMPT = """این تصویر فقط بلوک «پاسخ سوال شماره {number}» است. شمارهٔ چاپ‌شدهٔ داخل تصویر (مثل ۹۱) شمارهٔ کتاب است و مهم نیست. فقط JSON:
{"correct":2,"question_text":null,"options":null,"explanation":"شرح کامل حل","figure_bboxes":[],"table_bboxes":[]}

قواعد:
۱) فقط پاسخ همین یک سوال را استخراج کن.
۲) correct را از سربرگ «پاسخ: گزینۀ ...» بگیر (۱ تا ۴)؛ اگر نبود null.
۳) question_text را فقط اگر صورت سوال در همین بلوک تکرار شده بنویس، وگرنه null. options را فقط اگر هر چهار گزینه چاپ شده‌اند بده.
۴) explanation را کامل بنویس؛ فرمول‌ها با LaTeX داخل $...$ و هر بک‌اسلش دوبار.
۵) bboxها نرمال ۰..۱ نسبت به همین تصویر. همهٔ شکل‌ها را در figure_bboxes و جدول‌های تصویری را در table_bboxes بده؛ وگرنه [].
۶) جعبه‌های دانش/کارت‌های حاشیه‌ای و تست‌های داخل آن‌ها جزو پاسخ نیستند.
۷) بدون توضیح، فقط JSON."""

BAND_ANSWER_CONT_PROMPT = """این تصویر «ادامهٔ پاسخ سوال شماره {number}» از صفحهٔ قبل است. فقط JSON:
{"explanation":"ادامهٔ تشریحی","figure_bboxes":[],"table_bboxes":[]}
قواعد: فقط ادامهٔ حل را بنویس؛ فرمول‌ها داخل $...$؛ bboxها نسبت به همین تصویر؛ بدون توضیح."""


HEADER_PROMPT = """این تصویر بالای یک بلوک پاسخ است. در سربرگ رنگی آن معمولاً «پاسخ: گزینه ...» نوشته شده است. فقط JSON:
{"correct":3,"header":"متن سربرگ"}
اگر گزینه در سربرگ مشخص نیست، correct را null بگذار. بدون توضیح."""


def _read_header_correct(band_img: Path, model: str) -> int | None:
    from PIL import Image

    tmp = band_img.with_name(band_img.stem + "_header.jpg")
    try:
        with Image.open(band_img) as im:
            W, H = im.size
            im.crop((0, 0, W, max(1, int(0.22 * H)))).save(tmp, quality=90)
        try:
            reply = vlm_json(tmp, HEADER_PROMPT, model)
        finally:
            tmp.unlink(missing_ok=True)
    except Exception:  # noqa: BLE001 - header OCR is best effort
        return None
    data = _parse_band_reply(reply)
    correct = _parse_correct(data.get("correct"))
    if correct is None:
        correct = _correct_from_explanation(str(data.get("header") or ""))
    return correct


def _parse_band_reply(reply: str) -> dict:
    text = (reply or "").strip()
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.S).strip()
    data = None
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        m = re.search(r"\{.*\}", text, re.S)
        if m:
            try:
                data = json.loads(m.group(0))
            except json.JSONDecodeError:
                data = None
    if isinstance(data, list):
        data = data[0] if data and isinstance(data[0], dict) else None
    if isinstance(data, dict):
        for key in ("question", "answer"):
            if isinstance(data.get(key), dict):
                data = data[key]
                break
    return data if isinstance(data, dict) else {}


def _band_prompt(number: int, is_ans: bool, continuation: bool) -> str:
    if is_ans:
        tmpl = BAND_ANSWER_CONT_PROMPT if continuation else BAND_ANSWER_PROMPT
    else:
        tmpl = BAND_EXAM_CONT_PROMPT if continuation else BAND_EXAM_PROMPT
    prompt = tmpl.replace("{number}", str(number))
    return prompt.replace("{subjects}", "، ".join(TAG_SUBJECTS))


def _band_reply_ok(data: dict, is_ans: bool, continuation: bool) -> bool:
    if not isinstance(data, dict) or not data:
        return False
    if is_ans:
        if str(data.get("explanation") or "").strip():
            return True
        return (not continuation) and data.get("correct") is not None
    if str(data.get("text") or "").strip():
        return True
    return bool([o for o in (data.get("options") or []) if str(o).strip()])


def extract_band(band_img: Path, number: int, is_ans: bool, continuation: bool,
                 model: str, raw_dir: Path, tag: str) -> dict:
    import time as _time

    prompt = _band_prompt(number, is_ans, continuation)
    reply = ""
    data: dict = {}
    for attempt in range(3):
        try:
            reply = vlm_json(band_img, prompt, model)
        except QPrepError:
            if attempt >= 2:
                raise
            _time.sleep(1.5 * (attempt + 1))
            continue
        data = _parse_band_reply(reply)
        if _band_reply_ok(data, is_ans, continuation):
            break
        if attempt < 2:
            _time.sleep(1.0 * (attempt + 1))
    if is_ans and not continuation and _parse_correct(data.get("correct")) is None:
        correct = _correct_from_explanation(str(data.get("explanation") or ""))
        if correct is None:
            correct = _read_header_correct(band_img, model)
        if correct is not None:
            data["correct"] = correct
    raw_dir.mkdir(parents=True, exist_ok=True)
    (raw_dir / f"{tag}.json").write_text(reply, encoding="utf-8")
    return data


def _band_boxes(value) -> list[list[float]]:
    """Normalize a model reply's bbox list (single bbox is accepted too)."""
    if not value:
        return []
    if isinstance(value, (list, tuple)) and len(value) == 4 and all(
            isinstance(v, (int, float)) for v in value):
        value = [value]
    out: list[list[float]] = []
    for bb in value if isinstance(value, list) else []:
        if not isinstance(bb, (list, tuple)) or len(bb) != 4:
            continue
        try:
            box = [max(0.0, min(1.0, float(v))) for v in bb]
        except (TypeError, ValueError):
            continue
        if box[2] - box[0] >= 0.01 and box[3] - box[1] >= 0.01:
            out.append(box)
    return out


def _crop_band_boxes(band_img: Path, f_dir: Path, tag: str,
                     boxes: list[list[float]], label: str = "fig") -> list[str]:
    from PIL import Image

    saved: list[str] = []
    if not boxes:
        return saved
    with Image.open(band_img) as im:
        W, H = im.size
        for k, bb in enumerate(boxes, start=1):
            x0, y0, x1, y1 = bb
            box = (int(x0 * W), int(y0 * H), int(x1 * W), int(y1 * H))
            if box[2] - box[0] < 8 or box[3] - box[1] < 8:
                continue
            name = f"{tag}_{label}{k}.jpg"
            f_dir.mkdir(parents=True, exist_ok=True)
            im.crop(box).save(f_dir / name, quality=92)
            saved.append(f"figures/{name}")
    return saved


def _crop_band(page_img: Path, y0: float, y1: float, out_path: Path) -> bool:
    from PIL import Image

    with Image.open(page_img) as im:
        W, H = im.size
        box = (0, int(y0 * H), W, int(y1 * H))
        if box[3] - box[1] < 10:
            return False
        out_path.parent.mkdir(parents=True, exist_ok=True)
        im.crop(box).save(out_path, quality=90)
    return True


def visual_header_markers(page_img: Path) -> list[dict]:
    """Detect the dark-blue question/answer number squares (born-digital sheets).

    These sheets put the printed number in a small dark-blue square at the right
    edge of every question/answer block. Counting those squares is far more
    reliable than scanning raw text-layer numbers (which also catch page numbers,
    years and fraction parts).
    """
    try:
        from PIL import Image
        im = Image.open(page_img).convert("RGB")
    except (OSError, ValueError):
        return []
    W, H = im.size
    x0 = int(W * 0.80)
    pix = im.load()
    rows: list[int] = []
    for y in range(H):
        count = 0
        for x in range(x0, W):
            r, g, b = pix[x, y]
            if r < 60 and g < 60 and b > 60 and b > r + 20 and b > g + 20:
                count += 1
        if count >= 5:
            rows.append(y)
    groups: list[tuple[int, int]] = []
    if rows:
        start = prev = rows[0]
        for y in rows[1:]:
            if y - prev > 10:
                groups.append((start, prev))
                start = y
            prev = y
        groups.append((start, prev))
    return [{"y": round(((a + b) / 2.0) / H, 4)}
            for a, b in groups if 20 <= b - a <= 80]


def preprocess_bands(pdf: Path, root: Path, pages_dir: Path, indices: list[int],
                     expected_count: int | None, model: str, is_ans: bool,
                     concurrency: int, report,
                     visual: bool = False) -> tuple[list[dict], list[dict], dict] | None:
    """Extract questions/answers one marker band at a time.

    ``visual=True`` uses the dark-blue number squares instead of text-layer
    markers (needed for born-digital math sheets). Returns
    ``(records, pages_meta, info)`` or ``None`` when no usable markers were
    found (the caller should fall back to whole-page extraction).
    """
    markers_by_page: dict[int, list[dict]] = {}
    continuation_pages: set[int] = set()
    if visual:
        for i in indices:
            marks = visual_header_markers(pages_dir / f"page-{i:04d}.jpg")
            if marks:
                markers_by_page[i] = [{"number": 0, "y": m["y"]} for m in marks]
    else:
        for i in indices:
            try:
                marks = page_markers(pdf, i + 1)
            except Exception:  # noqa: BLE001 - best effort
                marks = []
            if marks:
                markers_by_page[i] = marks
    total = sum(len(v) for v in markers_by_page.values())
    if total < 1:
        return None

    if not visual:
        first_page = min(indices)
        for i, marks in markers_by_page.items():
            if i > first_page:
                first_y = min(m["y"] for m in marks)
                try:
                    if page_has_content_above(pdf, i + 1, first_y):
                        continuation_pages.add(i)
                except Exception:  # noqa: BLE001
                    pass
    bands = plan_bands(markers_by_page, continuation_pages)
    if not bands:
        return None

    tables_by_page = {i: page_tables(pdf, i + 1) for i in indices}
    raw_dir = root / "raw"
    q_dir = root / "questions"
    f_dir = root / "figures"
    report("extract", 0, len(bands), f"استخراج {len(bands)} بلوک با نشانگرها…")

    def one(bi: int, band: dict):
        page = band["page"]
        page_img = pages_dir / f"page-{page:04d}.jpg"
        if band["continuation"]:
            img = raw_dir / f"band-cont-{bi:03d}.jpg"
        else:
            img = q_dir / f"q{band['number']:03d}_p{page:04d}.jpg"
        if not _crop_band(page_img, band["y0"], band["y1"], img):
            return bi, band, None, {}
        data = extract_band(img, band["number"], is_ans, band["continuation"],
                            model, raw_dir, f"band-{bi:03d}")
        return bi, band, img, data

    results: dict[int, tuple] = {}
    workers = max(1, min(concurrency, len(bands)))
    if workers == 1:
        for bi, band in enumerate(bands):
            results[bi] = one(bi, band)
            report("extract", bi + 1, len(bands), f"{bi + 1} از {len(bands)} بلوک استخراج شد")
    else:
        from concurrent.futures import ThreadPoolExecutor, as_completed

        with ThreadPoolExecutor(max_workers=workers) as ex:
            futs = {ex.submit(one, bi, b): bi for bi, b in enumerate(bands)}
            done = 0
            for fut in as_completed(futs):
                bi = futs[fut]
                try:
                    results[bi] = fut.result()
                except Exception:  # noqa: BLE001 - keep the batch alive
                    results[bi] = (bi, bands[bi], None, {})
                done += 1
                report("extract", done, len(bands), f"{done} از {len(bands)} بلوک استخراج شد")

    records: dict[int, dict] = {}
    order: list[int] = []
    for bi, band in enumerate(bands):
        _bi, band, img, data = results.get(bi, (bi, band, None, {}))
        number = band["number"]
        if band["continuation"]:
            owner = records.get(number)
            if owner is None:
                continue
            if is_ans:
                extra = str(data.get("explanation") or "").strip()
                if extra:
                    owner["explanation"] = (owner.get("explanation", "") + "\n" + extra).strip()
                if owner.get("correct") is None:
                    owner["correct"] = (_parse_correct(data.get("correct"))
                                        or _correct_from_explanation(extra))
            else:
                extra = str(data.get("text") or "").strip()
                if extra:
                    owner["text"] = (owner.get("text", "") + "\n" + extra).strip()
                opts = [str(o).strip() for o in (data.get("options") or []) if str(o).strip()]
                if opts:
                    owner["options"] = list(owner.get("options") or []) + opts
            if img is not None:
                owner["figure_images"].extend(
                    _crop_band_boxes(img, f_dir, f"q{number:03d}_p{band['page']:04d}c",
                                     _band_boxes(data.get("figure_bboxes")), "cfig"))
                owner["figure_images"].extend(
                    _crop_band_boxes(img, f_dir, f"q{number:03d}_p{band['page']:04d}c",
                                     _band_boxes(data.get("table_bboxes")), "ctab"))
            for tab in tables_by_page.get(band["page"], []):
                cy = (tab["bbox"][1] + tab["bbox"][3]) / 2.0
                if band["y0"] <= cy <= band["y1"]:
                    owner["tables"].append({k: tab[k] for k in ("bbox", "rows")})
            continue

        answer_expl = str(data.get("explanation") or "").strip() if is_ans else ""
        answer_correct = _parse_correct(data.get("correct")) if is_ans else None
        if is_ans and answer_correct is None:
            answer_correct = _correct_from_explanation(answer_expl)
        rec = {
            "number": number,
            "page": band["page"],
            "text": str(data.get("text") or "").strip(),
            "options": [str(o).strip() for o in (data.get("options") or []) if str(o).strip()],
            "subject": normalize_subject(data.get("subject")) if not is_ans else "",
            "difficulty": normalize_difficulty(data.get("difficulty")) if not is_ans else "",
            "correct": answer_correct,
            "explanation": answer_expl,
            "figure_images": [],
            "figure_bboxes": [],
            "tables": [],
            "question_image": f"questions/{img.name}" if img is not None else None,
            "page_image": f"pages/page-{band['page']:04d}.jpg",
            "source_number": data.get("printed_number") or data.get("number"),
        }
        if img is not None:
            rec["figure_images"].extend(
                _crop_band_boxes(img, f_dir, f"q{number:03d}_p{band['page']:04d}",
                                 _band_boxes(data.get("figure_bboxes")), "fig"))
            rec["figure_images"].extend(
                _crop_band_boxes(img, f_dir, f"q{number:03d}_p{band['page']:04d}",
                                 _band_boxes(data.get("table_bboxes")), "tab"))
        for tab in tables_by_page.get(band["page"], []):
            cy = (tab["bbox"][1] + tab["bbox"][3]) / 2.0
            if band["y0"] <= cy <= band["y1"]:
                rec["tables"].append({k: tab[k] for k in ("bbox", "rows")})
        records[number] = rec
        order.append(number)

    all_records = [records[n] for n in order if n in records]
    for rec in all_records:
        rec["figure_bboxes"] = []
    counts: dict[int, int] = {}
    for rec in all_records:
        counts[rec["page"]] = counts.get(rec["page"], 0) + 1
    pages_meta = [{"page": i, "image": f"pages/page-{i:04d}.jpg",
                   "count": counts.get(i, 0)} for i in indices]
    info = {"mode": "visual" if visual else "markers", "marker_count": total,
            "expected_count": expected_count,
            "count_mismatch": bool(expected_count and total != expected_count)}
    return all_records, pages_meta, info


# ---------------------------------------------------------------------------
# store
# ---------------------------------------------------------------------------


def slugify(pdf: Path) -> str:
    s = re.sub(r"[^A-Za-z0-9_.-]+", "-", pdf.stem).strip("-._")
    return s or "exam"


def renumber_from_layer(recs: list[dict], layer: dict) -> list[dict]:
    """Trust the printed question numbers from the text layer when possible.

    Models often mis-read the printed label (e.g. reading the page/question id
    "10" as a chapter prefix and turning 51 into 101, or 3 into 403). The text
    layer's digits are reliable. When the layer yields exactly as many numbers
    as the model produced records, use the layer numbers in order; otherwise
    leave the model's numbers untouched.
    """
    if not recs or not layer:
        return recs
    layer_nums = sorted(int(k) for k in layer.keys())
    if len(layer_nums) != len(recs):
        return recs
    for rec, num in zip(recs, layer_nums):
        rec["number"] = num
    return recs


def document_order(records: list[dict]) -> list[dict]:
    """Order records the way they appear in the PDF.

    Page first, then the vertical position of the question block (top to
    bottom, right to left). Printed question numbers are deliberately ignored:
    exam booklets often number questions out of order, but the visual order is
    the one the reader follows. Records without a bbox keep their relative
    order at the end of their page (Python's sort is stable).
    """
    def key(rec):
        bbox = rec.get("question_bbox")
        if isinstance(bbox, (list, tuple)) and len(bbox) == 4:
            try:
                return (rec.get("page", 0), float(bbox[1]), -float(bbox[0]))
            except (TypeError, ValueError):
                pass
        return (rec.get("page", 0), float("inf"), 0.0)

    return sorted(records, key=key)


def _crop_save(page_img: Path, box, out_path: Path) -> bool:
    from PIL import Image

    if not box:
        return False
    x0, y0, x1, y1 = box
    if x1 - x0 < 8 or y1 - y0 < 8:
        return False
    with Image.open(page_img) as im:
        W, H = im.size
        x0 = max(0, min(W, x0)); x1 = max(0, min(W, x1))
        y0 = max(0, min(H, y0)); y1 = max(0, min(H, y1))
        out_path.parent.mkdir(parents=True, exist_ok=True)
        im.crop((x0, y0, x1, y1)).save(out_path, quality=90)
    return True


def _crop_from_pixel_box(page_img: Path, box, out_path: Path) -> bool:
    return _crop_save(page_img, box, out_path)


def _page_records(pdf: Path, page_img: Path, page_no: int, root: Path, model: str,
                  is_ans: bool, use_textlayer: bool,
                  expected_total: int | None = None) -> tuple[list[dict], dict]:
    """Extract one page (text layer + VLM), crop images, return (recs, page_meta)."""
    raw_dir = root / "raw"
    q_dir = root / "questions"
    f_dir = root / "figures"
    layer = {}
    if use_textlayer and not is_ans:
        try:
            layer = textlayer_for_page(pdf, page_no + 1)
        except Exception:  # noqa: BLE001 - text layer is best-effort
            layer = {}
    if layer:
        raw_dir.mkdir(parents=True, exist_ok=True)
        (raw_dir / f"page-{page_no:04d}.layer.json").write_text(
            json.dumps(layer, ensure_ascii=False, indent=1), encoding="utf-8")
    try:
        qs = (extract_answer_page(page_img, model, raw_dir, expected_total) if is_ans
              else extract_page(page_img, model, raw_dir, expected_total))
    except QPrepError as e:
        return [], {"page": page_no, "image": f"pages/page-{page_no:04d}.jpg",
                    "error": str(e), "count": 0}

    # trust printed numbers from the text layer when counts agree
    if not is_ans:
        qs = renumber_from_layer(qs, layer)

    from PIL import Image

    with Image.open(page_img) as im:
        W, H = im.size
    try:
        text_tables = page_tables(pdf, page_no + 1)
    except Exception:  # noqa: BLE001 - best effort
        text_tables = []

    recs: list[dict] = []
    unk = 0
    for rec in qs:
        if rec.get("continuation"):
            recs.append(rec)
            continue
        qb = normalize_bbox(rec.get("question_bbox"), W, H)
        fb = normalize_bbox(rec.get("figure_bbox"), W, H)
        ntag = (f"{rec['number']:03d}" if rec.get("number") is not None
                else f"x{unk:03d}")
        unk += 1
        qname = f"q{ntag}_p{page_no:04d}.jpg"
        rec["figure_images"] = []
        rec.setdefault("tables", [])
        if qb and _crop_from_pixel_box(page_img, qb, q_dir / qname):
            rec["question_image"] = f"questions/{qname}"
        if rec.get("has_figure") and fb:
            fname = f"q{ntag}_p{page_no:04d}.jpg"
            if _crop_save(page_img, fb, f_dir / fname):
                rec["figure_image"] = f"figures/{fname}"
                rec["figure_images"].append(rec["figure_image"])
        rec["page_image"] = f"pages/page-{page_no:04d}.jpg"
        # attach textual tables whose centre falls inside the question band
        qn = rec.get("question_bbox")
        if isinstance(qn, (list, tuple)) and len(qn) == 4:
            for tab in text_tables:
                cy = (tab["bbox"][1] + tab["bbox"][3]) / 2.0
                if float(qn[1]) - 0.02 <= cy <= float(qn[3]) + 0.02:
                    rec["tables"].append({k: tab[k] for k in ("bbox", "rows")})

        if use_textlayer:
            lay = layer.get(rec["number"])
            if lay is not None:
                rec["textlayer"] = {"options": lay["options"], "body_numbers": lay["body_numbers"]}
            warns = cross_check(rec, lay) if lay is not None else []
            if warns:
                rec["suspect"] = True
                rec["warnings"] = warns
        recs.append(rec)
    return recs, {"page": page_no, "image": f"pages/page-{page_no:04d}.jpg", "count": len(qs)}


def _ensure_image_lists(records: list[dict]) -> None:
    """Normalize old single-image records to ``figure_images`` lists."""
    for rec in records:
        imgs = rec.get("figure_images")
        if not isinstance(imgs, list):
            imgs = []
        single = rec.get("figure_image")
        if single and single not in imgs:
            imgs.insert(0, single)
        rec["figure_images"] = imgs
        if imgs:
            rec["figure_image"] = imgs[0]
        rec.setdefault("tables", [])
        rec.setdefault("figure_bboxes", [])


def preprocess(pdf: Path, store: Path, model: str = DEFAULT_MODEL, dpi: int = DEFAULT_DPI,
               force: bool = False, progress=None, use_textlayer: bool = True,
               concurrency: int = DEFAULT_CONCURRENCY, kind: str = "exam",
               page_range: tuple[int, int] | None = None,
               expected_count: int | None = None) -> dict:
    """Preprocess one PDF into the store; returns its meta dict.

    kind="exam" processes a question paper, kind="answers" an answer sheet
    (correct option + explanation per question; no text-layer cross-check).
    ``page_range`` is a 1-based inclusive (first, last); None = whole PDF.
    """
    is_ans = kind == "answers"
    slug = slugify(pdf)
    root = store / slug
    meta_path = root / "meta.json"
    if meta_path.is_file() and not force:
        return json.loads(meta_path.read_text(encoding="utf-8"))

    if root.exists() and force:
        shutil.rmtree(root)
    pages_dir = root / "pages"
    raw_dir = root / "raw"
    q_dir = root / "questions"
    f_dir = root / "figures"
    item_label = "پاسخ" if is_ans else "سوال"

    def report(stage: str, done: int, total: int, msg: str = ""):
        if progress:
            progress(stage, done, total, msg)

    report("render", 0, 0, "رندر صفحه‌ها…")
    count = render_pages(pdf, pages_dir, dpi,
                         first=page_range[0] if page_range else None,
                         last=page_range[1] if page_range else None)
    indices = sorted(int(p.stem.split("-")[1]) for p in pages_dir.glob("page-*.jpg"))
    rng = f" (صفحهٔ {page_range[0]} تا {page_range[1]})" if page_range else ""
    report("render", count, count, f"{count} صفحه رندر شد{rng}")

    all_questions: list[dict] = []
    pages_meta: list[dict] = []
    band_info: dict | None = None
    text_based = pdf_is_text_based(pdf)

    band = None
    if text_based:
        band = preprocess_bands(pdf, root, pages_dir, indices, expected_count, model,
                                is_ans, concurrency, report, visual=True)
    else:
        band = preprocess_bands(pdf, root, pages_dir, indices, expected_count, model,
                                is_ans, concurrency, report, visual=False)
    if band is not None:
        all_questions, pages_meta, band_info = band
        if not is_ans:
            report("tag", 0, len(all_questions), "تگ‌گذاری درسی و سطح سختی…")
            tag_questions(all_questions, model, progress=report)
            report("tag", len(all_questions), len(all_questions), "تگ‌گذاری انجام شد")
    else:
        def process_one(i: int) -> tuple[list[dict], dict]:
            """Extract one page and crop its images."""
            return _page_records(pdf, pages_dir / f"page-{i:04d}.jpg", i,
                                 root, model, is_ans, use_textlayer,
                                 expected_total=expected_count)

        workers = max(1, min(concurrency, count))
        report("extract", 0, count, f"استخراج {count} صفحه با {workers} کار موازی…")
        results: dict[int, tuple[list[dict], dict]] = {}
        if workers == 1:
            for i in indices:
                results[i] = process_one(i)
                report("extract", i + 1, count, f"صفحه {i + 1} از {count} استخراج شد")
        else:
            from concurrent.futures import ThreadPoolExecutor, as_completed

            with ThreadPoolExecutor(max_workers=workers) as ex:
                futures = {ex.submit(process_one, i): i for i in indices}
                done = 0
                for fut in as_completed(futures):
                    i = futures[fut]
                    try:
                        results[i] = fut.result()
                    except Exception as e:  # noqa: BLE001 - keep the batch alive
                        results[i] = ([], {"page": i, "image": f"pages/page-{i:04d}.jpg",
                                           "error": str(e), "count": 0})
                    done += 1
                    report("extract", done, count, f"{done} از {count} صفحه استخراج شد")

        for i in indices:
            recs, pmeta = results.get(i, ([], {"page": i, "count": 0}))
            if pmeta.get("error"):
                report("extract", i + 1, count, f"خطای صفحه {i + 1}: {pmeta['error']}")
            for rec in recs:
                # answer sheets: a numberless block continues the previous solution
                if rec.get("continuation"):
                    if is_ans and all_questions and rec.get("explanation"):
                        last = all_questions[-1]
                        last["explanation"] = (last.get("explanation", "") + "\n"
                                               + rec["explanation"]).strip()
                    continue
                all_questions.append(rec)
            pages_meta.append(pmeta)

        if expected_count:
            # printed labels in text PDFs are often book numbers, not the
            # sequential exam order; the user supplied the exact count
            all_questions = renumber_sequential(all_questions)
        else:
            all_questions = document_order(all_questions)
            if is_ans and all_questions and all(r.get("number") is None for r in all_questions):
                for k, r in enumerate(all_questions, 1):
                    r["number"] = k
        band_info = {
            "mode": "pages",
            "marker_count": None,
            "expected_count": expected_count,
            "count_mismatch": bool(expected_count and len(all_questions) != expected_count),
        }
        if not is_ans:
            report("tag", 0, len(all_questions), "تگ‌گذاری درسی و سطح سختی…")
            tag_questions(all_questions, model, progress=report)
            report("tag", len(all_questions), len(all_questions), "تگ‌گذاری انجام شد")
    _ensure_image_lists(all_questions)
    meta = {
        "source": str(pdf),
        "file": pdf.name,
        "slug": slug,
        "kind": kind,
        "model": model,
        "dpi": dpi,
        "page_count": count,
        "page_range": list(page_range) if page_range else None,
        "count": len(all_questions),
        "expected_count": expected_count,
        "marker_count": (band_info or {}).get("marker_count"),
        "count_mismatch": bool((band_info or {}).get("count_mismatch")),
        "extraction_mode": (band_info or {}).get("mode", "pages"),
        "suspect_count": sum(1 for r in all_questions if r.get("suspect")),
        "edited_count": sum(1 for r in all_questions if r.get("edited")),
        "tagged_count": sum(1 for r in all_questions if r.get("subject")),
        "pages": pages_meta,
        "questions": all_questions,
    }
    root.mkdir(parents=True, exist_ok=True)
    meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=1), encoding="utf-8")
    _update_index(store, meta)
    report("done", count, count, f"{len(all_questions)} {item_label} ذخیره شد")
    return meta


def reprocess_pages(store: Path, slug: str, pages: list[int], model: str | None = None,
                    concurrency: int = DEFAULT_CONCURRENCY, progress=None,
                    use_textlayer: bool = True) -> dict:
    """Re-extract only the given pages (0-based) of an already stored exam and
    merge the results back into its meta. Returns the updated meta."""
    def report(stage: str, done: int, total: int, msg: str = ""):
        if progress:
            progress(stage, done, total, msg)

    root = store / slug
    meta = json.loads((root / "meta.json").read_text(encoding="utf-8"))
    kind = meta.get("kind", "exam")
    is_ans = kind == "answers"
    item_label = "پاسخ" if is_ans else "سوال"
    model = model or meta.get("model", DEFAULT_MODEL)
    pdf = Path(meta["source"])
    pages_dir = root / "pages"
    want = sorted(set(pages))

    # render any missing page images first
    for p in want:
        if not (pages_dir / f"page-{p:04d}.jpg").is_file():
            report("render", 0, 0, f"رندر صفحهٔ {p + 1}…")
            render_pages(pdf, pages_dir, meta.get("dpi", DEFAULT_DPI), first=p + 1, last=p + 1)

    all_indices = sorted(int(p.stem.split("-")[1]) for p in pages_dir.glob("page-*.jpg"))
    if set(want) == set(all_indices):
        band = preprocess_bands(pdf, root, pages_dir, all_indices,
                                meta.get("expected_count"), model, is_ans,
                                concurrency, report,
                                visual=pdf_is_text_based(pdf))
        if band is not None:
            records, band_pages, info = band
            records = document_order(records)
            for k, r in enumerate(records, 1):
                r["number"] = k
            _ensure_image_lists(records)
            meta["questions"] = records
            meta["count"] = len(records)
            meta["marker_count"] = info.get("marker_count")
            meta["count_mismatch"] = info.get("count_mismatch")
            meta["extraction_mode"] = info.get("mode", "markers")
            meta["suspect_count"] = sum(1 for r in records if r.get("suspect"))
            meta["pages"] = band_pages
            (root / "meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=1),
                                            encoding="utf-8")
            _update_index(store, meta)
            report("done", len(records), len(records),
                   f"{len(records)} {item_label} ذخیره شد")
            return meta

    workers = max(1, min(concurrency, len(want)))
    report("extract", 0, len(want), f"استخراج دوبارهٔ {len(want)} صفحه…")
    new: dict[int, list[dict]] = {}
    pmeta: dict[int, dict] = {}

    def one(p: int) -> None:
        recs, pm = _page_records(pdf, pages_dir / f"page-{p:04d}.jpg", p,
                                 root, model, is_ans, use_textlayer,
                                 expected_total=meta.get("expected_count"))
        new[p] = recs
        pmeta[p] = pm

    if workers == 1:
        for k, p in enumerate(want):
            one(p)
            report("extract", k + 1, len(want), f"صفحه {p + 1} استخراج شد")
    else:
        from concurrent.futures import ThreadPoolExecutor, as_completed

        with ThreadPoolExecutor(max_workers=workers) as ex:
            futs = {ex.submit(one, p): p for p in want}
            done = 0
            for fut in as_completed(futs):
                done += 1
                report("extract", done, len(want), f"{done} از {len(want)} صفحه استخراج شد")

    # rebuild the question list: kept pages in stored order, re-extracted pages
    # in model order, then re-fold continuations across the whole sequence
    pages_set = set(want)
    kept: dict[int, list[dict]] = {}
    for r in meta.get("questions", []):
        if r.get("page") not in pages_set:
            kept.setdefault(r["page"], []).append(r)
    seq: list[dict] = []
    for pg in sorted(set(kept) | pages_set):
        seq.extend(kept.get(pg, []))
        seq.extend(new.get(pg, []))
    folded: list[dict] = []
    for r in seq:
        if r.get("continuation"):
            if folded and r.get("explanation"):
                last = folded[-1]
                last["explanation"] = (last.get("explanation", "") + "\n"
                                       + r["explanation"]).strip()
            continue
        folded.append(r)
    if is_ans and folded and all(r.get("number") is None for r in folded):
        for k, r in enumerate(folded, 1):
            r["number"] = k
    if meta.get("expected_count"):
        folded = renumber_sequential(folded)
    else:
        folded = document_order(folded)
    _ensure_image_lists(folded)

    meta["questions"] = folded
    meta["count"] = len(folded)
    meta["suspect_count"] = sum(1 for r in folded if r.get("suspect"))
    for p in meta.get("pages", []):
        if p["page"] in pages_set:
            p["count"] = pmeta.get(p["page"], {}).get("count", p.get("count", 0))
            err = pmeta.get(p["page"], {}).get("error")
            if err:
                p["error"] = err
            else:
                p.pop("error", None)

    (root / "meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=1),
                                    encoding="utf-8")
    _update_index(store, meta)
    failed = [p["page"] for p in meta.get("pages", []) if p.get("error")]
    report("done", len(want), len(want),
           f"{len(folded)} {item_label} ذخیره شد" +
           (f"؛ خطا در صفحه‌های {', '.join(str(p + 1) for p in failed)}" if failed else ""))
    return meta


def _update_index(store: Path, meta: dict) -> None:
    store.mkdir(parents=True, exist_ok=True)
    index_path = store / "index.json"
    index = []
    if index_path.is_file():
        try:
            index = json.loads(index_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            index = []
    index = [e for e in index if e.get("slug") != meta["slug"]]
    index.append({
        "slug": meta["slug"],
        "file": meta["file"],
        "source": meta["source"],
        "kind": meta.get("kind", "exam"),
        "count": meta.get("count", 0),
        "expected_count": meta.get("expected_count"),
        "marker_count": meta.get("marker_count"),
        "count_mismatch": bool(meta.get("count_mismatch")),
        "suspect_count": meta.get("suspect_count", 0),
        "edited_count": meta.get("edited_count", 0),
        "page_count": meta.get("page_count", 0),
    })
    index.sort(key=lambda e: e["slug"])
    index_path.write_text(json.dumps(index, ensure_ascii=False, indent=1), encoding="utf-8")


def load_index(store: Path) -> list[dict]:
    index_path = store / "index.json"
    if not index_path.is_file():
        return []
    try:
        index = json.loads(index_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return []
    # drop stale entries whose store directory is gone (deleted by hand etc.)
    return [e for e in index if (store / e.get("slug", "") / "meta.json").is_file()]


def load_meta(store: Path, slug: str) -> dict:
    path = store / slug / "meta.json"
    if not path.is_file():
        raise QPrepError(f"no such processed exam: {slug}")
    return json.loads(path.read_text(encoding="utf-8"))


def _figure_paths(q: dict) -> list[str]:
    imgs = q.get("figure_images")
    if not isinstance(imgs, list):
        imgs = []
    single = q.get("figure_image")
    if single and single not in imgs:
        imgs.insert(0, single)
    q["figure_images"] = imgs
    return imgs


def _sync_figure_paths(q: dict) -> list[str]:
    imgs = q.get("figure_images")
    if not isinstance(imgs, list):
        imgs = _figure_paths(q)
    q["figure_image"] = imgs[0] if imgs else None
    q["has_figure"] = bool(imgs)
    return imgs


def _mark_question_edited(q: dict, meta: dict) -> None:
    import datetime

    q["edited"] = True
    q["figure_edited"] = True
    q["edited_at"] = datetime.datetime.now().isoformat(timespec="seconds")
    q.pop("suspect", None)
    q.pop("warnings", None)
    meta["suspect_count"] = sum(1 for r in meta.get("questions", []) if r.get("suspect"))
    meta["edited_count"] = sum(1 for r in meta.get("questions", []) if r.get("edited"))


def _save_meta(store: Path, slug: str, meta: dict) -> None:
    (store / slug / "meta.json").write_text(
        json.dumps(meta, ensure_ascii=False, indent=1), encoding="utf-8")
    _update_index(store, meta)


def add_figure_image(store: Path, slug: str, page: int, number: int,
                     png_b64: str) -> dict:
    """Append a user-cropped image to a question's ``figure_images`` list."""
    import base64
    from PIL import Image

    meta, q = _load_question_for_edit(store, slug, page, number)
    try:
        data = base64.b64decode(png_b64.split(",", 1)[-1])
    except Exception as e:  # noqa: BLE001
        raise QPrepError(f"invalid image data: {e}")
    if len(data) < 100:
        raise QPrepError("empty image")

    imgs = _figure_paths(q)
    k = 1
    while True:
        name = f"figures/q{number:03d}_p{page:04d}_a{k}.jpg"
        if name not in imgs and not (store / slug / name).exists():
            break
        k += 1
    out = store / slug / name
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_suffix(".png")
    tmp.write_bytes(data)
    with Image.open(tmp) as im:
        im.convert("RGB").save(out, quality=92)
    tmp.unlink(missing_ok=True)

    imgs.append(name)
    _sync_figure_paths(q)
    _mark_question_edited(q, meta)
    _save_meta(store, slug, meta)
    return q


def delete_figure_image(store: Path, slug: str, page: int, number: int,
                        rel: str) -> dict:
    """Remove one image from a question's gallery (and its file if unused)."""
    meta, q = _load_question_for_edit(store, slug, page, number)
    imgs = _figure_paths(q)
    if rel not in imgs:
        raise QPrepError("image not found")
    imgs.remove(rel)
    _sync_figure_paths(q)
    still_used = any(
        rel in (r.get("figure_images") or []) or r.get("figure_image") == rel
        for r in meta.get("questions", []))
    if not still_used:
        path = store / slug / rel
        if path.is_file():
            path.unlink()
    _mark_question_edited(q, meta)
    _save_meta(store, slug, meta)
    return q


def recrop_figure(store: Path, slug: str, page: int, number: int,
                  bbox: list[float]) -> dict:
    """Re-crop the figure of a question from its page image using a normalized
    [x0,y0,x1,y1] box (0..1) supplied by the user. Replaces the figure image and
    records the new box, marking the question as human-edited."""
    from PIL import Image

    if not bbox or len(bbox) != 4:
        raise QPrepError("figure bbox must be [x0,y0,x1,y1]")
    meta = load_meta(store, slug)
    q = find_question(meta, page, number)
    if q is None:
        raise QPrepError(f"question {number} on page {page} not found in {slug}")

    page_rel = q.get("page_image") or f"pages/page-{page:04d}.jpg"
    page_path = store / slug / page_rel
    if not page_path.is_file():
        raise QPrepError(f"page image missing: {page_rel}")

    try:
        x0, y0, x1, y1 = (max(0.0, min(1.0, float(v))) for v in bbox)
    except (TypeError, ValueError):
        raise QPrepError("figure bbox values must be numbers")
    if x1 - x0 < 0.01 or y1 - y0 < 0.01:
        raise QPrepError("figure bbox too small")

    with Image.open(page_path) as im:
        W, H = im.size
        box = (int(x0 * W), int(y0 * H), int(x1 * W), int(y1 * H))
        if box[2] - box[0] < 8 or box[3] - box[1] < 8:
            raise QPrepError("figure bbox too small")
        name = q.get("figure_image", f"figures/q{number:03d}_p{page:04d}.jpg")
        out = store / slug / name
        out.parent.mkdir(parents=True, exist_ok=True)
        im.crop(box).save(out, quality=92)

    q["figure_bbox"] = [round(x0, 4), round(y0, 4), round(x1, 4), round(y1, 4)]
    imgs = _figure_paths(q)
    if name not in imgs:
        imgs.insert(0, name)
    _sync_figure_paths(q)
    _mark_question_edited(q, meta)
    _save_meta(store, slug, meta)
    return q


def _load_question_for_edit(store: Path, slug: str, page: int, number: int):
    meta = load_meta(store, slug)
    q = find_question(meta, page, number)
    if q is None:
        raise QPrepError(f"question {number} on page {page} not found in {slug}")
    return meta, q


def edit_figure_pixels(store: Path, slug: str, page: int, number: int,
                       ops: list[dict], reset_base: bool = False,
                       index: int = 0) -> dict:
    """Apply white-out edits to a question's figure image.

    ``ops`` is a list of shapes in normalized (0..1) coordinates of the *current*
    figure image: ``{"type":"rect","x0","y0","x1","y1"}`` or
    ``{"type":"path","r": radius_frac, "points":[[x,y],...]}``. Everything is
    painted white. ``reset_base`` re-crops the figure from the page first.
    """
    from PIL import Image, ImageDraw

    meta, q = _load_question_for_edit(store, slug, page, number)

    imgs = _figure_paths(q)
    if 0 <= index < len(imgs):
        name = imgs[index]
    elif imgs:
        name = imgs[0]
    else:
        name = None
    fig_path = store / slug / name if name else None

    if reset_base or not fig_path or not fig_path.is_file():
        # rebuild from the page using the stored bbox
        bbox = q.get("figure_bbox")
        if not bbox:
            raise QPrepError("no figure bbox to rebuild from")
        page_path = store / slug / (q.get("page_image") or f"pages/page-{page:04d}.jpg")
        if not page_path.is_file():
            raise QPrepError("page image missing")
        with Image.open(page_path) as im:
            W, H = im.size
            x0, y0, x1, y1 = (float(v) for v in bbox)
            fig = im.crop((int(x0 * W), int(y0 * H), int(x1 * W), int(y1 * H))).convert("RGB")
        name = name or f"figures/q{number:03d}_p{page:04d}.jpg"
        fig_path = store / slug / name
    else:
        fig = Image.open(fig_path).convert("RGB")

    d = ImageDraw.Draw(fig)
    fw, fh = fig.size
    for op in ops or []:
        kind = op.get("type")
        if kind == "rect":
            try:
                x0, y0, x1, y1 = (float(op[k]) for k in ("x0", "y0", "x1", "y1"))
            except (KeyError, TypeError, ValueError):
                continue
            box = (int(x0 * fw), int(y0 * fh), int(x1 * fw), int(y1 * fh))
            if box[2] > box[0] and box[3] > box[1]:
                d.rectangle(box, fill="white")
        elif kind == "path":
            pts = [(int(px * fw), int(py * fh)) for px, py in op.get("points", [])]
            r = max(2, int(float(op.get("r", 0.01)) * fw))
            for (cx, cy) in pts:
                d.ellipse((cx - r, cy - r, cx + r, cy + r), fill="white")
            if len(pts) > 1:
                d.line(pts, fill="white", width=2 * r, joint="curve")

    fig_path.parent.mkdir(parents=True, exist_ok=True)
    fig.save(fig_path, quality=92)

    if name not in imgs:
        imgs.insert(0, name)
    _sync_figure_paths(q)
    _mark_question_edited(q, meta)
    _save_meta(store, slug, meta)
    return q


def replace_figure_image(store: Path, slug: str, page: int, number: int,
                         png_b64: str, index: int = 0) -> dict:
    """Replace (or add) one image in a question's gallery from a UI crop."""
    import base64

    meta, q = _load_question_for_edit(store, slug, page, number)
    try:
        data = base64.b64decode(png_b64.split(",", 1)[-1])
    except Exception as e:  # noqa: BLE001
        raise QPrepError(f"invalid image data: {e}")
    if len(data) < 100:
        raise QPrepError("empty image")

    imgs = _figure_paths(q)
    if 0 <= index < len(imgs):
        name = imgs[index]
    elif imgs:
        name = imgs[0]
    else:
        name = f"figures/q{number:03d}_p{page:04d}.jpg"
    out = store / slug / name
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_suffix(".png")
    tmp.write_bytes(data)

    from PIL import Image

    with Image.open(tmp) as im:
        im.convert("RGB").save(out, quality=92)
    tmp.unlink(missing_ok=True)

    if name not in imgs:
        imgs.insert(0, name)
    _sync_figure_paths(q)
    _mark_question_edited(q, meta)
    _save_meta(store, slug, meta)
    return q


def _rewrite_index_without(store: Path, slug: str) -> None:
    index_path = store / "index.json"
    if not index_path.is_file():
        return
    try:
        index = json.loads(index_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        index = []
    index = [e for e in index if e.get("slug") != slug]
    index_path.write_text(json.dumps(index, ensure_ascii=False, indent=1), encoding="utf-8")


def delete_exam(store: Path, slug: str) -> None:
    """Remove a processed exam (its folder and its index entry)."""
    if not slug or "/" in slug or ".." in slug:
        raise QPrepError(f"invalid slug: {slug!r}")
    root = store / slug
    if not root.is_dir():
        raise QPrepError(f"no such processed exam: {slug}")
    shutil.rmtree(root)
    _rewrite_index_without(store, slug)


def find_question(meta: dict, page: int, number: int) -> dict | None:
    """Locate a question record by (page, number)."""
    for q in meta.get("questions", []):
        if q.get("page") == page and q.get("number") == number:
            return q
    return None


def save_question_edit(store: Path, slug: str, page: int, number: int,
                       text: str | None = None,
                       options: list[str] | None = None,
                       explanation: str | None = None,
                       correct: int | None = None,
                       reset: bool = False) -> dict:
    """Apply a human edit to one question and persist meta.json.

    Records ``edited=True`` (with a timestamp) so the review is visible later.
    Because a human has reviewed the question, any automated ``suspect`` flag is
    cleared. With ``reset=True`` the stored record's text/options are cleared of
    the edit marker (still keeps the current values). Answer-sheet records also
    accept ``explanation`` and ``correct`` (1..4).
    """
    import datetime

    meta = load_meta(store, slug)
    q = find_question(meta, page, number)
    if q is None:
        raise QPrepError(f"question {number} on page {page} not found in {slug}")

    if text is not None:
        q["text"] = text
    if options is not None:
        q["options"] = options
    if explanation is not None:
        q["explanation"] = explanation
    if correct is not None:
        c = _parse_correct(correct)
        if c is None:
            raise QPrepError("correct option must be 1..4")
        q["correct"] = c

    q["edited"] = not reset
    if reset:
        q.pop("edited_at", None)
    else:
        q["edited_at"] = datetime.datetime.now().isoformat(timespec="seconds")
    # human review resolves the automated suspicion
    if not reset:
        q.pop("suspect", None)
        q.pop("warnings", None)

    meta["suspect_count"] = sum(1 for r in meta.get("questions", []) if r.get("suspect"))
    meta["edited_count"] = sum(1 for r in meta.get("questions", []) if r.get("edited"))
    path = store / slug / "meta.json"
    path.write_text(json.dumps(meta, ensure_ascii=False, indent=1), encoding="utf-8")
    _update_index(store, meta)
    return q


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def cmd_process(args) -> int:
    pdf = Path(args.pdf)
    if not pdf.is_file():
        print(f"error: no such file: {pdf}", file=sys.stderr)
        return 1

    def progress(stage, done, total, msg):
        print(f"[{stage}] {msg}", file=sys.stderr)

    try:
        page_range = None
        if getattr(args, "first", None) or getattr(args, "last", None):
            page_range = (args.first or 1, args.last or 10 ** 9)
        meta = preprocess(pdf, Path(args.store), model=args.model, dpi=args.dpi,
                          force=args.force, progress=progress, use_textlayer=not args.no_textlayer,
                          concurrency=args.concurrency, kind=args.kind,
                          page_range=page_range,
                          expected_count=getattr(args, "count", None))
    except QPrepError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    label = "پاسخ" if args.kind == "answers" else "سوال"
    print(f"[qprep] {meta['slug']}: {meta['count']} {label} "
          f"({meta.get('suspect_count', 0)} مشکوک) در {Path(args.store) / meta['slug']}")
    return 0


def cmd_list(args) -> int:
    index = load_index(Path(args.store))
    if not index:
        print("(هیچ آزمون پیش‌پردازش‌شده‌ای نیست)")
        return 0
    for e in index:
        sus = e.get("suspect_count", 0)
        tag = f" ({sus} مشکوک)" if sus else ""
        print(f"{e['slug']:30} {e['count']:3} سوال / {e['page_count']:3} صفحه{tag}  ({e['file']})")
    return 0


def cmd_show(args) -> int:
    meta = load_meta(Path(args.store), args.slug)
    kind = " (پاسخ‌نامه)" if meta.get("kind") == "answers" else ""
    print(f"{meta['file']}: {meta['count']} {('پاسخ' if kind else 'سوال')} ({meta.get('suspect_count', 0)} مشکوک){kind}")
    for q in meta["questions"]:
        if kind:
            corr = f" گزینه={q.get('correct')}" if q.get("correct") else ""
            fig = " +شکل" if q.get("has_figure") else ""
            print(f"  پاسخ {q['number']} (صفحه {q['page'] + 1}){corr}{fig}: {q.get('explanation', '')[:70]}")
            continue
        fig = " +شکل" if q.get("has_figure") else ""
        flag = " ⚠مشکوک" if q.get("suspect") else ""
        print(f"  سوال {q['number']} (صفحه {q['page'] + 1}){fig}{flag}: {q['text'][:70]}")
        for w in q.get("warnings", []):
            print(f"      - {w}")
    return 0


def cmd_delete(args) -> int:
    store = Path(args.store)
    try:
        if not args.yes:
            print(f"about to delete {store / args.slug}  (pass --yes to confirm)", file=sys.stderr)
            return 1
        delete_exam(store, args.slug)
    except QPrepError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    print(f"[qprep] deleted {args.slug}")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(prog="qprep", description="preprocess exam PDFs into a reusable question store")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("process", help="preprocess a PDF")
    p.add_argument("pdf", type=Path)
    p.add_argument("-o", "--store", default=str(DEFAULT_STORE))
    p.add_argument("--model", default=DEFAULT_MODEL)
    p.add_argument("--dpi", type=int, default=DEFAULT_DPI)
    p.add_argument("--force", action="store_true", help="reprocess even if already stored")
    p.add_argument("--no-textlayer", action="store_true", help="skip the PDF text-layer cross-check")
    p.add_argument("--kind", choices=("exam", "answers"), default="exam",
                   help="exam = question paper, answers = answer sheet")
    p.add_argument("--count", type=int, default=None,
                   help="expected number of questions (enables marker-guided bands)")
    p.add_argument("--first", type=int, default=None, metavar="N",
                   help="first page to process (1-based, default 1)")
    p.add_argument("--last", type=int, default=None, metavar="N",
                   help="last page to process (default: last page)")
    p.add_argument("-j", "--concurrency", type=int, default=DEFAULT_CONCURRENCY,
                   help=f"pages processed in parallel (default {DEFAULT_CONCURRENCY})")
    p.set_defaults(func=cmd_process)

    p = sub.add_parser("list", help="list processed exams")
    p.add_argument("-o", "--store", default=str(DEFAULT_STORE))
    p.set_defaults(func=cmd_list)

    p = sub.add_parser("show", help="show questions of a processed exam")
    p.add_argument("slug")
    p.add_argument("-o", "--store", default=str(DEFAULT_STORE))
    p.set_defaults(func=cmd_show)

    p = sub.add_parser("delete", help="delete a processed exam from the store")
    p.add_argument("slug")
    p.add_argument("-o", "--store", default=str(DEFAULT_STORE))
    p.add_argument("-y", "--yes", action="store_true", help="confirm deletion")
    p.set_defaults(func=cmd_delete)

    args = ap.parse_args()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
