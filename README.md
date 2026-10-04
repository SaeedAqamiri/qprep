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
- **Parallel processing** — pages are extracted concurrently (default 4 workers;
  tested up to 16 concurrent requests against avalai without rate-limit errors).
- **Free text-layer cross-check** — digits, operators and the *positions* in the
  embedded PDF text layer are reliable even when the font's Unicode map is broken.
  Option values and the numeric tokens of each question body are compared with the
  VLM output; disagreements flag the question as `suspect` with a reason. No second
  model is used, so there is no extra cost.
- **Simple web UI** — upload a PDF, watch live progress, and browse stored exams
  with question text, options and click-to-zoom figure/question images.

## Requirements

- Python 3.10+ (developed on 3.14)
- `pillow` (with `raqm` for correct Persian shaping)
- poppler-utils: `pdftoppm`, `pdftotext`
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
