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
import re
import shutil
import subprocess
import sys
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
