#!/usr/bin/env python3
"""exam_builder - compose a new exam (docx/HTML) from stored questions.

Reads questions from one or more processed exams in the qprep store and writes
a document in which the statement, options and figure images are laid out in
RTL order. LaTeX formulas are converted to native Word equations (OMML) via the
bundled KaTeX + mathml2omml Node helpers, so the .docx is fully editable and
copyable inside Word.

The UI uses build_docx()/build_html() directly; there is no separate CLI
requirement, but build_from_store() is importable.
"""

from __future__ import annotations

import json
import random
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import zipfile
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
LATEX2OMML_JS = HERE / "tools" / "latex2omml.js"

# LaTeX math spans inside a statement: $...$ or $$...$$
_MATH_SPAN = re.compile(r"\$\$(.+?)\$\$|\$(.+?)\$", re.S)


class BuildError(RuntimeError):
    pass


# ---------------------------------------------------------------------------
# LaTeX -> OMML (batch, via node)
# ---------------------------------------------------------------------------


def _node_bin() -> str:
    return shutil.which("node") or "node"


_M_T_TAG = re.compile(r"<(/?)m:t(?:\s[^>]*)?>")
_OMML_TAG = re.compile(r"</?(?:[mw]):[^>]*>")


def _sanitize_omml(s: str) -> str:
    """Escape raw <, >, & inside <m:t> text; XML requires them escaped.

    Nesting-aware: keeps structural OMML tags intact even when they appear
    between the m:t markers, and only escapes the loose text between them.
    """
    import html

    def esc_chunk(chunk: str) -> str:
        # escape text around structural m:/w: tags inside the chunk
        out: list[str] = []
        pos = 0
        for t in _OMML_TAG.finditer(chunk):
            out.append(html.escape(chunk[pos:t.start()], quote=False))
            out.append(t.group(0))
            pos = t.end()
        out.append(html.escape(chunk[pos:], quote=False))
        return "".join(out)

    parts: list[str] = []
    pos = 0
    depth = 0
    for m in _M_T_TAG.finditer(s):
        between = s[pos:m.start()]
        if between:
            parts.append(esc_chunk(between) if depth else between)
        parts.append(m.group(0))
        depth = max(0, depth + (-1 if m.group(1) else 1))
        pos = m.end()
    tail = s[pos:]
    if tail:
        parts.append(esc_chunk(tail) if depth else tail)
    return "".join(parts)


def latex_to_omml_batch(latex_list: list[str]) -> list[str | None]:
    """Convert many LaTeX strings to OMML in one node call."""
    if not latex_list:
        return []
    if not LATEX2OMML_JS.is_file():
        return [None] * len(latex_list)
    payload = json.dumps({"items": latex_list}, ensure_ascii=False)
    try:
        proc = subprocess.run(
            [_node_bin(), str(LATEX2OMML_JS)],
            input=payload.encode("utf-8"), capture_output=True, timeout=120,
        )
    except (OSError, subprocess.TimeoutExpired):
        return [None] * len(latex_list)
    try:
        data = json.loads(proc.stdout.decode("utf-8", "replace"))
        items = data.get("items", [])
    except json.JSONDecodeError:
        return [None] * len(latex_list)
    items = list(items) + [None] * (len(latex_list) - len(items))

    def ok(x):
        if not x:
            return None
        x = _sanitize_omml(x)
        try:
            import xml.etree.ElementTree as ET

            ET.fromstring(x)
        except ET.ParseError:
            return None  # broken OMML -> fall back to raw latex in the docx
        return x

    return [ok(x) for x in items[: len(latex_list)]]


# ---------------------------------------------------------------------------
# split a mixed Persian/LaTeX string into runs
# ---------------------------------------------------------------------------


def split_math(text: str) -> list[tuple[str, str]]:
    """Return a list of ('text', s) / ('math', latex) segments."""
    out: list[tuple[str, str]] = []
    pos = 0
    for m in _MATH_SPAN.finditer(text):
        if m.start() > pos:
            out.append(("text", text[pos:m.start()]))
        latex = m.group(1) if m.group(1) is not None else m.group(2)
        out.append(("math", latex.strip()))
        pos = m.end()
    if pos < len(text):
        out.append(("text", text[pos:]))
    return out or [("text", text)]


def collect_latex(questions: list[dict]) -> list[str]:
    """All LaTeX snippets used by the given questions (for one batch convert)."""
    seen: list[str] = []
    for q in questions:
        sources = [q.get("text", ""), q.get("explanation", "")] + list(q.get("options") or [])
        for src in sources:
            for kind, val in split_math(src or ""):
                if kind == "math":
                    seen.append(val)
    return seen


