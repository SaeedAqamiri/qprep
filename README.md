# qprep

Preprocess Persian (Konkur-style) exam PDFs into a structured, reusable question
store, then browse the result in a tiny web UI.

Each PDF is processed once: every page is rendered and sent to a vision model
that returns the questions as strict JSON (statement, options, figure flag,
bounding boxes). The figure and the whole question are cropped to images and
everything is saved under `prep/<slug>/`, so later question selection needs no
model calls at all.

## Features

- **Page-by-page VLM extraction** with a compact JSON prompt (fast, low reasoning).
- **Marker-guided extraction** — the PDF text layer is scanned for dashed question
  markers (`-1`, `-2`, ...). When the user supplies the exact question count, each
  question/answer is cropped as its own band and sent to the model separately, so
  merged boundaries and wrong printed numbers no longer happen. When markers are
  absent, the old whole-page extraction is used with a count-mismatch warning.
- **Parallel processing** — pages/bands are extracted concurrently (default 4
  workers; tested up to 16 concurrent requests against avalai).
- **Free text-layer cross-check** — digits, operators and the *positions* in the
  embedded PDF text layer are reliable even when the font's Unicode map is broken.
  Option values and the numeric tokens of each question body are compared with the
  VLM output; disagreements flag the question as `suspect` with a reason. No second
  model is used, so there is no extra cost.
- **Automatic subject/difficulty tagging** — every extracted question is tagged
  with its school subject and one of `easy`, `medium`, `hard`, `very_hard` by the
  LLM. Existing stores can be re-tagged from the UI.
- **Simple web UI** — upload a PDF, watch live progress, and browse stored exams
  with question text, options and click-to-zoom figure/question images.
- **Multiple images per question** — each question/answer keeps a gallery of
  figures. The model extracts every figure/table bbox it finds, and in the editor
  you can crop any region of the page and **add** it (or delete/replace images).
- **Textual tables** — tables detected in a text-based PDF are stored as rows and
  rendered as real RTL tables in both the UI and the exported Word files (tables
  that are just images stay images).
- **Selective import to Seemorgh** — pick any subset of extracted questions in
  the builder tab and push them into a Seemorgh question bank, with source
  metadata (Konkur year, mock exam date, authored, ...) and optional answer-sheet
  matching.
- **RTL exam layout** — generated booklets use an A4 RTL layout with Vazirmatn,
  12 pt text, bold statements and borderless 4/2/1-column option tables; answer
  sheets are descriptive (`Nـ پاسخ: گزینۀ X` + solution).
- **Optional AI visual review** — tick «بازبینی با AI» in the builder to render
  the generated booklets and have a vision model flag layout problems. If a
  serious issue is found, the bundle is rebuilt once with a conservative style.
  This needs Microsoft Word (or LibreOffice) on the machine running qprep and is
  off by default because it costs model tokens.

## Requirements

- Python 3.10+ (developed on 3.14)
- `pillow` (with `raqm` for correct Persian shaping)
- poppler-utils: `pdftoppm`, `pdftotext`
- The **Vazirmatn** font, to render the generated DOCX as intended. If it is not
  installed, Word substitutes another font (layout is unaffected).
- Optional AI review only: Microsoft Word (Windows) or LibreOffice, so the DOCX
  can be rendered for the vision model.
- A vision model on an OpenAI-compatible endpoint. The provider/API key is read
  from `api.txt` next to the sources (handy for the portable Windows build) or
  from `~/api.txt` (an `avalai` block with `apikey` and `baseURL`), or from the
  `OPENAI_API_KEY` / `OPENAI_BASE_URL` environment variables.

## Usage

### CLI

```bash
# preprocess a PDF into prep/<slug>/
python3 qprep.py process EXAM.pdf -o prep --model glm-5.3-flash -j 4

# list processed exams
python3 qprep.py list -o prep

# show extracted questions and any suspect warnings
python3 qprep.py show <slug> -o prep
```

### Web UI

```bash
python3 qprep_ui.py --port 8010
# open http://127.0.0.1:8010
```

For each uploaded PDF you can set an optional **question count**. When it matches
the dashed markers found in the PDF text layer, extraction runs in marker-guided
mode (one model call per question band); otherwise it falls back to page mode and
reports a mismatch.

### Import into Seemorgh

1. In Seemorgh open **بانک سوال** and copy the **کد اتصال** (import token).
2. In the qprep **آزمون‌ساز** tab, open **افزودن به بانک سوالات سیمرغ**.
3. Enter the Seemorgh URL and token, load your banks, fill the source fields and
   optionally choose an answer sheet for matching by question number.
4. Tick the questions and click **افزودن موارد انتخاب‌شده به بانک**.

The import endpoint is `POST /api/qprep/import`; banks are listed at
`GET /api/qprep/banks?token=...`. Both are CORS-enabled so the qprep UI can run
on a different origin.

## Store layout

```
prep/
  index.json                 # summary of all processed PDFs
  <slug>/
    meta.json                # source, pages, questions (the store)
    pages/page-0004.jpg
    questions/q004_p04.jpg   # whole-question crop
    figures/q004_p04.jpg     # figure crop
    raw/page-0004.json       # raw model reply
    raw/page-0004.layer.json # extracted text-layer tokens
```

## Configuration (environment variables)

| Variable            | Default          | Meaning                                  |
|---------------------|------------------|------------------------------------------|
| `QPREP_MODEL`       | `glm-5.3-flash`  | default vision model                     |
| `QPREP_STORE`       | `prep`           | store directory                          |
| `QPREP_TIMEOUT`     | `120`            | per-request timeout (seconds)            |
| `QPREP_ATTEMPTS`    | `2`              | attempts per page (with backoff on 429/5xx) |
| `QPREP_CONCURRENCY` | `4`              | pages processed in parallel              |

## Notes on accuracy

A VLM can misread a symbol (a dropped factor, a lost exponent) and a text-only
rewrite cannot recover what the model never saw. The text-layer cross-check is a
cheap safety net for the *numeric* content, which the broken-font layer still
provides reliably; it does not replace visual review of the rendered images.