_MISSING = float("inf")


def _doc_key(q: dict):
    """Sort key that follows the PDF layout, not the printed question number."""
    bbox = q.get("question_bbox")
    if isinstance(bbox, (list, tuple)) and len(bbox) == 4:
        try:
            return (q.get("page", 0), float(bbox[1]), -float(bbox[0]))
        except (TypeError, ValueError):
            pass
    return (q.get("page", 0), _MISSING, 0.0)


class MatchError(BuildError):
    """Answer matching needs user confirmation before a build can continue."""

    def __init__(self, message: str, issues: list[dict]):
        super().__init__(message)
        self.issues = issues


class NoQuestionError(BuildError):
    """Only answer-sheet items were selected (legacy answer-only build)."""


def _item_id(slug: str, idx: int) -> str:
    return f"{slug}#{idx}"


def resolve_build_items(store: Path, selections: list[dict]):
    """Resolve selections into build items, split into questions and answers.

    Returns ``(items, by_id, question_items, answer_items)``. Each item keeps the
    original source question plus the fields needed to shuffle and print it.
    """
    metas: dict[str, dict] = {}
    items: dict[str, dict] = {}
    order: list[str] = []
    for sel in selections:
        slug = str(sel.get("slug") or "")
        if not slug:
            raise BuildError("selection is missing slug")
        if slug not in metas:
            path = store / slug / "meta.json"
            if not path.is_file():
                raise BuildError(f"no such processed exam: {slug}")
            metas[slug] = json.loads(path.read_text(encoding="utf-8"))
        meta = metas[slug]
        questions = meta.get("questions") or []
        try:
            page = int(sel.get("page"))
        except (TypeError, ValueError):
            raise BuildError(f"selection for {slug} is missing page")
        number = sel.get("number")
        try:
            number = int(number) if number is not None and number != "" else None
        except (TypeError, ValueError):
            number = None

        q = None
        idx = None
        raw_idx = sel.get("idx")
        if isinstance(raw_idx, int) and 0 <= raw_idx < len(questions):
            cand = questions[raw_idx]
            num_ok = number is None or cand.get("number") == number
            if cand.get("page") == page and num_ok:
                q, idx = cand, raw_idx
        if q is None and number is not None:
            for j, cand in enumerate(questions):
                if cand.get("page") == page and cand.get("number") == number:
                    q, idx = cand, j
                    break
        if q is None:
            raise BuildError(f"question {number} on page {page} not found in {slug}")

        iid = _item_id(slug, idx)
        if iid in items:
            continue
        item = {
            "id": iid,
            "slug": slug,
            "idx": idx,
            "kind": meta.get("kind", "exam"),
            "base": store / slug,
            "page": page,
            "number": q.get("number"),
            "text": q.get("text", "") or "",
            "options": [_strip_option_label(o) for o in (q.get("options") or [])],
            "explanation": q.get("explanation", "") or "",
            "correct": q.get("correct"),
            "question_bbox": q.get("question_bbox"),
            "figure_image": q.get("figure_image"),
            "answer_figure_image": None,
            "answer_item_id": None,
            "match_status": None,
        }
        items[iid] = item
        order.append(iid)

    resolved = [items[i] for i in order]
    questions = [it for it in resolved if it["kind"] != "answers"]
    answers = [it for it in resolved if it["kind"] == "answers"]
    return resolved, items, questions, answers


def _answer_candidates(answer_items: list[dict]) -> dict[int, list[dict]]:
    by_number: dict[int, list[dict]] = {}
    for item in answer_items:
        if item.get("number") is None:
            continue
        try:
            num = int(item["number"])
        except (TypeError, ValueError):
            continue
        by_number.setdefault(num, []).append(item)
    return by_number


def match_answers(question_items: list[dict], answer_items: list[dict],
                  overrides: dict[str, str | None] | None = None) -> list[dict]:
    """Attach answer-sheet records to questions and return unresolved issues.

    ``overrides`` maps a question item id to an answer item id (or None to
    explicitly leave it without an answer). Without an override the printed
    question number is used; a unique match wins, a duplicate is ambiguous.
    """
    overrides = overrides or {}
    by_id = {a["id"]: a for a in answer_items}
    by_number = _answer_candidates(answer_items)
    number_counts: dict[int, int] = {}
    for q in question_items:
        if q.get("number") is not None:
            try:
                n = int(q["number"])
            except (TypeError, ValueError):
                continue
            number_counts[n] = number_counts.get(n, 0) + 1
    issues: list[dict] = []
    for q in question_items:
        matched = None
        candidates: list[dict] = []
        explicit = q["id"] in overrides
        reason = None
        if explicit:
            aid = overrides[q["id"]]
            if aid is None:
                reason = "no-answer-selected"
            else:
                matched = by_id.get(aid)
                if matched is None:
                    reason = "answer-not-found"
        elif q.get("number") is not None:
            try:
                num = int(q["number"])
                candidates = by_number.get(num, [])
            except (TypeError, ValueError):
                num = None
                candidates = []
            if num is not None and number_counts.get(num, 0) > 1:
                reason = "duplicate-question-numbers"
            elif len(candidates) == 1:
                matched = candidates[0]
            elif len(candidates) > 1:
                reason = "ambiguous"
        if matched is not None:
            q["answer_item_id"] = matched["id"]
            if matched.get("correct") is not None:
                q["correct"] = matched["correct"]
            if matched.get("explanation"):
                q["explanation"] = matched["explanation"]
            if not q["options"] and matched.get("options"):
                q["options"] = matched["options"]
            q["answer_figure_image"] = matched.get("figure_image")
            q["match_status"] = "matched"
            continue
        q["answer_item_id"] = None
        if not explicit and (q.get("explanation") or q.get("correct") is not None):
            q["match_status"] = "self"
            continue
        q["match_status"] = "unmatched"
        issues.append({
            "question": q["id"],
            "number": q.get("number"),
            "reason": reason or "no-answer",
            "candidates": [c["id"] for c in candidates],
        })
    return issues


def _to_ascii_digits(s: str) -> str:
    return str(s).translate(str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789"))


def _option_lock_reason(options: list[str]) -> str | None:
    """Why an option list should not be shuffled (or None when it is safe)."""
    if len(options) < 2:
        return "fewer than two options"
    for opt in options:
        norm = re.sub(r"[\s\u200c\u200e\u200f]+", "", opt or "")
        if norm in {"هیچکدام", "هیچیک", "هیچکدامازموارد", "هیچکدامازگزینهها",
                    "همهموارد", "همهمورد", "همهٔموارد"}:
            return "contains a none/all option"
    nums: list[float] = []
    for opt in options:
        s = _to_ascii_digits(opt or "").replace("$", "").replace("٬", "")
        s = s.replace(",", "").replace("٫", ".").replace("−", "-").replace(" ", "")
        try:
            nums.append(float(s))
        except ValueError:
            return None
    if nums == sorted(nums) or nums == sorted(nums, reverse=True):
        return "numeric options are ordered"
    return None


_DEPENDENT_RE = re.compile(
    r"(?:سوال|سؤال)\s*(?:قبل|قبلی|بالا|پیش)|"
    r"(?:متن|شکل)\s*(?:مشترک|زیر)|"
    r"با\s*توجه\s*به\s*(?:متن|شکل)\s*زیر|"
    r"در\s*ادامه"
)


def _dependent_on_prev(item: dict, prev: dict | None) -> bool:
    if not prev or item["slug"] != prev["slug"]:
        return False
    if item.get("number") is None or prev.get("number") is None:
        return False
    try:
        if abs(int(item["number"]) - int(prev["number"])) != 1:
            return False
    except (TypeError, ValueError):
        return False
    return bool(_DEPENDENT_RE.search(item.get("text", "") or ""))


def make_variants(items: list[dict], count: int = 4, seed: int | None = None,
                  shuffle_questions: bool = True, shuffle_options: bool = True,
                  locked_ids: set[str] | None = None) -> tuple[list[dict], int]:
    """Build ``count`` distinct question/option permutations.

    Consecutive questions that refer to a previous question or shared passage are
    kept together; ``locked_ids`` can force any item to stay next to its
    predecessor.
    """
    count = max(1, int(count or 1))
    if seed is None:
        seed = secrets.randbits(32)
    else:
        seed = int(seed)
    rng = random.Random(seed)
    locked_ids = set(locked_ids or [])
    if count > 1 and not shuffle_questions and not shuffle_options:
        raise BuildError("برای ساخت چند نسخه متفاوت، درهم‌ریزی سوال یا گزینه را روشن کن")

    blocks: list[list[dict]] = []
    prev = None
    for item in items:
        if blocks and (item["id"] in locked_ids or _dependent_on_prev(item, prev)):
            blocks[-1].append(item)
        else:
            blocks.append([item])
        prev = item

    lock_reasons = {it["id"]: _option_lock_reason(_item_options(it)) for it in items}

    def fresh_perms() -> dict[str, list[int]]:
        perms: dict[str, list[int]] = {}
        for it in items:
            n = len(_item_options(it))
            identity = list(range(n))
            if n <= 1 or not shuffle_options or lock_reasons[it["id"]]:
                perms[it["id"]] = identity
                continue
            perm = identity[:]
            for _ in range(30):
                rng.shuffle(perm)
                if perm != identity:
                    break
            perms[it["id"]] = perm
        return perms

    variants: list[dict] = []
    seen: set[tuple] = set()
    for vi in range(count):
        for _ in range(400):
            order_blocks = blocks[:]
            if shuffle_questions:
                rng.shuffle(order_blocks)
            order = [it["id"] for block in order_blocks for it in block]
            perms = fresh_perms()
            signature = (tuple(order), tuple(tuple(perms[i]) for i in order))
            if signature not in seen:
                seen.add(signature)
                break
        else:
            raise BuildError(
                f"ساخت {count} نسخهٔ متفاوت ممکن نشد؛ تعداد سوال/گزینه کم است"
            )
        correct: dict[str, int | None] = {}
        for it in items:
            c = it.get("correct")
            n = len(_item_options(it))
            if isinstance(c, int) and 1 <= c <= n:
                correct[it["id"]] = perms[it["id"]].index(c - 1) + 1
            else:
                correct[it["id"]] = None
        variants.append({
            "label": vi + 1,
            "order": order,
            "options": perms,
            "correct": correct,
            "option_locks": {k: v for k, v in lock_reasons.items() if v},
        })
    return variants, seed


_OPTION_REF_RE = re.compile(r"(گزینه(?:ٔ|‌|\s|\u200e|\u200f)*)([0-9۰-۹]+)")


def remap_option_refs(text: str, perm: list[int]) -> tuple[str, int]:
    """Rewrite ``گزینه ۲`` references to their position in a shuffled option list."""
    if not text or not perm:
        return text or "", 0
    changed = 0

    def repl(m: re.Match) -> str:
        nonlocal changed
        try:
            old = int(_to_ascii_digits(m.group(2)))
        except ValueError:
            return m.group(0)
        if 1 <= old <= len(perm):
            changed += 1
            return m.group(1) + _fa_digits(perm.index(old - 1) + 1)
        return m.group(0)

    return _OPTION_REF_RE.sub(repl, text), changed


def _item_options(item: dict) -> list[str]:
    return list(item.get("options") or [])


def resolve_selections(store: Path, selections: list[dict]) -> list[tuple[dict, Path, str]]:
    """Resolve UI selections to (question, store_root, kind), in PDF order.

    Sources keep the order in which they were selected by the user; inside each
    source the questions are ordered by their position in the PDF (page, then
    top-to-bottom/right-to-left), so a booklet whose printed numbers are out of
    order still comes out in reading order.
    """
    metas: dict[str, dict] = {}
    slug_order: list[str] = []
    for sel in selections:
        slug = sel["slug"]
        if slug not in metas:
            metas[slug] = json.loads((store / slug / "meta.json").read_text(encoding="utf-8"))
            slug_order.append(slug)

    out: list[tuple[dict, Path, str]] = []
    for slug in slug_order:
        meta = metas[slug]
        chosen: list[dict] = []
        for sel in selections:
            if sel["slug"] != slug:
                continue
            q = None
            idx = sel.get("idx")
            if isinstance(idx, int) and 0 <= idx < len(meta["questions"]):
                cand = meta["questions"][idx]
                num_ok = sel.get("number") is None or cand.get("number") == sel.get("number")
                if cand.get("page") == int(sel["page"]) and num_ok:
                    q = cand
            if q is None and sel.get("number") is not None:
                q = next((x for x in meta["questions"]
                          if x.get("page") == int(sel["page"]) and x.get("number") == int(sel["number"])), None)
            if q is None:
                raise BuildError(f"question {sel.get('number')} on page {sel.get('page')} not found in {slug}")
            chosen.append(q)
        chosen.sort(key=_doc_key)
        for q in chosen:
            out.append((q, store / slug, meta.get("kind", "exam")))
    return out


# ---------------------------------------------------------------------------
# DOCX
# ---------------------------------------------------------------------------


def _add_omml_paragraph_shim():
    """import-side helper so failures are clear."""
    try:
        from docx import Document  # noqa: F401
    except ImportError as e:  # pragma: no cover
        raise BuildError(f"python-docx not available: {e}")


def _set_run_rtl(run, font: str):
    from docx.oxml.ns import qn
    from docx.oxml import OxmlElement
    run.font.name = font
    rPr = run._element.get_or_add_rPr()
    rFonts = rPr.get_or_add_rFonts()
    rFonts.set(qn("w:cs"), font)
    rFonts.set(qn("w:eastAsia"), font)
    rFonts.set(qn("w:ascii"), font)
    rFonts.set(qn("w:hAnsi"), font)
    # mark the run right-to-left so Persian renders/aligns correctly
    rtl = rPr.find(qn("w:rtl"))
    if rtl is None:
        rtl = OxmlElement("w:rtl")
        rPr.append(rtl)
    rtl.set(qn("w:val"), "1")
    cs = rPr.find(qn("w:cs"))
    if cs is None:
        rPr.append(OxmlElement("w:cs"))


def _set_par_rtl(par, align_right=True):
    from docx.oxml.ns import qn
    from docx.oxml import OxmlElement
    from docx.enum.text import WD_ALIGN_PARAGRAPH

    pPr = par._element.get_or_add_pPr()
    bidi = pPr.find(qn("w:bidi"))
    if bidi is None:
        bidi = OxmlElement("w:bidi")
        # bidi must come before jc in the schema; insert near the front
        pPr.insert(0, bidi)
    bidi.set(qn("w:val"), "1")
    if align_right:
        par.alignment = WD_ALIGN_PARAGRAPH.RIGHT


def _set_document_rtl(doc):
    """Make the whole document right-to-left (section-level bidi)."""
    from docx.oxml.ns import qn
    from docx.oxml import OxmlElement

    for section in doc.sections:
        sectPr = section._sectPr
        bidi = sectPr.find(qn("w:bidi"))
        if bidi is None:
            bidi = OxmlElement("w:bidi")
            sectPr.insert(0, bidi)
        bidi.set(qn("w:val"), "1")


def _set_style_rtl(doc, font: str):
    """Set the Normal style to a right-to-left complex-script font."""
    from docx.shared import Pt
    from docx.oxml.ns import qn
    from docx.oxml import OxmlElement

    style = doc.styles["Normal"]
    style.font.name = font
    style.font.size = Pt(11)
    rPr = style.element.get_or_add_rPr()
    rFonts = rPr.get_or_add_rFonts()
    rFonts.set(qn("w:cs"), font)
    rFonts.set(qn("w:eastAsia"), font)
    rFonts.set(qn("w:ascii"), font)
    rFonts.set(qn("w:hAnsi"), font)
    if rPr.find(qn("w:rtl")) is None:
        rPr.append(OxmlElement("w:rtl"))
    pPr = style.element.get_or_add_pPr()
    if pPr.find(qn("w:bidi")) is None:
        b = OxmlElement("w:bidi")
        pPr.insert(0, b)
        b.set(qn("w:val"), "1")


def _append_omml(par, omml_xml: str):
    """Append a raw <m:oMath> element to a paragraph."""
    from docx.oxml import parse_xml
    from docx.oxml.ns import nsdecls
    xml = omml_xml
    if "xmlns:m" not in xml:
        xml = xml.replace("<m:oMath", f"<m:oMath {nsdecls('m','w')}", 1)
    el = parse_xml(xml)
    par._element.append(el)


def _add_mixed_paragraph(doc, text: str, omml_by_latex: dict, font: str, size_pt: int = 11, bold=False):
    from docx.shared import Pt
    par = doc.add_paragraph()
    _set_par_rtl(par)
    for kind, val in split_math(text or ""):
        if kind == "text" and val:
            run = par.add_run(val)
            _set_run_rtl(run, font)
            run.bold = bold
            run.font.size = Pt(size_pt)
        elif kind == "math":
            omml = omml_by_latex.get(val)
            if omml:
                _append_omml(par, omml)
            else:  # fallback: show the raw latex
                run = par.add_run(f"${val}$")
                _set_run_rtl(run, font)
                run.font.size = Pt(size_pt)
    return par


def _fa_digits(n) -> str:
    return str(n).translate(str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹"))


def _strip_option_label(s: str) -> str:
    """Drop a leading '۱)' / '(2)' label the model may have kept in an option."""
    return re.sub(r"^\s*[\(\[]?\s*(?:[1-4]|[۱-۴])\s*[\)\]]\s*", "", s or "").strip()


def build_docx(store: Path, selections: list[dict], out_path: Path,
               title: str = "آزمون", font: str = "Vazirmatn",
               start_number: int = 1) -> Path:
    """Build a .docx from selections.

    ``selections`` is a list of ``{"slug":..., "page":int, "number":int}``.
    Output numbering starts at ``start_number`` and follows the PDF order of
    the selected questions; the printed numbers in the source are ignored.
    """
    _add_omml_paragraph_shim()
    from docx import Document
    from docx.shared import Pt, Cm
    from docx.enum.text import WD_ALIGN_PARAGRAPH

    questions = resolve_selections(store, selections)
    start_number = max(1, int(start_number or 1))

    # one batch conversion of every formula
    lats = collect_latex([q for q, _, _ in questions])
    omml_items = latex_to_omml_batch(lats)
    omml_by_latex = {l: o for l, o in zip(lats, omml_items) if o}

    doc = Document()
    _set_style_rtl(doc, font)
    _set_document_rtl(doc)

    h = doc.add_heading(title, level=1)
    _set_par_rtl(h)
    for run in h.runs:
        _set_run_rtl(run, font)

    def add_figure(q: dict, base: Path):
        fig = q.get("figure_image")
        if fig and (base / fig).is_file():
            par = doc.add_paragraph()
            _set_par_rtl(par, align_right=False)
            par.alignment = WD_ALIGN_PARAGRAPH.CENTER
            run = par.add_run()
            run.add_picture(str(base / fig), width=Cm(10))

    for idx, (q, base, kind) in enumerate(questions, start=start_number):
        label = _fa_digits(idx)
        text = q.get("text", "") or ""
        options = q.get("options") or []
        explanation = q.get("explanation", "") or ""

        if kind == "answers" and not text and not options:
            # answer sheets usually store only the worked solution: the number
            # belongs on the explanation itself
            _add_mixed_paragraph(doc, f"{label}) {explanation}", omml_by_latex, font, size_pt=11, bold=False)
            add_figure(q, base)
        else:
            # statement, prefixed by the output number (Persian digits)
            _add_mixed_paragraph(doc, f"{label}) {text}", omml_by_latex, font, size_pt=11, bold=False)
            add_figure(q, base)
            # options, indented from the right (RTL)
            for oi, opt in enumerate(options, start=1):
                par = _add_mixed_paragraph(doc, f"{_fa_digits(oi)}) {_strip_option_label(opt)}", omml_by_latex, font, size_pt=10)
                par.paragraph_format.right_indent = Cm(0.6)
                par.paragraph_format.left_indent = Cm(0)
            if kind == "answers" and explanation:
                _add_mixed_paragraph(doc, explanation, omml_by_latex, font, size_pt=10)
        doc.add_paragraph("")  # spacer

    out_path.parent.mkdir(parents=True, exist_ok=True)
    doc.save(str(out_path))
    return out_path


def _add_figure_to(doc, base: Path, rel: str | None, width_cm: float = 10):
    from docx.shared import Cm
    from docx.enum.text import WD_ALIGN_PARAGRAPH

    if not rel or not (base / rel).is_file():
        return
    par = doc.add_paragraph()
    _set_par_rtl(par, align_right=False)
    par.alignment = WD_ALIGN_PARAGRAPH.CENTER
    run = par.add_run()
    run.add_picture(str(base / rel), width=Cm(width_cm))


def _new_doc(title: str, font: str):
    _add_omml_paragraph_shim()
    from docx import Document

    doc = Document()
    _set_style_rtl(doc, font)
    _set_document_rtl(doc)
    h = doc.add_heading(title, level=1)
    _set_par_rtl(h)
    for run in h.runs:
        _set_run_rtl(run, font)
    return doc


def _permuted_options(item: dict, perm: list[int] | None) -> list[str]:
    opts = _item_options(item)
    order = list(perm or range(len(opts)))
    if len(order) != len(opts):
        order = list(range(len(opts)))
    return [opts[i] for i in order]


def build_variant_docx(items_by_id: dict[str, dict], variant: dict, out_path: Path,
                       title: str, font: str, start_number: int,
                       omml_by_latex: dict[str, str]) -> Path:
    """Write one shuffled booklet (statement + figure + shuffled options)."""
    from docx.shared import Cm

    label_fa = _fa_digits(variant["label"])
    doc = _new_doc(f"{title} — نسخهٔ {label_fa}", font)

    for pos, iid in enumerate(variant["order"], start=start_number):
        item = items_by_id[iid]
        label = _fa_digits(pos)
        text = item.get("text", "") or ""
        options = _permuted_options(item, variant["options"].get(iid))
        _add_mixed_paragraph(doc, f"{label}) {text}", omml_by_latex, font, size_pt=11)
        _add_figure_to(doc, item["base"], item.get("figure_image"))
        for oi, opt in enumerate(options, start=1):
            par = _add_mixed_paragraph(
                doc, f"{_fa_digits(oi)}) {opt}", omml_by_latex, font, size_pt=10)
            par.paragraph_format.right_indent = Cm(0.6)
            par.paragraph_format.left_indent = Cm(0)
        doc.add_paragraph("")

    out_path.parent.mkdir(parents=True, exist_ok=True)
    doc.save(str(out_path))
    return out_path


def build_answer_docx(items_by_id: dict[str, dict], variant: dict, out_path: Path,
                      title: str, font: str, start_number: int,
                      omml_by_latex: dict[str, str]) -> tuple[Path, list[dict]]:
    """Write the descriptive answer sheet aligned with one variant's order."""
    from docx.shared import Cm

    doc = _new_doc(f"{title} — پاسخ‌نامهٔ تشریحی (نسخهٔ {_fa_digits(variant['label'])})", font)
    remapped: list[dict] = []

    for pos, iid in enumerate(variant["order"], start=start_number):
        item = items_by_id[iid]
        label = _fa_digits(pos)
        options = _permuted_options(item, variant["options"].get(iid))
        correct = variant["correct"].get(iid)
        explanation, changed = remap_option_refs(item.get("explanation", ""),
                                                  variant["options"].get(iid) or [])
        if changed:
            remapped.append({"id": iid, "refs": changed})

        text = item.get("text", "") or ""
        if text:
            _add_mixed_paragraph(doc, f"{label}) {text}", omml_by_latex, font, size_pt=11)
        else:
            _add_mixed_paragraph(doc, f"{label})", omml_by_latex, font, size_pt=11, bold=True)
        _add_figure_to(doc, item["base"], item.get("figure_image"))

        for oi, opt in enumerate(options, start=1):
            par = _add_mixed_paragraph(
                doc, f"{_fa_digits(oi)}) {opt}", omml_by_latex, font, size_pt=10,
                bold=(oi == correct))
            par.paragraph_format.right_indent = Cm(0.6)
            par.paragraph_format.left_indent = Cm(0)

        if correct is not None:
            _add_mixed_paragraph(doc, f"گزینهٔ صحیح: {_fa_digits(correct)}",
                                 omml_by_latex, font, size_pt=10, bold=True)
        if explanation:
            _add_mixed_paragraph(doc, explanation, omml_by_latex, font, size_pt=10)
        _add_figure_to(doc, item["base"], item.get("answer_figure_image"))
        doc.add_paragraph("")

    out_path.parent.mkdir(parents=True, exist_ok=True)
    doc.save(str(out_path))
    return out_path, remapped


def _set_table_rtl(table):
    from docx.oxml.ns import qn
    from docx.oxml import OxmlElement

    tblPr = table._tbl.tblPr
    if tblPr.find(qn("w:bidiVisual")) is None:
        tblPr.append(OxmlElement("w:bidiVisual"))


def build_answer_key_docx(items_by_id: dict[str, dict], variant1: dict,
                          variants: list[dict], out_path: Path,
                          title: str, font: str) -> Path:
    """Write a compact correct-option table covering every variant."""
    doc = _new_doc(f"{title} — کلید پاسخ‌ها", font)
    table = doc.add_table(rows=1, cols=2 + len(variants))
    table.style = "Table Grid"
    _set_table_rtl(table)

    header = table.rows[0].cells
    header[0].text = "شماره در نسخه ۱"
    header[1].text = "شمارهٔ اصلی"
    for k, variant in enumerate(variants):
        header[2 + k].text = f"کلید نسخه {_fa_digits(variant['label'])}"

    for pos, iid in enumerate(variant1["order"], start=1):
        item = items_by_id[iid]
        row = table.add_row().cells
        row[0].text = _fa_digits(pos)
        row[1].text = _fa_digits(item.get("number")) if item.get("number") is not None else "—"
        for k, variant in enumerate(variants):
            correct = variant["correct"].get(iid)
            row[2 + k].text = _fa_digits(correct) if correct is not None else "—"

    out_path.parent.mkdir(parents=True, exist_ok=True)
    doc.save(str(out_path))
    return out_path


def _manifest(items_by_id: dict[str, dict], variants: list[dict], seed: int,
              title: str, remapped: list[dict], has_answers: bool) -> dict:
    return {
        "version": 1,
        "created": datetime.now(timezone.utc).isoformat(),
        "title": title,
        "seed": seed,
        "has_answers": has_answers,
        "items": [
            {
                "id": it["id"],
                "slug": it["slug"],
                "idx": it["idx"],
                "number": it.get("number"),
                "page": it.get("page"),
                "match_status": it.get("match_status"),
                "answer_item": it.get("answer_item_id"),
                "correct": it.get("correct"),
            }
            for it in items_by_id.values()
        ],
        "variants": [
            {
                "label": v["label"],
                "order": v["order"],
                "options": v["options"],
                "correct": v["correct"],
                "option_locks": v.get("option_locks", {}),
            }
            for v in variants
        ],
        "remapped_option_refs": remapped,
    }


def build_bundle(store: Path, selections: list[dict], out_zip: Path,
                 title: str = "آزمون", font: str = "Vazirmatn",
                 start_number: int = 1, count: int = 4, seed: int | None = None,
                 shuffle_questions: bool = True, shuffle_options: bool = True,
                 answer_overrides: dict[str, str | None] | None = None) -> dict:
    """Build all booklet variants, the answer sheet/key and a manifest in one zip.

    Raises ``MatchError`` when answers were selected but at least one question
    could not be paired; the caller can show the issues and retry with overrides.
    Raises ``NoQuestionError`` when only answer-sheet items were selected.
    """
    resolved, by_id, questions, answers = resolve_build_items(store, selections)
    if not questions:
        raise NoQuestionError("only answer-sheet items selected")
    issues = match_answers(questions, answers, answer_overrides)
    if answers and issues:
        raise MatchError("جفت‌سازی پاسخ‌ها کامل نیست", issues)

    start_number = max(1, int(start_number or 1))
    lats = collect_latex(questions)
    omml_by_latex = {l: o for l, o in zip(lats, latex_to_omml_batch(lats)) if o}
    variants, used_seed = make_variants(
        questions, count=count, seed=seed,
        shuffle_questions=shuffle_questions, shuffle_options=shuffle_options,
    )

    has_answers = bool(answers) or any(
        it.get("explanation") or it.get("correct") is not None for it in questions)
    remapped: list[dict] = []
    out_zip.parent.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix="qprep-bundle-", dir=str(out_zip.parent)))
    files: list[str] = []
    try:
        for variant in variants:
            name = f"exam-v{variant['label']}.docx"
            build_variant_docx(by_id, variant, tmp / name, title, font,
                               start_number, omml_by_latex)
            files.append(name)

        if has_answers:
            name = "answers-v1.docx"
            _, remapped = build_answer_docx(by_id, variants[0], tmp / name, title,
                                            font, start_number, omml_by_latex)
            files.append(name)
            name = "answer-key.docx"
            build_answer_key_docx(by_id, variants[0], variants, tmp / name, title, font)
            files.append(name)

        manifest = _manifest(by_id, variants, used_seed, title, remapped, has_answers)
        (tmp / "manifest.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=1), encoding="utf-8")
        files.append("manifest.json")

        with zipfile.ZipFile(out_zip, "w", zipfile.ZIP_DEFLATED) as zf:
            for name in files:
                zf.write(tmp / name, arcname=name)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    return {"zip": out_zip, "files": files, "manifest": manifest, "seed": used_seed}


# ---------------------------------------------------------------------------
# HTML (self-contained, KaTeX via the served static assets or inline)
# ---------------------------------------------------------------------------


def build_html(store: Path, selections: list[dict], title: str = "آزمون",
               start_number: int = 1) -> str:
    import html as _html

    questions = resolve_selections(store, selections)
    start_number = max(1, int(start_number or 1))
    rows = []
    for idx, (q, base, kind) in enumerate(questions, start=start_number):
        text = q.get("text", "") or ""
        options = q.get("options") or []
        explanation = q.get("explanation", "") or ""
        opts = "".join(
            f'<div class="opt">({oi}) {_html.escape(o)}</div>'
            for oi, o in enumerate(options, start=1)
        )
        fig = q.get("figure_image")
        figtag = ""
        if fig and (base / fig).is_file():
            figtag = f'<div class="figwrap"><img src="store/{base.name}/{fig}"></div>'
        if kind == "answers" and not text and not options:
            stmt = f"{idx}) {_html.escape(explanation)}"
        else:
            stmt = f"{idx}) {_html.escape(text)}"
            if kind == "answers" and explanation:
                opts += f'<div class="expl">{_html.escape(explanation)}</div>'
        rows.append(f'<div class="q"><div class="stmt">{stmt}</div>{opts}{figtag}</div>')
    body = "\n".join(rows)
    return f"""<!doctype html><html lang="fa" dir="rtl"><head><meta charset="utf-8">
<link rel="stylesheet" href="static/katex/katex.min.css">
<style>body{{font:15px system-ui,Tahoma;max-width:800px;margin:20px auto;padding:0 16px;line-height:1.9}}
.q{{border-bottom:1px dashed #ccc;padding:10px 0}}.opt{{color:#333;padding-right:1.2em}}
.figwrap img{{max-width:60%;border:1px solid #ddd}}.stmt{{font-weight:600}}</style></head>
<body><h1>{_html.escape(title)}</h1>{body}
<script src="static/katex/katex.min.js"></script>
<script src="static/katex/contrib/auto-render.min.js"></script>
<script>renderMathInElement(document.body,{{delimiters:[{{left:"$$",right:"$$",display:true}},{{left:"$",right:"$",display:false}}],throwOnError:false}});</script>
</body></html>"""


if __name__ == "__main__":
    print("exam_builder is a library; use qprep_ui.py to build exams.", file=sys.stderr)
