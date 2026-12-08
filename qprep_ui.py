#!/usr/bin/env python3
"""qprep_ui - a tiny web UI for qprep (PDF -> structured question store).

Only the Python standard library + pillow are used. Start it with:

    python3 qprep_ui.py            # serves http://127.0.0.1:8000

Then upload a PDF; it is preprocessed page-by-page with the vision model and
the structured result (question text, options, figure crops) is saved in the
store so later question selection never needs the model again.
"""

from __future__ import annotations

import json
import mimetypes
import re
import threading
import traceback
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse, parse_qs

import qprep

HERE = Path(__file__).resolve().parent
STORE = Path(__import__("os").environ.get("QPREP_STORE", "prep"))
UPLOADS = STORE / "_uploads"
BUILD_DIR = STORE / "_builds"
JOBS: dict[str, dict] = {}
LOCK = threading.Lock()


def _progress(job_id: str):
    def report(stage: str, done: int, total: int, msg: str):
        with LOCK:
            j = JOBS.get(job_id)
            if j is not None:
                j["stage"] = stage
                j["done"] = done
                j["total"] = total
                j["message"] = msg
    return report


def run_job(job_id: str, pdf: Path, model: str, force: bool, concurrency: int,
            kind: str = "exam", page_range: tuple[int, int] | None = None,
            expected_count: int | None = None):
    try:
        cached = (STORE / qprep.slugify(pdf) / "meta.json").is_file() and not force
        meta = qprep.preprocess(pdf, STORE, model=model, force=force,
                                concurrency=concurrency, progress=_progress(job_id),
                                kind=kind, page_range=page_range,
                                expected_count=expected_count)
        with LOCK:
            JOBS[job_id].update(status="done", slug=meta["slug"], count=meta["count"],
                                suspect=meta.get("suspect_count", 0), cached=cached,
                                marker_count=meta.get("marker_count"),
                                count_mismatch=meta.get("count_mismatch"))
    except Exception as e:  # noqa: BLE001
        with LOCK:
            JOBS[job_id].update(status="error", error=str(e), trace=traceback.format_exc())


PAGE = """<!doctype html>
<html lang="fa" dir="rtl">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>پیش‌پردازش آزمون‌ها</title>
<style>
  :root {{ --bg:#0f1115; --card:#191c23; --line:#2a2f3a; --fg:#e8eaed; --mut:#9aa3b2; --acc:#4f8cff; --ok:#37b978; --err:#e5534b; }}
  * {{ box-sizing:border-box; }}
  body {{ margin:0; background:var(--bg); color:var(--fg); font:15px/1.7 system-ui,Tahoma,sans-serif; }}
  .wrap {{ max-width:960px; margin:0 auto; padding:24px; }}
  h1 {{ font-size:22px; margin:0 0 4px; }}
  .sub {{ color:var(--mut); margin:0 0 20px; }}
  .card {{ background:var(--card); border:1px solid var(--line); border-radius:12px; padding:18px; margin-bottom:16px; }}
  .row {{ display:flex; gap:10px; flex-wrap:wrap; align-items:center; }}
  input[type=file] {{ color:var(--mut); }}
  button {{ background:var(--acc); color:#fff; border:0; border-radius:8px; padding:9px 16px; cursor:pointer; font:inherit; }}
  button:disabled {{ opacity:.5; cursor:default; }}
  .bar {{ height:10px; background:#242833; border-radius:6px; overflow:hidden; margin-top:12px; }}
  .bar > i {{ display:block; height:100%; width:0; background:var(--acc); transition:width .3s; }}
  .status {{ color:var(--mut); margin-top:8px; min-height:22px; }}
  .fileranges {{ display:grid; gap:6px; margin-top:12px; }}
  .frange {{ display:flex; gap:10px; align-items:center; flex-wrap:wrap; background:#0f1115; border:1px solid var(--line); border-radius:8px; padding:6px 10px; }}
  .frange .fname {{ flex:1; color:var(--mut); font-size:13px; overflow-wrap:anywhere; }}
  .frange label {{ color:var(--mut); font-size:13px; display:flex; gap:4px; align-items:center; }}
  .frange input {{ width:70px; background:#0f1115; color:var(--fg); border:1px solid var(--line); border-radius:6px; padding:5px 8px; }}
  .exam {{ border-top:1px solid var(--line); padding:12px 0; }}
  .exam:first-child {{ border-top:0; }}
  .exam b {{ font-size:16px; }}
  .exam .meta {{ color:var(--mut); font-size:13px; }}
  .q {{ border-top:1px dashed var(--line); margin-top:10px; padding-top:10px; }}
  .q .num {{ color:var(--acc); font-weight:600; }}
  .q .opts {{ color:var(--mut); font-size:13px; }}
  .q img {{ max-width:220px; border:1px solid var(--line); border-radius:8px; margin-top:6px; display:block; }}
  .q .thumb {{ cursor:zoom-in; }}
  .qhead {{ display:flex; align-items:center; gap:8px; flex-wrap:wrap; }}
  .edited {{ color:var(--ok); font-size:12px; font-weight:600; }}
  .editbtn {{ background:#2a3550; color:#cfd8ea; border:1px solid var(--line); font-size:12px; padding:3px 10px; }}
  .editform {{ margin-top:8px; padding:10px; border:1px dashed var(--line); border-radius:8px; display:grid; gap:8px; }}
  .editform label {{ font-size:13px; color:var(--mut); display:block; }}
  .editform textarea, .editform input {{ width:100%; background:#0f1115; color:var(--fg); border:1px solid var(--line); border-radius:6px; padding:6px 8px; font:inherit; }}
  .editform .save {{ background:var(--ok); }}
  .editform .cancel {{ background:#3a3f4b; }}
  .emsg {{ color:var(--mut); font-size:12px; }}
  .lightbox {{ position:fixed; inset:0; background:rgba(0,0,0,.85); display:flex; align-items:center; justify-content:center; z-index:100; cursor:zoom-out; padding:24px; }}
  .lightbox img {{ max-width:95vw; max-height:95vh; border-radius:8px; background:#fff; }}
  .err {{ color:var(--err); white-space:pre-wrap; }}
  a.img {{ color:var(--acc); }}
  .qtext .katex, .q .opts .katex {{ direction:ltr; unicode-bidi:isolate; }}
  .q .katex-display {{ margin:0.3em 0; }}
  .mathsrc {{ direction:ltr; text-align:left; font-family:ui-monospace,monospace; font-size:12px; color:var(--mut); background:#0f1115; border:1px solid var(--line); border-radius:6px; padding:3px 6px; margin-top:4px; white-space:pre-wrap; word-break:break-word; }}
  .srcwrap {{ margin-top:6px; }}
  .srcwrap summary {{ cursor:pointer; color:var(--acc); font-size:12px; }}
  .figbtn {{ background:#2f3a2a; color:#d6e8c8; border:1px solid var(--line); font-size:12px; padding:3px 10px; }}
  .figs {{ margin-top:6px; }}
  .figitem {{ position:relative; display:inline-block; margin:2px 2px 8px 8px; vertical-align:top; }}
  .figitem .thumb {{ max-height:90px; display:block; border:1px solid var(--line); border-radius:6px; }}
  .figdel {{ position:absolute; top:-7px; left:-7px; background:var(--err); color:#fff; border:0; border-radius:50%; width:20px; height:20px; line-height:18px; padding:0; font-size:13px; cursor:pointer; }}
  .figedit {{ position:absolute; bottom:2px; left:2px; font-size:10px; padding:1px 6px; background:#2a3550; color:#cfd8ea; border:1px solid var(--line); border-radius:5px; cursor:pointer; }}
  .tblwrap {{ margin-top:6px; overflow:auto; }}
  .tblwrap table {{ border-collapse:collapse; width:100%; direction:rtl; }}
  .tblwrap th, .tblwrap td {{ border:1px solid var(--line); padding:4px 8px; font-size:13px; text-align:right; }}
  .cropov {{ position:fixed; inset:0; background:rgba(0,0,0,.9); z-index:200; display:flex; align-items:center; justify-content:center; padding:16px; }}
  .cropbox {{ background:var(--card); border:1px solid var(--line); border-radius:10px; padding:12px; max-width:96vw; max-height:96vh; overflow:auto; }}
  .crophead {{ margin-bottom:8px; color:var(--mut); font-size:13px; }}
  .cropstage {{ position:relative; display:inline-block; cursor:crosshair; line-height:0; }}
  .cropstageinner {{ position:relative; display:inline-block; }}
  .cropimg {{ max-width:88vw; max-height:78vh; display:block; user-select:none; }}
  .selbox {{ position:absolute; border:2px solid var(--acc); background:rgba(79,140,255,.25); pointer-events:none; }}
  .figcanvas {{ max-width:88vw; max-height:78vh; display:block; cursor:crosshair; background:#fff; }}
  .cropfoot {{ margin-top:8px; }}
  .cropstagemsg {{ color:var(--mut); font-size:12px; }}
  .tabs {{ display:flex; gap:6px; margin-bottom:16px; }}
  .tab {{ padding:8px 18px; border:1px solid var(--line); border-radius:8px; cursor:pointer; color:var(--mut); background:transparent; }}
  .tab.active {{ background:var(--acc); color:#fff; border-color:var(--acc); }}
  .tabpage {{ display:none; }}
  .tabpage.active {{ display:block; }}
  .bk {{ border:1px solid var(--line); border-radius:10px; padding:12px; margin-bottom:12px; }}
  .bk h3 {{ margin:0 0 8px; font-size:15px; }}
  .qsel {{ display:flex; gap:8px; align-items:flex-start; padding:8px 0; border-top:1px dashed var(--line); }}
  .qsel:first-child {{ border-top:0; }}
  .qsel input[type=checkbox] {{ margin-top:4px; }}
  .qsel .qmeta {{ color:var(--mut); font-size:12px; }}
  .qsel img {{ max-height:70px; border:1px solid var(--line); border-radius:6px; display:block; margin-top:4px; }}
  .buildbar {{ position:sticky; bottom:0; background:var(--card); border-top:1px solid var(--line); padding:10px; display:flex; gap:10px; align-items:center; flex-wrap:wrap; }}
  .buildbar label {{ color:var(--mut); font-size:13px; display:flex; gap:4px; align-items:center; }}
  .pairrow {{ display:flex; gap:8px; align-items:center; flex-wrap:wrap; padding:6px 0; border-top:1px dashed var(--line); }}
  .pairrow select {{ background:#0f1115; color:var(--fg); border:1px solid var(--line); border-radius:6px; padding:5px 8px; max-width:100%; }}
  .badge {{ background:#1f3a2a; color:#7ee2a8; border:1px solid #2a5a3e; border-radius:6px; font-size:12px; font-weight:600; padding:2px 10px; }}
  .badge.off {{ background:#3a2f1f; color:#e2c87e; border-color:#5a4a2a; }}
  .ans .opts {{ margin-top:4px; }}
  .ans .opt {{ display:inline-block; border:1px solid var(--line); border-radius:6px; padding:1px 10px; margin:2px 4px 2px 0; font-size:13px; color:var(--mut); }}
  .ans .opt.good {{ background:#1f3a2a; color:#7ee2a8; border-color:#2a5a3e; font-weight:600; }}
  .ans .exp {{ margin-top:6px; border-right:3px solid var(--acc); padding-right:10px; color:var(--fg); }}
  .ans .exp .katex {{ direction:ltr; unicode-bidi:isolate; }}
  .smcard {{ border:1px solid var(--acc); }}
  .smgrid {{ display:grid; grid-template-columns:repeat(auto-fit,minmax(170px,1fr)); gap:8px; margin-top:8px; }}
  .smgrid label {{ font-size:12px; color:var(--mut); display:block; }}
  .smgrid input, .smgrid select {{ width:100%; background:#0f1115; color:var(--fg); border:1px solid var(--line); border-radius:6px; padding:6px 8px; }}
  .smsg {{ font-size:13px; margin-top:8px; white-space:pre-wrap; }}
</style>
<link rel="stylesheet" href="static/katex/katex.min.css">
</head>
<body>
<div class="wrap">
  <h1>پیش‌پردازش آزمون‌ها</h1>
  <p class="sub">یک یا چند فایل PDF بده تا سوال‌ها، گزینه‌ها و شکل‌ها یک‌بار استخراج و ذخیره شوند؛ فایل‌ها به ترتیب و یکی‌یکی پردازش می‌شوند.</p>

  <div class="tabs">
    <button class="tab active" data-tab="prep">پیش‌پردازش</button>
    <button class="tab" data-tab="build">آزمون‌ساز</button>
    <button class="tab" data-tab="ans">پاسخ‌نامه</button>
  </div>

  <div id="tab-prep" class="tabpage active">
  <div class="card">
    <form id="form" class="row">
      <input type="file" id="pdf" accept="application/pdf" required multiple title="می‌توانی چند فایل را همزمان انتخاب کنی؛ یکی‌یکی پردازش می‌شوند">
      <label class="row" style="color:var(--mut); gap:6px">مدل
        <select id="model" style="background:#0f1115;color:var(--fg);border:1px solid var(--line);border-radius:6px;padding:6px 8px">
          {options}
        </select>
      </label>
      <label class="row" style="color:var(--mut); gap:6px">موازی
        <input id="concurrency" type="number" min="1" max="16" value="{concurrency}" style="width:64px;background:#0f1115;color:var(--fg);border:1px solid var(--line);border-radius:6px;padding:6px 8px">
      </label>
      <label class="row" style="color:var(--mut); gap:6px">
        <input type="checkbox" id="force"> دوباره پردازش
      </label>
      <button type="submit" id="go">پردازش</button>
    </form>
    <div id="fileRanges" class="fileranges"></div>
    <div class="bar"><i id="fill"></i></div>
    <div class="status" id="status">آماده.</div>
  </div>

  <div class="card">
    <b>آزمون‌های ذخیره‌شده</b>
    <div id="exams">…</div>
  </div>
  </div><!-- /tab-prep -->

  <div id="tab-build" class="tabpage">
    <div class="card">
      <b>انتخاب آزمون‌ها</b>
      <div id="buildExams" style="margin-top:8px"></div>
      <div class="row" style="margin-top:10px">
        <button id="loadQs">نمایش سوال‌ها</button>
        <span class="status" id="buildStatus"></span>
      </div>
    </div>
    <div class="card smcard">
      <b>افزودن به بانک سوالات سیمرغ</b>
      <div class="smgrid">
        <label>آدرس سیمرغ<input id="smUrl" dir="ltr" value="http://127.0.0.1:3000"></label>
        <label>کد اتصال (از صفحه بانک سوال سیمرغ)<input id="smToken" dir="ltr"></label>
        <label>بانک مقصد<div class="row" style="gap:6px"><select id="smBank" style="flex:1"><option value="">اول کد را وارد و بانک‌ها را بگیر</option></select><button id="smLoadBanks" style="padding:6px 10px">دریافت</button></div></label>
        <label>نوع منبع<select id="smSourceType"><option value="authored">تالیف</option><option value="konkur">کنکور سراسری</option><option value="mock">آزمون آزمایشی</option><option value="other">سایر</option></select></label>
        <label>عنوان منبع<input id="smSourceTitle" placeholder="مثلاً کنکور سراسری تجربی ۱۳۹۸"></label>
        <label>سال<input id="smSourceYear" dir="ltr" placeholder="۱۳۹۸"></label>
        <label>تاریخ / نوبت<input id="smSourceDate" dir="ltr" placeholder="۱۴۰۴/۰۸/۱۶"></label>
        <label>پاسخ‌نامه (اختیاری)<select id="smAnswer"><option value="">بدون پاسخ‌نامه</option></select></label>
      </div>
      <div class="row" style="margin-top:10px">
        <button id="smImport">افزودن موارد انتخاب‌شده به بانک</button>
        <button id="smRetag" style="background:#3a3f4b">تگ‌گذاری دوبارهٔ منابع انتخاب‌شده</button>
        <span class="smsg" id="smStatus"></span>
      </div>
    </div>
    <div id="pairPanel" class="card" style="display:none"></div>
    <div id="buildQuestions"></div>
    <div class="buildbar" style="display:none" id="buildBar">
      <b><span id="selCount">۰</span> مورد انتخاب شده</b>
      <label>از شماره
        <input id="startNum" type="number" min="1" value="1" style="width:64px;background:#0f1115;color:var(--fg);border:1px solid var(--line);border-radius:6px;padding:6px 8px">
      </label>
      <label>تا شماره
        <input id="endNum" type="number" min="1" value="1" readonly title="از روی تعداد انتخاب‌شده محاسبه می‌شود" style="width:64px;background:#0f1115;color:var(--fg);border:1px solid var(--line);border-radius:6px;padding:6px 8px;opacity:.7">
      </label>
      <label>نسخه‌ها
        <input id="variantCount" type="number" min="1" max="10" value="4" style="width:56px;background:#0f1115;color:var(--fg);border:1px solid var(--line);border-radius:6px;padding:6px 8px">
      </label>
      <label><input type="checkbox" id="shuffleQs" checked> درهم‌ریزی سوال‌ها</label>
      <label><input type="checkbox" id="shuffleOpts" checked> درهم‌ریزی گزینه‌ها</label>
      <label>Seed
        <input id="buildSeed" dir="ltr" placeholder="خودکار" style="width:90px;background:#0f1115;color:var(--fg);border:1px solid var(--line);border-radius:6px;padding:6px 8px">
      </label>
      <input id="examTitle" placeholder="عنوان آزمون" value="آزمون" style="background:#0f1115;color:var(--fg);border:1px solid var(--line);border-radius:6px;padding:6px 8px;flex:1;min-width:140px">
      <label title="بازبینی ظاهری خروجی با یک مدل بینایی (هزینهٔ مدل)"><input type="checkbox" id="reviewAI"> بازبینی با AI</label>
      <label id="autoFixWrap" style="opacity:.55" title="اگر مدل ایراد جدی چیدمانی دید، یک بار با تنظیمات محافظه‌کارانه دوباره ساخته می‌شود"><input type="checkbox" id="autoFixAI" checked disabled> اصلاح خودکار</label>
      <span class="status" id="buildMsg" style="margin:0;min-height:0"></span>
      <button id="buildDocx">ساخت آزمون‌ها</button>
    </div>
  </div><!-- /tab-build -->

  <div id="tab-ans" class="tabpage">
  <div class="card">
    <form id="formA" class="row">
      <input type="file" id="pdfA" accept="application/pdf" required multiple title="می‌توانی چند پاسخ‌نامه را همزمان انتخاب کنی؛ یکی‌یکی پردازش می‌شوند">
      <label class="row" style="color:var(--mut); gap:6px">مدل
        <select id="modelA" style="background:#0f1115;color:var(--fg);border:1px solid var(--line);border-radius:6px;padding:6px 8px">
          {ans_options}
        </select>
      </label>
      <label class="row" style="color:var(--mut); gap:6px">موازی
        <input id="concurrencyA" type="number" min="1" max="16" value="{concurrency}" style="width:64px;background:#0f1115;color:var(--fg);border:1px solid var(--line);border-radius:6px;padding:6px 8px">
      </label>
      <label class="row" style="color:var(--mut); gap:6px">
        <input type="checkbox" id="forceA"> دوباره پردازش
      </label>
      <button type="submit" id="goA">پردازش</button>
    </form>
    <div id="fileRangesA" class="fileranges"></div>
    <div class="bar"><i id="fillA"></i></div>
    <div class="status" id="statusA">آماده. یک یا چند PDF پاسخ‌نامه بده؛ گزینهٔ صحیح، تشریحی و شکل‌ها استخراج می‌شود.</div>
  </div>

  <div class="card">
    <b>پاسخ‌نامه‌های ذخیره‌شده</b>
    <div id="sheets">…</div>
  </div>
  </div><!-- /tab-ans -->
</div>

<script src="static/katex/katex.min.js"></script>
<script src="static/katex/contrib/auto-render.min.js"></script>
<script src="static/katex/contrib/copy-tex.min.js"></script>
<script src="static/katex/contrib/mhchem.min.js"></script>
<script>
const $ = id => document.getElementById(id);
async function watchJob(job, o) {{
  for (;;) {{
    const j = await (await fetch("api/progress?job=" + job)).json();
    const pct = j.total ? 100 * j.done / j.total : (j.status === "done" ? 100 : 5);
    o.fillEl.style.width = Math.round((o.base + pct / 100) / o.total * 100) + "%";
    o.statusEl.textContent = o.tag + (j.message || j.stage || "…");
    if (j.status === "done" || j.status === "error") return j;
    await new Promise(r => setTimeout(r, 700));
  }}
}}

function renderFileRanges(input, box) {{
  box.innerHTML = [...input.files].map((f, i) =>
    '<div class="frange" data-i="' + i + '"><span class="fname">' + esc(f.name) + '</span>' +
    '<label>از صفحه <input type="number" min="1" class="rfrom" placeholder="اول"></label>' +
    '<label>تا صفحه <input type="number" min="1" class="rto" placeholder="آخر"></label>' +
    '<label>تعداد سوال <input type="number" min="1" class="qcount" placeholder="مثلاً ۲۵"></label></div>').join('');
}}

function fileItems(input, box) {{
  return [...input.files].map((f, i) => {{
    const row = box.querySelector('.frange[data-i="' + i + '"]');
    return {{
      file: f,
      from: row ? row.querySelector(".rfrom").value : "",
      to: row ? row.querySelector(".rto").value : "",
      count: row && row.querySelector(".qcount") ? row.querySelector(".qcount").value : "",
    }};
  }});
}}

async function runQueue(items, o) {{
  const total = items.length;
  const results = [];
  for (let i = 0; i < total; i++) {{
    const it = items[i];
    const f = it.file;
    const tag = (total > 1 ? "[" + (i + 1) + "/" + total + "] " : "") + f.name + " — ";
    o.statusEl.textContent = tag + "آپلود…";
    let fd;
    try {{ fd = o.formData(it); }} catch (e) {{
      results.push({{file: f.name, ok: false, error: String(e)}});
      continue;
    }}
    let r;
    try {{ r = await fetch("api/upload", {{ method: "POST", body: fd }}); }}
    catch (e) {{ results.push({{file: f.name, ok: false, error: String(e)}}); continue; }}
    if (!r.ok) {{ results.push({{file: f.name, ok: false, error: "خطای آپلود"}}); continue; }}
    const {{ job }} = await r.json();
    const j = await watchJob(job, {{statusEl: o.statusEl, fillEl: o.fillEl, tag: tag, base: i, total: total}});
    results.push({{file: f.name, ok: j.status === "done", job: j}});
  }}
  o.goEl.disabled = false;
  o.fillEl.style.width = "100%";
  const okN = results.filter(x => x.ok).length;
  const unit = o.unit || "مورد";
  const lines = results.map(x => x.ok
    ? '<div style="color:var(--ok)">✔ ' + esc(x.file) + ' — ' + x.job.count + ' ' + unit +
      (x.job.suspect ? ' / <span style="color:var(--err)">' + x.job.suspect + ' مشکوک</span>' : '') +
      (x.job.count_mismatch ? ' / <span style="color:var(--err)">⚠ تعداد نشانگرها با عدد واردشده فرق دارد</span>' : '') +
      (x.job.cached ? ' <span style="color:var(--mut)">(از پردازش قبلی)</span>' : '') + '</div>'
    : '<div class="err">✘ ' + esc(x.file) + ' — ' + esc(x.error || (x.job && x.job.error) || "خطا") + '</div>');
  o.statusEl.innerHTML = (total > 1 ? '<div style="margin-bottom:4px">' + okN + ' از ' + total + ' فایل موفق:</div>' : '') + lines.join("");
  o.reload();
}}

$("pdf").onchange = () => renderFileRanges($("pdf"), $("fileRanges"));

$("form").addEventListener("submit", async ev => {{
  ev.preventDefault();
  const items = fileItems($("pdf"), $("fileRanges"));
  if (!items.length) return;
  $("go").disabled = true;
  await runQueue(items, {{
    statusEl: $("status"), fillEl: $("fill"), goEl: $("go"), reload: loadExams, unit: "سوال",
    formData: it => {{
      const fd = new FormData();
      fd.append("pdf", it.file);
      fd.append("model", $("model").value);
      fd.append("concurrency", $("concurrency").value || "1");
      fd.append("force", $("force").checked ? "1" : "0");
      if (it.from) fd.append("from", it.from);
      if (it.to) fd.append("to", it.to);
      if (it.count) fd.append("count", it.count);
      return fd;
    }},
  }});
}});

function failedPagesHtml(m) {{
  const bad = (m.pages || []).filter(p => p.error || !p.count);
  if (!bad.length) return '';
  return '<div class="card" style="margin-top:14px;padding:12px">' +
    '<b>صفحه‌های بدون سوال / با خطا</b> <span class="meta">— اگر صفحه واقعاً سوال دارد تیکش را بزن و دوباره پردازش کن؛ کلیک روی تصویر = بزرگ‌نمایی</span><br>' +
    bad.map(p =>
      '<label style="display:inline-block;vertical-align:top;text-align:center;margin:8px;border:1px solid var(--line);border-radius:8px;padding:6px;cursor:pointer">' +
      '<input type="checkbox" class="pgsel" value="' + p.page + '"> صفحهٔ ' + (p.page+1) +
      (p.error ? ' <span style="color:var(--err)">(خطا)</span>' : ' <span style="color:var(--mut)">(بدون سوال)</span>') + '<br>' +
      '<img src="' + m.base + '/' + p.image + '" data-full="' + m.base + '/' + p.image + '" style="width:110px;border-radius:6px;margin-top:4px;display:block">' +
      '</label>').join('') +
    '<div style="margin-top:8px"><button class="reprobtn">پردازش دوبارهٔ انتخاب‌شده‌ها</button> <span class="reprostat meta"></span></div></div>';
}}

async function pollRaw(job) {{
  for (;;) {{
    const j = await (await fetch("api/progress?job=" + job)).json();
    if (j.status === "done" || j.status === "error") return j;
    await new Promise(r => setTimeout(r, 700));
  }}
}}

function wireReprocess(container, slug, onDone) {{
  const btn = container.querySelector('.reprobtn');
  if (!btn) return;
  container.querySelectorAll('.pgsel').forEach(el => {{
    el.onchange = () => {{ el.closest('label').style.borderColor = el.checked ? 'var(--acc)' : 'var(--line)'; }};
  }});
  container.querySelectorAll('img[data-full]').forEach(el => {{
    el.onclick = ev => {{ ev.preventDefault(); showLightbox(el.getAttribute('data-full')); }};
  }});
  const stat = container.querySelector('.reprostat');
  btn.onclick = async () => {{
    const pages = [...container.querySelectorAll('.pgsel:checked')].map(c => +c.value);
    if (!pages.length) {{ stat.textContent = 'اول صفحه‌های موردنظر را انتخاب کن'; return; }}
    btn.disabled = true;
    stat.textContent = 'در حال پردازش…';
    try {{
      const r = await fetch('api/reprocess', {{ method: 'POST', headers: {{'Content-Type': 'application/json'}}, body: JSON.stringify({{slug: slug, pages: pages}}) }});
      const j = await r.json();
      if (!r.ok || j.error) throw new Error(j.error || 'خطا');
      const fin = await pollRaw(j.job);
      if (fin.status !== 'done') throw new Error(fin.error || 'خطا');
      if (onDone) await onDone(fin);
    }} catch (e) {{
      stat.textContent = 'خطا: ' + (e.message || e);
      btn.disabled = false;
    }}
  }};
}}

async function loadExams() {{
  const all = await (await fetch("api/exams")).json();
  const exams = all.filter(e => e.kind !== "answers");
  const box = $("exams");
  if (!exams.length) {{ box.textContent = "(هنوز چیزی ذخیره نشده)"; return; }}
  box.innerHTML = "";
  for (const e of exams) {{
    const div = document.createElement("div");
    div.className = "exam";
    div.innerHTML = '<b>' + e.file + '</b> <span class="meta">— ' + e.count + ' سوال / ' + e.page_count + ' صفحه' +
      (e.suspect_count ? ' / <span style="color:var(--err)">' + e.suspect_count + ' مشکوک</span>' : '') +
      (e.edited_count ? ' / <span style="color:var(--ok)">' + e.edited_count + ' ویرایش‌شده</span>' : '') + '</span> ' +
      '<a class="img" href="#" data-slug="' + e.slug + '">نمایش سوال‌ها</a> ' +
      '<a class="img del" href="#" data-slug="' + e.slug + '" style="color:var(--err)">حذف</a><div class="qlist"></div>';
    const viewLink = div.querySelector("a:not(.del)");
    viewLink.onclick = async ev => {{
      ev.preventDefault();
      const ql = div.querySelector(".qlist");
      if (ql.dataset.open) {{
        ql.style.display = "none";
        delete ql.dataset.open;
        viewLink.textContent = "نمایش سوال‌ها";
        return;
      }}
      const fill = async () => {{
        const m = await (await fetch("api/exam?slug=" + e.slug)).json();
        div.querySelector(".meta").innerHTML = '— ' + m.count + ' سوال / ' + m.page_count + ' صفحه' +
          (m.suspect_count ? ' / <span style="color:var(--err)">' + m.suspect_count + ' مشکوک</span>' : '') +
          (m.edited_count ? ' / <span style="color:var(--ok)">' + m.edited_count + ' ویرایش‌شده</span>' : '');
        ql.innerHTML = m.questions.map(q => {{
        const opts = (q.options || []).map((o,i) => '(' + (i+1) + ') ' + o).join('  ');
        const figs = figureGalleryHtml(m.base, q);
        const full = q.question_image ? '<a class="img" href="#" data-full="' + m.base + '/' + q.question_image + '">تصویر کامل سوال</a>' : '';
        const pagefull = q.page_image ? ' <a class="img" href="#" data-full="' + m.base + '/' + q.page_image + '">تصویر کامل صفحه</a>' : '';
        const warn = q.suspect ? '<div class="warn" style="color:var(--err);font-size:12px">⚠ مشکوک: ' + (q.warnings||[]).join(' | ') + '</div>' : '';
        const flag = q.suspect ? ' <span style="color:var(--err)">⚠</span>' : '';
        const edited = q.edited ? ' <span class="edited">✔ ویرایش‌شده</span>' : '';
        const btn = '<button class="editbtn" data-page="' + q.page + '" data-number="' + q.number + '">ویرایش</button>';
        const addbtn = q.page_image ? '<button class="figbtn addfig" data-page="' + q.page + '" data-number="' + q.number + '" data-src="' + m.base + '/' + q.page_image + '">افزودن تصویر از صفحه</button>' : '';
        const figsaved = q.figure_edited ? ' <span class="edited">✔ شکل ویرایش‌شده</span>' : '';
        const src = '<details class="srcwrap"><summary>LaTeX</summary><div class="mathsrc">' + esc(q.text) + (q.options && q.options.length ? '\\n' + esc(q.options.map((o,i)=>'('+(i+1)+') '+o).join('\\n')) : '') + '</div></details>';
        const raw = encodeURIComponent(JSON.stringify({{text: q.text, options: q.options || []}}));
        return '<div class="q" data-page="' + q.page + '" data-number="' + q.number + '" data-src="' + raw + '">' +
          '<div class="qhead"><span class="num">سوال ' + q.number + '</span> (صفحه ' + (q.page+1) + ')' + tagBadges(q) + flag + edited + figsaved + btn + addbtn + '</div>' +
          '<div class="qbody"><div class="qtext">' + esc(q.text) + '</div><div class="opts">' + esc(opts) + '</div></div>' + src + figs + tableHtml(q) + full + pagefull + warn + '</div>';
      }}).join('') + failedPagesHtml(m);
      renderMath(ql);
      const byKey = {{}};
      (m.questions || []).forEach(q => byKey[q.page + ":" + q.number] = q);
      ql.querySelectorAll('.q').forEach(card => {{
        const q = byKey[card.getAttribute('data-page') + ":" + card.getAttribute('data-number')];
        if (q) wireFigureButtons(card, e.slug, q, m.base);
      }});
      ql.querySelectorAll('.editbtn').forEach(btn => {{
        btn.onclick = () => startEdit(btn, e.slug, m.base);
      }});
      wireReprocess(ql, e.slug, async fin => {{
        await fill();
        const st = ql.querySelector('.reprostat');
        if (st) st.textContent = fin.message || 'انجام شد';
      }});
        ql.dataset.loaded = "1";
      }};
      if (!ql.dataset.loaded) {{ await fill(); }}
      ql.style.display = "";
      ql.dataset.open = "1";
      viewLink.textContent = "بستن";
    }};
    div.querySelector("a.del").onclick = async ev => {{
      ev.preventDefault();
      if (!confirm("این آزمون پردازش‌شده و همه تصاویرش حذف شوند؟")) return;
      const r = await fetch("api/delete", {{ method:"POST", headers:{{"Content-Type":"application/json"}}, body: JSON.stringify({{slug: e.slug}}) }});
      if (r.ok) {{ div.remove(); }}
      else {{ alert("خطا در حذف"); }}
    }};
    box.appendChild(div);
  }}
}}

function startEdit(btn, slug, base) {{
  const card = btn.closest(".q");
  if (card.querySelector(".editform")) return;
  const page = parseInt(btn.getAttribute("data-page"));
  const number = parseInt(btn.getAttribute("data-number"));
  let srcobj = {{text: "", options: []}};
  try {{ srcobj = JSON.parse(decodeURIComponent(card.getAttribute("data-src") || "%7B%7D")); }} catch (e) {{}}
  const text = srcobj.text || "";
  const opts = (srcobj.options || []).slice();
  while (opts.length < 4) opts.push("");
  const form = document.createElement("div");
  form.className = "editform";
  form.innerHTML =
    '<label>صورت سوال (فرمول‌ها را با LaTeX بنویسید، مثال: $\\\\int_0^1 x^2\\\\,dx$ یا $$\\\\frac{{a}}{{b}}$$)<br><textarea class="etext" rows="4" dir="ltr">' + esc(text) + '</textarea></label>' +
    opts.map((o,i) => '<label>گزینه ' + (i+1) + '<br><input class="eopt" dir="ltr" value="' + esc(o) + '"></label>').join('') +
    '<div class="row" style="margin-top:8px"><button class="save">ثبت</button>' +
    '<button class="cancel">انصراف</button><span class="emsg"></span></div>';
  card.querySelector(".qbody").after(form);
  form.querySelector(".cancel").onclick = () => form.remove();
  form.querySelector(".save").onclick = async () => {{
    const newOpts = Array.from(form.querySelectorAll(".eopt")).map(i => i.value);
    const body = {{ slug, page, number, text: form.querySelector(".etext").value, options: newOpts }};
    form.querySelector(".emsg").textContent = "در حال ذخیره…";
    const r = await fetch("api/edit", {{ method:"POST", headers:{{"Content-Type":"application/json"}}, body: JSON.stringify(body) }});
    if (!r.ok) {{ form.querySelector(".emsg").innerHTML = '<span class="err">خطا در ذخیره</span>'; return; }}
    form.remove();
    card.querySelector(".qtext").textContent = body.text;
    card.querySelectorAll(".opts").forEach(el => el.remove());
    const optDiv = document.createElement("div");
    optDiv.className = "opts";
    optDiv.textContent = newOpts.map((o,i) => '(' + (i+1) + ') ' + o).join('  ');
    card.querySelector(".qbody").appendChild(optDiv);
    const ms = card.querySelector(".mathsrc");
    if (ms) ms.textContent = body.text + (newOpts.length ? '\\n' + newOpts.map((o,i)=>'('+(i+1)+') '+o).join('\\n') : '');
    const newRaw = encodeURIComponent(JSON.stringify({{text: body.text, options: newOpts}}));
    card.setAttribute("data-src", newRaw);
    card.querySelector(".qtext").textContent = body.text;
    const ob = card.querySelector(".qbody");
    renderMath(ob);
    if (!card.querySelector(".edited")) {{
      card.querySelector(".qhead").insertAdjacentHTML("beforeend", ' <span class="edited">✔ ویرایش‌شده</span>');
    }}
    const w = card.querySelector(".warn"); if (w) w.remove();
  }};
}}

function esc(s) {{ return (s||"").replace(/&/g,"&amp;").replace(/</g,"&lt;").replace(/>/g,"&gt;").replace(/"/g,"&quot;"); }}
function diffFa(d) {{ return ({{easy:"آسان",medium:"متوسط",hard:"سخت",very_hard:"خیلی سخت"}})[d] || d || ""; }}
function tagBadges(q) {{
  const out = [];
  if (q.subject) out.push('<span class="badge">' + esc(q.subject) + '</span>');
  if (q.difficulty) out.push('<span class="badge off">' + esc(diffFa(q.difficulty)) + '</span>');
  return out.length ? ' ' + out.join(' ') : '';
}}

function figureList(q) {{
  let imgs = Array.isArray(q.figure_images) ? q.figure_images.slice() : [];
  if (q.figure_image && imgs.indexOf(q.figure_image) < 0) imgs.unshift(q.figure_image);
  return imgs;
}}
function tableHtml(q) {{
  const tabs = Array.isArray(q.tables) ? q.tables : [];
  if (!tabs.length) return "";
  return tabs.map(t => {{
    const rows = t.rows || [];
    if (!rows.length) return "";
    const body = rows.map((row, ri) => '<tr>' + row.map(c =>
      (ri === 0 ? '<th>' + esc(c) + '</th>' : '<td>' + esc(c) + '</td>')).join('') + '</tr>').join('');
    return '<div class="tblwrap"><table>' + body + '</table></div>';
  }}).join('');
}}
function figureGalleryHtml(base, q) {{
  const imgs = figureList(q);
  if (!imgs.length) return '<div class="figs"></div>';
  return '<div class="figs">' + imgs.map((rel, i) =>
    '<span class="figitem">' +
      '<img class="thumb" src="' + base + '/' + rel + '" data-full="' + base + '/' + rel + '">' +
      '<button class="figdel" data-rel="' + esc(rel) + '" title="حذف تصویر">×</button>' +
      '<button class="figedit" data-idx="' + i + '" data-src="' + base + '/' + rel + '" title="ویرایش تصویر">ویرایش</button>' +
    '</span>').join('') + '</div>';
}}
function wireFigureButtons(card, slug, q, base) {{
  card.querySelectorAll('.figs [data-full]').forEach(el => {{
    el.onclick = ev => {{ ev.preventDefault(); showLightbox(el.getAttribute('data-full')); }};
  }});
  card.querySelectorAll('.figdel').forEach(btn => {{
    btn.onclick = async ev => {{
      ev.preventDefault();
      const rel = btn.getAttribute('data-rel');
      if (!confirm('این تصویر حذف شود؟')) return;
      const r = await fetch('api/figure-image', {{ method:'POST', headers:{{'Content-Type':'application/json'}},
        body: JSON.stringify({{slug, page: q.page, number: q.number, action:'delete', rel}}) }});
      const j = await r.json();
      if (!r.ok) {{ alert(j.error || 'خطا'); return; }}
      refreshFigureGallery(card, slug, j.question, base);
    }};
  }});
  card.querySelectorAll('.figedit').forEach(btn => {{
    btn.onclick = () => startFigureEdit(btn, slug, 'fig', btn.getAttribute('data-src'), 'replace',
      parseInt(btn.getAttribute('data-idx') || '0'),
      (qq) => refreshFigureGallery(card, slug, qq, base));
  }});
  const add = card.querySelector('.addfig');
  if (add) {{
    add.onclick = () => startFigureEdit(add, slug, 'page', add.getAttribute('data-src'), 'add', -1,
      (qq) => refreshFigureGallery(card, slug, qq, base));
  }}
}}
function refreshFigureGallery(card, slug, q, base) {{
  const gal = card.querySelector('.figs');
  if (gal) {{ gal.outerHTML = figureGalleryHtml(base, q); }}
  else {{ card.insertAdjacentHTML('beforeend', figureGalleryHtml(base, q)); }}
  wireFigureButtons(card, slug, q, base);
}}

function startFigureEdit(btn, slug, mode, src, action, index, onSaved) {{
  action = action || "replace";
  index = index || 0;
  const card = btn.closest(".q");
  const page = parseInt(btn.getAttribute("data-page"));
  const number = parseInt(btn.getAttribute("data-number"));
  const srcUrl = src;
  const ov = document.createElement("div");
  ov.className = "cropov";
  ov.innerHTML =
    '<div class="cropbox">' +
      '<div class="crophead"></div>' +
      '<div class="cropstage"></div>' +
      '<div class="cropfoot"><button class="savefig"></button> <button class="cancelfig">بستن</button> <span class="fmsg"></span></div>' +
    '</div>';
  document.body.appendChild(ov);
  const head = ov.querySelector(".crophead");
  const stage = ov.querySelector(".cropstage");
  const foot = ov.querySelector(".savefig");
  let cleanup = () => {{}};

  function close() {{ cleanup(); ov.remove(); }}
  ov.querySelector(".cancelfig").onclick = close;
  function refreshThumb(q) {{
    const im = card.querySelector("img.thumb");
    const bust = "?t=" + Date.now();
    if (im && q.figure_image) im.src = "store/" + slug + "/" + q.figure_image + bust;
    if (!card.querySelector(".figedited")) {{
      card.querySelector(".qhead").insertAdjacentHTML("beforeend", ' <span class="edited figedited">✔ شکل ویرایش‌شده</span>');
    }}
  }}

  // ---- stage 1: pick the crop box (on the page, or on the current figure) ---
  function stageCrop() {{
    head.textContent = (mode === "fig")
      ? "مرحله ۱: روی شکل فعلی، کادر بخش دلخواه را بکشید."
      : "مرحله ۱: روی تصویر صفحه، کادر شکل را بکشید.";
    stage.innerHTML = '<span class="cropstageinner"><img class="cropimg" src="' + srcUrl + '" draggable="false"><div class="selbox" style="display:none"></div></span>';
    foot.textContent = "برش";
    const img = stage.querySelector(".cropimg");
    const sel = stage.querySelector(".selbox");
    let sx=0, sy=0, dragging=false, rect=null;
    const rel = (e, r) => [Math.max(0, Math.min(r.width, e.clientX - r.left)), Math.max(0, Math.min(r.height, e.clientY - r.top))];
    function onDown(e) {{
      const r = img.getBoundingClientRect(); [sx,sy]=rel(e,r); dragging=true;
      sel.style.display="block"; sel.style.left=sx+"px"; sel.style.top=sy+"px"; sel.style.width="0"; sel.style.height="0";
    }}
    function onMove(e) {{
      if (!dragging) return;
      const r = img.getBoundingClientRect(); const [cx,cy]=rel(e,r);
      const x=Math.min(sx,cx), y=Math.min(sy,cy), w=Math.abs(cx-sx), h=Math.abs(cy-sy);
      sel.style.left=x+"px"; sel.style.top=y+"px"; sel.style.width=w+"px"; sel.style.height=h+"px";
      rect={{x,y,w,h,rw:r.width,rh:r.height}};
    }}
    function onUp() {{ dragging=false; }}
    img.addEventListener("mousedown", onDown);
    window.addEventListener("mousemove", onMove);
    window.addEventListener("mouseup", onUp);
    cleanup = () => {{ window.removeEventListener("mousemove", onMove); window.removeEventListener("mouseup", onUp); }};

    foot.onclick = () => {{
      const fmsg = ov.querySelector(".fmsg");
      if (!rect || rect.w < 5 || rect.h < 5) {{ fmsg.innerHTML = '<span class="err">کادری انتخاب نشده</span>'; return; }}
      fmsg.textContent = "";
      // crop on the client using the natural resolution of the source image
      const nw = img.naturalWidth, nh = img.naturalHeight;
      const cx = rect.x / rect.rw, cy = rect.y / rect.rh, cw = rect.w / rect.rw, chh = rect.h / rect.rh;
      const c = document.createElement("canvas");
      c.width = Math.max(1, Math.round(cw * nw));
      c.height = Math.max(1, Math.round(chh * nh));
      c.getContext("2d").drawImage(img, cx*nw, cy*nh, cw*nw, chh*nh, 0, 0, c.width, c.height);
      stageErase(c.toDataURL("image/png"));
    }};
  }}

  // ---- stage 2: erase parts of the cropped figure ---------------------------
  function stageErase(dataUrl) {{
    head.textContent = "مرحله ۲ (اختیاری): با قلم، بخش‌های اضافه را پاک کنید.";
    stage.innerHTML = '<span class="cropstageinner"><canvas class="figcanvas"></canvas></span>';
    foot.textContent = "ثبت شکل";
    cleanup = () => {{}};
    const canvas = stage.querySelector(".figcanvas");
    const ctx = canvas.getContext("2d");
    const img = new Image();
    let drawing=false;

    img.onload = () => {{
      canvas.width = img.naturalWidth; canvas.height = img.naturalHeight;
      ctx.drawImage(img, 0, 0);
    }};
    img.crossOrigin = "anonymous";
    img.src = dataUrl;

    const pos = (e) => {{
      const r = canvas.getBoundingClientRect();
      return [Math.max(0,Math.min(1,(e.clientX-r.left)/r.width)), Math.max(0,Math.min(1,(e.clientY-r.top)/r.height))];
    }};
    const radiusFrac = 0.012;
    function dot(p) {{
      const r = radiusFrac*canvas.width;
      ctx.fillStyle = "white";
      ctx.beginPath(); ctx.arc(p[0]*canvas.width, p[1]*canvas.height, r, 0, 2*Math.PI); ctx.fill();
    }}
    let prev=null;
    function start(e) {{ drawing=true; prev=pos(e); dot(prev); }}
    function move(e) {{
      if (!drawing) return;
      const p=pos(e);
      const r=radiusFrac*canvas.width;
      ctx.strokeStyle="white"; ctx.lineWidth=2*r; ctx.lineCap="round"; ctx.lineJoin="round";
      ctx.beginPath(); ctx.moveTo(prev[0]*canvas.width,prev[1]*canvas.height); ctx.lineTo(p[0]*canvas.width,p[1]*canvas.height); ctx.stroke();
      dot(p); prev=p;
    }}
    function end() {{ drawing=false; prev=null; }}
    canvas.addEventListener("mousedown", start);
    canvas.addEventListener("mousemove", move);
    window.addEventListener("mouseup", end);
    cleanup = () => {{ window.removeEventListener("mouseup", end); }};

    foot.onclick = async () => {{
      const fmsg = ov.querySelector(".fmsg");
      fmsg.textContent = "در حال ذخیره…";
      const body = {{slug, page, number, image: canvas.toDataURL("image/png")}};
      if (action === "add") body.action = "add";
      else body.index = index;
      const r = await fetch("api/figure-image", {{ method:"POST", headers:{{"Content-Type":"application/json"}},
        body: JSON.stringify(body) }});
      const j = await r.json();
      if (!r.ok) {{ fmsg.innerHTML = '<span class="err">' + (j.error||"خطا") + '</span>'; return; }}
      if (onSaved) onSaved(j.question); else refreshThumb(j.question);
      fmsg.innerHTML = '<span style="color:var(--ok)">ذخیره شد</span>';
    }};
  }}

  stageCrop();
}}

function showLightbox(src) {{
  const ov = document.createElement("div");
  ov.className = "lightbox";
  ov.innerHTML = '<img src="' + src + '">';
  ov.onclick = () => ov.remove();
  document.body.appendChild(ov);
}}
function renderMath(el) {{
  if (!window.renderMathInElement) return;
  renderMathInElement(el, {{
    delimiters: [
      {{left:"$$", right:"$$", display:true}},
      {{left:"\\\\[", right:"\\\\]", display:true}},
      {{left:"$", right:"$", display:false}},
      {{left:"\\\\(", right:"\\\\)", display:false}},
      {{left:"\\\\begin{{equation}}", right:"\\\\end{{equation}}", display:true}}
    ],
    throwOnError: false,
    errorColor: "#e5534b"
  }});
}}
// ---- exam builder ----
let BUILD_EXAMS = [];
let BUILD_METAS = {{}};
function docOrdered(qs) {{
  return qs.map((q, i) => [q, i]).sort((A, B) => {{
    const a = A[0], b = B[0];
    if (a.page !== b.page) return a.page - b.page;
    const ya = a.question_bbox ? a.question_bbox[1] : Infinity;
    const yb = b.question_bbox ? b.question_bbox[1] : Infinity;
    if (ya !== yb) return ya - yb;
    const xa = a.question_bbox ? a.question_bbox[0] : 0;
    const xb = b.question_bbox ? b.question_bbox[0] : 0;
    if (xa !== xb) return xb - xa;
    return A[1] - B[1];
  }}).map(p => p[0]);
}}
async function loadBuildExams() {{
  const all = await (await fetch("api/exams")).json();
  BUILD_EXAMS = all.slice().sort((a, b) => (a.kind === "answers") - (b.kind === "answers"));
  const box = $("buildExams");
  if (!BUILD_EXAMS.length) {{ box.textContent = "(هنوز چیزی پردازش نشده)"; return; }}
  box.innerHTML = BUILD_EXAMS.map(e =>
    '<label class="row" style="gap:6px;margin-bottom:4px"><input type="checkbox" class="bexam" value="' + e.slug + '"> ' +
    esc(e.file) + ' <span class="qmeta">(' + e.count + (e.kind === "answers" ? ' پاسخ‌نامه' : ' سوال') + ')</span></label>').join('');
  const ansSel = $("smAnswer");
  ansSel.innerHTML = '<option value="">بدون پاسخ‌نامه</option>' + BUILD_EXAMS.filter(e => e.kind === "answers")
    .map(e => '<option value="' + e.slug + '">' + esc(e.file) + '</option>').join('');
}}
$("loadQs").onclick = async () => {{
  const slugs = Array.from(document.querySelectorAll(".bexam:checked")).map(c => c.value);
  const box = $("buildQuestions");
  if (!slugs.length) {{ $("buildStatus").textContent = "هیچ منبعی انتخاب نشده"; return; }}
  $("buildStatus").textContent = "در حال بارگذاری…";
  box.innerHTML = "";
  for (const slug of slugs) {{
    const m = await (await fetch("api/exam?slug=" + slug)).json();
    BUILD_METAS[slug] = m;
    const bk = document.createElement("div");
    bk.className = "bk";
    const isAns = m.kind === "answers";
    const all = m.questions || [];
    const rows = docOrdered(all).map(q => {{
      const idx = all.indexOf(q);
      const opts = (q.options || []).map((o,i) => '(' + (i+1) + ') ' + o).join('  ');
      const fig = q.figure_image ? '<img src="' + m.base + '/' + q.figure_image + '">' : '';
      const label = (isAns ? 'پاسخ ' : 'سوال ') + (q.number == null ? '—' : q.number) + ' (صفحه ' + (q.page+1) + ')' + tagBadges(q);
      const body = isAns && !q.text && !(q.options || []).length ? (q.explanation || '') : (q.text || '');
      return '<label class="qsel"><input type="checkbox" class="qpick" data-slug="' + slug + '" data-idx="' + idx + '" data-page="' + q.page + '" data-number="' + (q.number == null ? '' : q.number) + '">' +
        '<span><span class="qmeta">' + label + '</span><div class="qtext">' + esc(body) + '</div><div class="opts">' + esc(opts) + '</div>' + fig + '</span></label>';
    }}).join('');
    bk.innerHTML = '<h3>' + esc(m.file) + ' <span class="qmeta">(' + (isAns ? 'پاسخ‌نامه' : 'آزمون') + ')</span></h3>' + rows;
    box.appendChild(bk);
    renderMath(bk);
  }}
  $("buildStatus").textContent = "";
  $("pairPanel").style.display = "none";
  $("buildBar").style.display = "flex";
  updateSelCount();
  box.querySelectorAll(".qpick").forEach(c => c.onchange = updateSelCount);
}};
function updateSelCount() {{
  const picks = Array.from(document.querySelectorAll(".qpick:checked"));
  const questionCount = picks.filter(c => buildItemKind(c.getAttribute("data-slug")) !== "answers").length;
  $("selCount").textContent = picks.length.toLocaleString("fa-IR");
  const start = parseInt($("startNum").value) || 1;
  $("endNum").value = questionCount ? start + questionCount - 1 : start;
}}
$("startNum").oninput = updateSelCount;

function selectedPicks() {{
  return Array.from(document.querySelectorAll(".qpick:checked")).map(c => {{
    const num = c.getAttribute("data-number");
    return {{
      slug: c.getAttribute("data-slug"),
      idx: parseInt(c.getAttribute("data-idx")),
      page: parseInt(c.getAttribute("data-page")),
      number: num === "" ? null : parseInt(num),
    }};
  }});
}}
function buildItemKind(slug) {{
  const m = BUILD_METAS[slug];
  return m ? (m.kind || "exam") : "exam";
}}
function buildItemInfo(slug, idx) {{
  const m = BUILD_METAS[slug];
  if (!m || !m.questions || idx == null) return null;
  return m.questions[idx] || null;
}}
function selectedSourceSlugs() {{
  return new Set(Array.from(document.querySelectorAll(".bexam:checked")).map(c => c.value));
}}
function answerPool() {{
  const seen = {{}};
  const out = [];
  selectedSourceSlugs().forEach(slug => {{
    const m = BUILD_METAS[slug];
    if (!m || m.kind !== "answers") return;
    (m.questions || []).forEach((q, idx) => {{
      const id = slug + "#" + idx;
      if (seen[id]) return;
      seen[id] = 1;
      out.push({{ slug: slug, idx: idx, number: q.number, page: q.page, file: m.file }});
    }});
  }});
  return out;
}}
function questionLabel(q) {{
  const m = BUILD_METAS[q.slug];
  const num = q.number == null ? "—" : q.number;
  return "سوال " + num + " — " + ((m && m.file) || q.slug);
}}
function computePairing(picks) {{
  const questions = [];
  const pickedAnswers = [];
  picks.forEach(p => {{
    if (buildItemKind(p.slug) === "answers") pickedAnswers.push(p);
    else questions.push(p);
  }});
  const sourceAnswers = answerPool();
  const requireAnswers = sourceAnswers.length > 0 || pickedAnswers.length > 0;
  const ansMap = [];
  const rows = [];
  const pool = pickedAnswers.length ? pickedAnswers : sourceAnswers;
  if (!requireAnswers || !questions.length) {{
    return {{ picks: picks, questions: questions, rows: rows, ansMap: ansMap,
             pool: sourceAnswers, requireAnswers: requireAnswers, ok: true }};
  }}
  const byNum = {{}};
  pool.forEach(a => {{
    if (a.number == null) return;
    const k = String(a.number);
    (byNum[k] = byNum[k] || []).push(a);
  }});
  const qNumCounts = {{}};
  questions.forEach(q => {{
    if (q.number == null) return;
    const k = String(q.number);
    qNumCounts[k] = (qNumCounts[k] || 0) + 1;
  }});
  questions.forEach(q => {{
    const cand = (q.number != null && byNum[String(q.number)]) ? byNum[String(q.number)] : [];
    if (q.number != null && qNumCounts[String(q.number)] > 1) {{
      rows.push({{ q: q, cand: cand }});
    }} else if (cand.length === 1) {{
      ansMap.push({{ q: q.slug + "#" + q.idx, a: cand[0].slug + "#" + cand[0].idx }});
    }} else {{
      rows.push({{ q: q, cand: cand }});
    }}
  }});
  return {{ picks: picks, questions: questions, rows: rows, ansMap: ansMap,
           pool: sourceAnswers.length ? sourceAnswers : pool,
           requireAnswers: requireAnswers, ok: rows.length === 0 }};
}}
function renderPairPanel(pairing) {{
  const box = $("pairPanel");
  if (!pairing.requireAnswers || pairing.ok) {{ box.style.display = "none"; return; }}
  if (!pairing.pool.length) {{
    box.style.display = "block";
    box.innerHTML = '<b>جفت‌سازی پاسخ‌ها</b><div class="err">هیچ پاسخ‌نامه‌ای در منابع انتخاب‌شده پیدا نشد.</div>';
    box.scrollIntoView({{behavior:"smooth", block:"start"}});
    return;
  }}
  const rowsHtml = pairing.rows.map(row => {{
    const qid = row.q.slug + "#" + row.q.idx;
    const candidateIds = new Set((row.cand || []).map(a => a.slug + "#" + a.idx));
    const options = ['<option value="">— انتخاب پاسخ —</option>'].concat(pairing.pool.map(a => {{
      const id = a.slug + "#" + a.idx;
      const label = (a.file || a.slug) + " — پاسخ " + (a.number == null ? "—" : a.number);
      return '<option value="' + id + '"' + (candidateIds.has(id) ? ' selected' : '') + '>' + esc(label) + '</option>';
    }})).join('');
    return '<div class="pairrow"><span style="flex:1">' + esc(questionLabel(row.q)) +
      '</span><select data-q="' + qid + '">' + options + '</select></div>';
  }}).join('');
  box.style.display = "block";
  box.innerHTML = '<b>جفت‌سازی پاسخ‌ها</b><div class="qmeta">' + pairing.rows.length +
    ' سوال پاسخ قطعی ندارد. برای هر کدام پاسخ را انتخاب و تأیید کن.</div>' + rowsHtml +
    '<div class="row" style="margin-top:10px"><button id="pairConfirm">تأیید و ساخت آزمون‌ها</button></div>';
  $("pairConfirm").onclick = () => {{
    const map = pairing.ansMap.slice();
    let missing = false;
    box.querySelectorAll("select[data-q]").forEach(sel => {{
      if (!sel.value) {{ missing = true; return; }}
      map.push({{ q: sel.getAttribute("data-q"), a: sel.value }});
    }});
    if (missing) {{ buildFeedback('<span class="err">برای همهٔ سوال‌ها پاسخ انتخاب کن</span>'); return; }}
    runBuild(pairing.picks, map);
  }};
  box.scrollIntoView({{behavior:"smooth", block:"start"}});
}}
function buildFeedback(html) {{
  $("buildMsg").innerHTML = html;
  $("buildStatus").innerHTML = html;
}}
function reviewReportHtml(j) {{
  let h = "";
  if (j.review_error) {{
    h += '<div class="status" style="margin-top:8px;color:var(--err)">بازبینی AI انجام نشد: ' + esc(j.review_error) + '</div>';
  }}
  if (j.review) {{
    const r = j.review;
    const issues = r.issues || [];
    const state = r.ok ? "ظاهر سالم است" : "ایراد چیدمانی دارد";
    h += '<div class="status" style="margin-top:8px"><b>بازبینی AI (' + esc(r.model || "") + '):</b> ' +
      esc(r.summary || state) + '</div>';
    if (issues.length) {{
      h += '<ul style="margin:4px 0 0;padding-right:18px">' + issues.map(it =>
        '<li>' + esc(it.issue || it.message || "") +
        (it.fix ? ' — <span class="qmeta">' + esc(it.fix) + '</span>' : '') + '</li>').join("") + '</ul>';
    }}
    if (j.auto_fixed) {{
      h += '<div class="qmeta" style="margin-top:4px">اصلاح خودکار با تنظیمات محافظه‌کارانه (فونت کوچک‌تر، حداکثر ۲ ستون گزینه، شکل کوچک‌تر) اعمال شد.</div>';
    }}
  }}
  return h;
}}
$("reviewAI").onchange = () => {{
  const on = $("reviewAI").checked;
  $("autoFixAI").disabled = !on;
  $("autoFixWrap").style.opacity = on ? "1" : ".55";
}};
async function runBuild(picks, answerMap) {{
  const start = parseInt($("startNum").value) || 1;
  const title = $("examTitle").value || "آزمون";
  const count = Math.max(1, parseInt($("variantCount").value) || 4);
  const seedText = $("buildSeed").value.trim();
  const payload = {{
    selections: picks,
    title: title,
    start: start,
    variants: count,
    seed: seedText || null,
    shuffle_questions: $("shuffleQs").checked,
    shuffle_options: $("shuffleOpts").checked,
    answer_map: answerMap || [],
    review_ai: $("reviewAI").checked,
    review_autofix: $("autoFixAI").checked,
  }};
  buildFeedback("در حال ساخت " + count + " نسخه…" +
    ($("reviewAI").checked ? " و بازبینی AI" : ""));
  const r = await fetch("api/build", {{ method:"POST", headers:{{"Content-Type":"application/json"}},
    body: JSON.stringify(payload) }});
  const j = await r.json();
  if (!r.ok) {{
    buildFeedback('<span class="err">' + esc(j.error || "خطا") + '</span>');
    return;
  }}
  const names = (j.files || []).join("، ");
  buildFeedback('<a class="img" href="' + j.url + '" download>دانلود بستهٔ ZIP</a>' +
    (names ? ' <span class="qmeta">(' + esc(names) + ')</span>' : ''));
  if (j.review || j.review_error) {{
    $("buildStatus").innerHTML += reviewReportHtml(j);
    $("buildMsg").innerHTML += (j.review && j.review.ok)
      ? ' <span class="qmeta">✓ بازبینی AI</span>'
      : ' <span class="qmeta">⚠ بازبینی AI</span>';
  }}
  window.location = j.url;
}}
$("buildDocx").onclick = async () => {{
  const picks = selectedPicks();
  if (!picks.length) {{ buildFeedback("هیچ موردی انتخاب نشده"); return; }}
  const pairing = computePairing(picks);
  if (!pairing.ok) {{ renderPairPanel(pairing); return; }}
  $("pairPanel").style.display = "none";
  await runBuild(picks, pairing.ansMap);
}};
// ---- answer sheets (پاسخ‌نامه) ----
$("pdfA").onchange = () => renderFileRanges($("pdfA"), $("fileRangesA"));

$("formA").addEventListener("submit", async ev => {{
  ev.preventDefault();
  const items = fileItems($("pdfA"), $("fileRangesA"));
  if (!items.length) return;
  $("goA").disabled = true;
  await runQueue(items, {{
    statusEl: $("statusA"), fillEl: $("fillA"), goEl: $("goA"), reload: loadSheets, unit: "پاسخ",
    formData: it => {{
      const fd = new FormData();
      fd.append("pdf", it.file);
      fd.append("model", $("modelA").value);
      fd.append("concurrency", $("concurrencyA").value || "1");
      fd.append("force", $("forceA").checked ? "1" : "0");
      fd.append("kind", "answers");
      if (it.from) fd.append("from", it.from);
      if (it.to) fd.append("to", it.to);
      if (it.count) fd.append("count", it.count);
      return fd;
    }},
  }});
}});

async function loadSheets() {{
  const exams = await (await fetch("api/exams")).json();
  const sheets = exams.filter(e => e.kind === "answers");
  const box = $("sheets");
  if (!sheets.length) {{ box.textContent = "(هنوز پاسخ‌نامه‌ای ذخیره نشده)"; return; }}
  box.innerHTML = "";
  for (const e of sheets) {{
    const div = document.createElement("div");
    div.className = "exam";
    div.innerHTML = '<b>' + e.file + '</b> <span class="meta">— ' + e.count + ' پاسخ / ' + e.page_count + ' صفحه' +
      (e.edited_count ? ' / <span style="color:var(--ok)">' + e.edited_count + ' ویرایش‌شده</span>' : '') + '</span> ' +
      '<a class="img" href="#" data-slug="' + e.slug + '">نمایش پاسخ‌ها</a> ' +
      '<a class="img del" href="#" data-slug="' + e.slug + '" style="color:var(--err)">حذف</a><div class="qlist"></div>';
    const viewLink = div.querySelector("a:not(.del)");
    viewLink.onclick = async ev => {{
      ev.preventDefault();
      const ql = div.querySelector(".qlist");
      if (ql.dataset.open) {{
        ql.style.display = "none";
        delete ql.dataset.open;
        viewLink.textContent = "نمایش پاسخ‌ها";
        return;
      }}
      const fill = async () => {{
        const m = await (await fetch("api/exam?slug=" + e.slug)).json();
        div.querySelector(".meta").innerHTML = '— ' + m.count + ' پاسخ / ' + m.page_count + ' صفحه' +
          (m.edited_count ? ' / <span style="color:var(--ok)">' + m.edited_count + ' ویرایش‌شده</span>' : '');
        ql.innerHTML = m.questions.map(q => ansCard(m, q)).join('') + failedPagesHtml(m);
        renderMath(ql);
        const byKey = {{}};
        (m.questions || []).forEach(q => byKey[q.page + ":" + q.number] = q);
        ql.querySelectorAll('.q').forEach(card => {{
          const q = byKey[card.getAttribute('data-page') + ":" + card.getAttribute('data-number')];
          if (q) wireFigureButtons(card, e.slug, q, m.base);
        }});
        ql.querySelectorAll('.editbtn').forEach(btn => {{
          btn.onclick = () => startAnsEdit(btn, e.slug);
        }});
        wireReprocess(ql, e.slug, async fin => {{
          await fill();
          const st = ql.querySelector('.reprostat');
          if (st) st.textContent = fin.message || 'انجام شد';
        }});
        ql.dataset.loaded = "1";
      }};
      if (!ql.dataset.loaded) {{ await fill(); }}
      ql.style.display = "";
      ql.dataset.open = "1";
      viewLink.textContent = "بستن";
    }};
    div.querySelector("a.del").onclick = async ev => {{
      ev.preventDefault();
      if (!confirm("این پاسخ‌نامه و همه تصاویرش حذف شوند؟")) return;
      const r = await fetch("api/delete", {{ method:"POST", headers:{{"Content-Type":"application/json"}}, body: JSON.stringify({{slug: e.slug}}) }});
      if (r.ok) {{ div.remove(); }}
      else {{ alert("خطا در حذف"); }}
    }};
    box.appendChild(div);
  }}
}}

function ansCard(m, q) {{
  const hasOpts = (q.options || []).length > 0;
  const opts = hasOpts ? (q.options || []).map((o,i) =>
    '<span class="opt' + (q.correct === i+1 ? ' good' : '') + '">(' + (i+1) + ') ' + esc(o) + '</span>').join('') : '';
  const corr = q.correct ? '<span class="badge">گزینهٔ صحیح: ' + q.correct + '</span>'
                         : '<span class="badge off">گزینهٔ صحیح نامشخص</span>';
  const stmt = q.text ? '<div class="qtext">' + esc(q.text) + '</div>'
                      : '<div class="qtext" style="color:var(--mut)">(صورت سوال در پاسخ‌نامه چاپ نشده)</div>';
  const optsHtml = hasOpts ? '<div class="opts">' + opts + '</div>' : '';
  const exp = q.explanation ? '<div class="exp">' + esc(q.explanation) + '</div>' : '';
  const figs = figureGalleryHtml(m.base, q);
  const full = q.question_image ? '<a class="img" href="#" data-full="' + m.base + '/' + q.question_image + '">تصویر کل بلوک</a>' : '';
  const pagefull = q.page_image ? ' <a class="img" href="#" data-full="' + m.base + '/' + q.page_image + '">تصویر صفحه</a>' : '';
  const edited = q.edited ? ' <span class="edited">✔ ویرایش‌شده</span>' : '';
  const btn = '<button class="editbtn" data-page="' + q.page + '" data-number="' + q.number + '">ویرایش</button>';
  const addbtn = q.page_image ? '<button class="figbtn addfig" data-page="' + q.page + '" data-number="' + q.number + '" data-src="' + m.base + '/' + q.page_image + '">افزودن تصویر از صفحه</button>' : '';
  const raw = encodeURIComponent(JSON.stringify({{text: q.text || "", options: q.options || [], explanation: q.explanation || "", correct: q.correct || null}}));
  return '<div class="q ans" data-page="' + q.page + '" data-number="' + q.number + '" data-src="' + raw + '">' +
    '<div class="qhead"><span class="num">پاسخ ' + q.number + '</span> (صفحه ' + (q.page+1) + ') ' + tagBadges(q) + corr + edited + btn + addbtn + '</div>' +
    stmt + optsHtml + exp + figs + tableHtml(q) + full + pagefull + '</div>';
}}

function startAnsEdit(btn, slug) {{
  const card = btn.closest(".q");
  if (card.querySelector(".editform")) return;
  const page = parseInt(btn.getAttribute("data-page"));
  const number = parseInt(btn.getAttribute("data-number"));
  let srcobj = {{}};
  try {{ srcobj = JSON.parse(decodeURIComponent(card.getAttribute("data-src") || "%7B%7D")); }} catch (e) {{}}
  const text = srcobj.text || "";
  const opts = (srcobj.options || []).slice();
  while (opts.length < 4) opts.push("");
  const correct = srcobj.correct || "";
  const expl = srcobj.explanation || "";
  const form = document.createElement("div");
  form.className = "editform";
  form.innerHTML =
    '<label>گزینهٔ صحیح<br><select class="ecorrect" style="background:#0f1115;color:var(--fg);border:1px solid var(--line);border-radius:6px;padding:6px 8px">' +
    '<option value="">—</option>' +
    [1,2,3,4].map(n => '<option value="' + n + '"' + (String(correct) === String(n) ? ' selected' : '') + '>' + n + '</option>').join('') +
    '</select></label>' +
    '<label>صورت سوال (فرمول‌ها را با LaTeX بنویسید، مثال: $\\\\int_0^1 x^2\\\\,dx$)<br><textarea class="etext" rows="3" dir="ltr">' + esc(text) + '</textarea></label>' +
    opts.map((o,i) => '<label>گزینه ' + (i+1) + '<br><input class="eopt" dir="ltr" value="' + esc(o) + '"></label>').join('') +
    '<label>تشریحی (فرمول‌ها را با LaTeX بنویسید)<br><textarea class="eexp" rows="6" dir="ltr">' + esc(expl) + '</textarea></label>' +
    '<div class="row" style="margin-top:8px"><button class="save">ثبت</button>' +
    '<button class="cancel">انصراف</button><span class="emsg"></span></div>';
  card.querySelector(".qhead").after(form);
  form.querySelector(".cancel").onclick = () => form.remove();
  form.querySelector(".save").onclick = async () => {{
    const newOpts = Array.from(form.querySelectorAll(".eopt")).map(i => i.value);
    const cval = form.querySelector(".ecorrect").value;
    const body = {{ slug, page, number,
      text: form.querySelector(".etext").value,
      options: newOpts,
      explanation: form.querySelector(".eexp").value }};
    if (cval) body.correct = parseInt(cval);
    form.querySelector(".emsg").textContent = "در حال ذخیره…";
    const r = await fetch("api/edit", {{ method:"POST", headers:{{"Content-Type":"application/json"}}, body: JSON.stringify(body) }});
    if (!r.ok) {{ form.querySelector(".emsg").innerHTML = '<span class="err">خطا در ذخیره</span>'; return; }}
    form.remove();
    const stmt = card.querySelector(".qtext");
    if (stmt) stmt.textContent = body.text;
    let optDiv = card.querySelector(".opts");
    if (!optDiv) {{
      optDiv = document.createElement("div");
      optDiv.className = "opts";
      const expRef = card.querySelector(".exp");
      if (expRef) expRef.before(optDiv); else if (stmt) stmt.after(optDiv); else card.appendChild(optDiv);
    }}
    optDiv.innerHTML = newOpts.map((o,i) =>
      '<span class="opt' + (body.correct === i+1 ? ' good' : '') + '">(' + (i+1) + ') ' + esc(o) + '</span>').join('');
    let expDiv = card.querySelector(".exp");
    if (!expDiv) {{ expDiv = document.createElement("div"); expDiv.className = "exp"; card.appendChild(expDiv); }}
    expDiv.textContent = body.explanation;
    const badge = card.querySelector(".badge");
    if (badge) {{
      badge.textContent = body.correct ? 'گزینهٔ صحیح: ' + body.correct : 'گزینهٔ صحیح نامشخص';
      badge.classList.toggle("off", !body.correct);
    }}
    const newRaw = encodeURIComponent(JSON.stringify({{text: body.text, options: newOpts, explanation: body.explanation, correct: body.correct || null}}));
    card.setAttribute("data-src", newRaw);
    renderMath(card);
    if (!card.querySelector(".edited")) {{
      card.querySelector(".qhead").insertAdjacentHTML("beforeend", ' <span class="edited">✔ ویرایش‌شده</span>');
    }}
  }};
}}

// ---- Seemorgh import ----
function smBase() {{
  return ($("smUrl").value || "").trim().replace(/\\/+$/, "");
}}
$("smLoadBanks").onclick = async () => {{
  const base = smBase();
  const token = $("smToken").value.trim();
  const st = $("smStatus");
  if (!base || !token) {{ st.innerHTML = '<span class="err">آدرس سیمرغ و کد اتصال لازم است</span>'; return; }}
  st.textContent = "در حال دریافت بانک‌ها…";
  try {{
    const r = await fetch(base + "/api/qprep/banks?token=" + encodeURIComponent(token));
    const j = await r.json();
    if (!r.ok || !j.ok) throw new Error(j.error || "خطا");
    const sel = $("smBank");
    sel.innerHTML = (j.banks || []).map(b =>
      '<option value="' + b.id + '">' + esc(b.title) + ' (' + b.total + ' سوال)</option>').join('') ||
      '<option value="">بانکی پیدا نشد؛ اول در سیمرغ بسازید</option>';
    st.innerHTML = '<span style="color:var(--ok)">' +
      (j.banks || []).length + ' بانک برای ' + esc(j.owner || "") + ' دریافت شد</span>';
  }} catch (e) {{
    st.innerHTML = '<span class="err">خطا: ' + esc(e.message || e) + '</span>';
  }}
}};

async function smAnswerMap() {{
  const slug = $("smAnswer").value;
  if (!slug) return {{}};
  const m = BUILD_METAS[slug] || await (await fetch("api/exam?slug=" + slug)).json();
  BUILD_METAS[slug] = m;
  const map = {{}};
  for (const q of (m.questions || [])) {{
    if (q.number == null) continue;
    map[String(q.number)] = q;
  }}
  return map;
}}

$("smImport").onclick = async () => {{
  const base = smBase();
  const token = $("smToken").value.trim();
  const bankId = $("smBank").value;
  const st = $("smStatus");
  if (!base || !token || !bankId) {{
    st.innerHTML = '<span class="err">آدرس، کد اتصال و بانک مقصد را کامل کنید</span>';
    return;
  }}
  const picks = Array.from(document.querySelectorAll(".qpick:checked")).map(c => ({{
    slug: c.getAttribute("data-slug"),
    idx: parseInt(c.getAttribute("data-idx")),
    page: parseInt(c.getAttribute("data-page")),
    number: c.getAttribute("data-number") === "" ? null : parseInt(c.getAttribute("data-number")),
  }}));
  if (!picks.length) {{ st.innerHTML = '<span class="err">هیچ سوالی انتخاب نشده است</span>'; return; }}

  st.textContent = "در حال آماده‌سازی…";
  const answers = await smAnswerMap();
  const questions = [];
  for (const pick of picks) {{
    const m = BUILD_METAS[pick.slug] || await (await fetch("api/exam?slug=" + pick.slug)).json();
    BUILD_METAS[pick.slug] = m;
    const q = (m.questions || [])[pick.idx];
    if (!q) continue;
    const ans = pick.number == null ? null : answers[String(pick.number)];
    const body = (q.text || "").trim() || (ans && ans.text ? ans.text : "") || (q.explanation || "");
    if (!body) continue;
    questions.push({{
      body,
      options: (q.options && q.options.length ? q.options : (ans && ans.options) || []),
      correct: (ans && ans.correct) || q.correct || null,
      explanation: (ans && ans.explanation) || q.explanation || "",
      subject: q.subject || "",
      difficulty: q.difficulty || "medium",
      topic: "",
      score: 1,
      tags: "qprep",
      externalKey: "qprep:" + pick.slug + ":" + pick.page + ":" + (pick.number == null ? pick.idx : pick.number),
      sourceRef: "صفحه " + (pick.page + 1) + (pick.number == null ? "" : " / سوال " + pick.number),
    }});
  }}
  if (!questions.length) {{ st.innerHTML = '<span class="err">سوال قابل‌افزودنی پیدا نشد</span>'; return; }}

  st.textContent = "در حال ارسال " + questions.length + " سوال به سیمرغ…";
  try {{
    const r = await fetch(base + "/api/qprep/import", {{
      method: "POST",
      headers: {{ "Content-Type": "application/json" }},
      body: JSON.stringify({{
        token, bankId, questions,
        source: {{
          type: $("smSourceType").value,
          title: $("smSourceTitle").value.trim(),
          year: $("smSourceYear").value.trim(),
          date: $("smSourceDate").value.trim(),
        }},
      }}),
    }});
    const j = await r.json();
    if (!r.ok || !j.ok) throw new Error(j.error || "خطا");
    let msg = '<span style="color:var(--ok)">' + j.imported + ' سوال به «' + esc(j.bank.title) + '» افزوده شد</span>';
    if (j.skipped) msg += ' <span class="qmeta">/ ' + j.skipped + ' تکراری رد شد</span>';
    if (j.errors && j.errors.length) msg += '<div class="err">' + j.errors.map(esc).join('<br>') + '</div>';
    if (j.createdSubjects && j.createdSubjects.length) msg += '<div class="qmeta">درس‌های ساخته‌شده: ' + esc(j.createdSubjects.join("، ")) + '</div>';
    st.innerHTML = msg;
  }} catch (e) {{
    st.innerHTML = '<span class="err">خطا: ' + esc(e.message || e) + '</span>';
  }}
}};

$("smRetag").onclick = async () => {{
  const slugs = Array.from(document.querySelectorAll(".bexam:checked")).map(c => c.value);
  const st = $("smStatus");
  if (!slugs.length) {{ st.innerHTML = '<span class="err">اول منابع را در بالا تیک بزنید</span>'; return; }}
  st.textContent = "در حال تگ‌گذاری…";
  try {{
    const r = await fetch("api/retag", {{ method: "POST", headers: {{ "Content-Type": "application/json" }}, body: JSON.stringify({{ slugs }}) }});
    const j = await r.json();
    if (!r.ok || j.error) throw new Error(j.error || "خطا");
    st.innerHTML = '<span style="color:var(--ok)">تگ‌گذاری انجام شد؛ صفحه را برای دیدن تگ‌ها دوباره باز کنید</span>';
    BUILD_METAS = {{}};
  }} catch (e) {{
    st.innerHTML = '<span class="err">خطا: ' + esc(e.message || e) + '</span>';
  }}
}};

loadExams();

// ---- tabs (attached last, after all functions above are declared) ----
document.querySelectorAll(".tab").forEach(t => {{
  t.onclick = () => {{
    document.querySelectorAll(".tab").forEach(x => x.classList.toggle("active", x === t));
    document.querySelectorAll(".tabpage").forEach(p => p.classList.remove("active"));
    document.getElementById("tab-" + t.getAttribute("data-tab")).classList.add("active");
    if (t.getAttribute("data-tab") === "build" && typeof loadBuildExams === "function") loadBuildExams();
    if (t.getAttribute("data-tab") === "ans" && typeof loadSheets === "function") loadSheets();
  }};
}});
loadExams();
</script>
</body>
</html>
"""


def parse_multipart(body: bytes, boundary: bytes) -> dict[str, tuple[str, bytes]]:
    """Minimal multipart/form-data parser (Python 3.13 removed cgi).

    Returns {field_name: (filename, value_bytes)}; filename is "" for plain fields.
    """
    out: dict[str, tuple[str, bytes]] = {}
    delim = b"--" + boundary
    parts = body.split(delim)
    for part in parts[1:]:
        if part.strip() in (b"", b"--"):
            continue
        if part.startswith(b"\r\n"):
            part = part[2:]
        head, sep, data = part.partition(b"\r\n\r\n")
        if not sep:
            continue
        if data.endswith(b"\r\n"):
            data = data[:-2]
        headers = {}
        for line in head.split(b"\r\n"):
            if b":" in line:
                k, v = line.split(b":", 1)
                headers[k.strip().lower()] = v.strip()
        disp = headers.get(b"content-disposition", b"").decode("utf-8", "replace")
        name = re.search(r'name="([^"]*)"', disp)
        if not name:
            continue
        fname = re.search(r'filename="([^"]*)"', disp)
        out[name.group(1)] = (fname.group(1) if fname else "", data)
    return out


def _model_options(models: list[str], default: str) -> str:
    return "".join(
        f'<option value="{m}"{" selected" if m == default else ""}>{m}</option>'
        for m in models
    )


def _render_page() -> str:
    models = qprep.list_vlm_models() or [qprep.DEFAULT_MODEL]
    default = qprep.DEFAULT_MODEL if qprep.DEFAULT_MODEL in models else models[0]
    ans_default = "qwen3.8-flash" if "qwen3.8-flash" in models else default
    return PAGE.format(options=_model_options(models, default),
                       ans_options=_model_options(models, ans_default),
                       concurrency=qprep.DEFAULT_CONCURRENCY)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):  # quiet
        pass

    def _send(self, code: int, body: bytes, ctype="application/json"):
        self.send_response(code)
        self.send_header("Content-Type", ctype + "; charset=utf-8")
        if ctype == "text/html":
            self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj, code=200):
        self._send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"))

    def do_GET(self):
        u = urlparse(self.path)
        if u.path in ("/", "/index.html"):
            self._send(200, _render_page().encode("utf-8"), "text/html")
        elif u.path == "/api/exams":
            self._json(qprep.load_index(STORE))
        elif u.path == "/api/exam":
            slug = parse_qs(u.query).get("slug", [""])[0]
            try:
                meta = qprep.load_meta(STORE, slug)
            except qprep.QPrepError as e:
                self._json({"error": str(e)}, 404)
                return
            meta = dict(meta)
            meta["base"] = f"store/{slug}"
            self._json(meta)
        elif u.path == "/api/progress":
            job = parse_qs(u.query).get("job", [""])[0]
            with LOCK:
                self._json(JOBS.get(job, {"status": "unknown"}))
        elif u.path.startswith("/store/"):
            rel = u.path[len("/store/"):]
            self._serve_file(STORE / rel)
        elif u.path.startswith("/build/"):
            rel = u.path[len("/build/"):].lstrip("/")
            self._serve_file(BUILD_DIR / rel)
        elif u.path.startswith("/static/"):
            self._serve_file(HERE / u.path.lstrip("/"))
        else:
            self._json({"error": "not found"}, 404)

    def do_POST(self):
        u = urlparse(self.path)
        if u.path == "/api/reprocess":
            self._handle_reprocess()
            return
        if u.path == "/api/edit":
            self._handle_edit()
            return
        if u.path == "/api/delete":
            self._handle_delete()
            return
        if u.path == "/api/figure":
            self._handle_figure()
            return
        if u.path == "/api/figure-edit":
            self._handle_figure_pixels()
            return
        if u.path == "/api/figure-image":
            self._handle_figure_image()
            return
        if u.path == "/api/retag":
            self._handle_retag()
            return
        if u.path == "/api/build":
            self._handle_build()
            return
        if u.path != "/api/upload":
            self._json({"error": "not found"}, 404)
            return
        ctype = self.headers.get("Content-Type", "")
        if "multipart/form-data" not in ctype:
            self._json({"error": "expected multipart"}, 400)
            return
        m = re.search(r'boundary="?([^";]+)"?', ctype)
        if not m:
            self._json({"error": "no boundary"}, 400)
            return
        length = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(length) if length else b""
        form = parse_multipart(body, m.group(1).encode())
        if "pdf" not in form:
            self._json({"error": "no pdf field"}, 400)
            return
        filename, content = form["pdf"]
        UPLOADS.mkdir(parents=True, exist_ok=True)
        safe = Path(filename or "upload.pdf").name
        dest = UPLOADS / f"{uuid.uuid4().hex[:8]}-{safe}"
        dest.write_bytes(content)
        model = (form.get("model", ("", b""))[1].decode("utf-8", "replace")) or qprep.DEFAULT_MODEL
        try:
            concurrency = int((form.get("concurrency", ("", b"1"))[1].decode("utf-8", "replace")) or "1")
        except ValueError:
            concurrency = 1
        concurrency = max(1, min(16, concurrency))
        force = form.get("force", ("", b""))[1] == b"1"
        kind = (form.get("kind", ("", b""))[1].decode("utf-8", "replace")).strip()
        if kind not in ("exam", "answers"):
            kind = "exam"
        page_range = None
        try:
            first = int((form.get("from", ("", b""))[1]).decode() or 0)
            last = int((form.get("to", ("", b""))[1]).decode() or 0)
        except ValueError:
            first = last = 0
        if first > 0 or last > 0:
            page_range = (max(1, first or 1), last if last >= max(1, first) else 10 ** 9)
        try:
            expected_count = int((form.get("count", ("", b""))[1]).decode() or 0)
        except (ValueError, AttributeError):
            expected_count = 0
        expected_count = expected_count if expected_count > 0 else None
        job = uuid.uuid4().hex[:12]
        with LOCK:
            JOBS[job] = {"status": "running", "stage": "queued", "done": 0, "total": 0,
                         "message": "در صف…", "file": safe}
        threading.Thread(target=run_job,
                         args=(job, dest, model, force, concurrency, kind, page_range,
                               expected_count),
                         daemon=True).start()
        self._json({"job": job})

    def _handle_edit(self):
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length) if length else b""
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError):
            self._json({"error": "invalid json"}, 400)
            return
        slug = str(payload.get("slug", ""))
        try:
            page = int(payload.get("page"))
            number = int(payload.get("number"))
        except (TypeError, ValueError):
            self._json({"error": "page/number required"}, 400)
            return
        options = payload.get("options")
        if options is not None and not isinstance(options, list):
            self._json({"error": "options must be a list"}, 400)
            return
        correct = payload.get("correct")
        if correct in ("", None):
            correct = None
        else:
            try:
                correct = int(correct)
            except (TypeError, ValueError):
                self._json({"error": "correct must be 1..4"}, 400)
                return
        try:
            q = qprep.save_question_edit(
                STORE, slug, page, number,
                text=payload.get("text"),
                options=[str(o) for o in options] if options is not None else None,
                explanation=payload.get("explanation"),
                correct=correct,
                reset=bool(payload.get("reset")),
            )
        except qprep.QPrepError as e:
            self._json({"error": str(e)}, 404)
            return
        self._json({"ok": True, "question": q})

    def _handle_figure(self):
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length) if length else b""
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError):
            self._json({"error": "invalid json"}, 400)
            return
        slug = str(payload.get("slug", ""))
        try:
            page = int(payload.get("page"))
            number = int(payload.get("number"))
        except (TypeError, ValueError):
            self._json({"error": "page/number required"}, 400)
            return
        try:
            q = qprep.recrop_figure(STORE, slug, page, number, payload.get("bbox"))
        except qprep.QPrepError as e:
            self._json({"error": str(e)}, 400)
            return
        self._json({"ok": True, "question": q})

    def _handle_figure_pixels(self):
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length) if length else b""
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError):
            self._json({"error": "invalid json"}, 400)
            return
        slug = str(payload.get("slug", ""))
        try:
            page = int(payload.get("page"))
            number = int(payload.get("number"))
        except (TypeError, ValueError):
            self._json({"error": "page/number required"}, 400)
            return
        try:
            q = qprep.edit_figure_pixels(STORE, slug, page, number,
                                         ops=payload.get("ops") or [],
                                         reset_base=bool(payload.get("reset_base")))
        except qprep.QPrepError as e:
            self._json({"error": str(e)}, 400)
            return
        self._json({"ok": True, "question": q})

    def _handle_figure_image(self):
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length) if length else b""
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError):
            self._json({"error": "invalid json"}, 400)
            return
        slug = str(payload.get("slug", ""))
        try:
            page = int(payload.get("page"))
            number = int(payload.get("number"))
        except (TypeError, ValueError):
            self._json({"error": "page/number required"}, 400)
            return
        action = str(payload.get("action") or "replace")
        try:
            if action == "add":
                q = qprep.add_figure_image(STORE, slug, page, number,
                                           payload.get("image", ""))
            elif action == "delete":
                q = qprep.delete_figure_image(STORE, slug, page, number,
                                              str(payload.get("rel") or ""))
            else:
                q = qprep.replace_figure_image(STORE, slug, page, number,
                                               payload.get("image", ""),
                                               index=int(payload.get("index") or 0))
        except qprep.QPrepError as e:
            self._json({"error": str(e)}, 400)
            return
        self._json({"ok": True, "question": q})

    def _handle_delete(self):
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length) if length else b""
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError):
            self._json({"error": "invalid json"}, 400)
            return
        slug = str(payload.get("slug", ""))
        try:
            qprep.delete_exam(STORE, slug)
        except qprep.QPrepError as e:
            self._json({"error": str(e)}, 404)
            return
        self._json({"ok": True})

    def _handle_reprocess(self):
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length) if length else b""
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError):
            self._json({"error": "invalid json"}, 400)
            return
        slug = str(payload.get("slug", ""))
        try:
            pages = sorted({int(p) for p in (payload.get("pages") or [])})
        except (TypeError, ValueError):
            pages = []
        if not slug or not pages:
            self._json({"error": "slug و pages لازم است"}, 400)
            return
        job = uuid.uuid4().hex[:12]
        with LOCK:
            JOBS[job] = {"status": "running", "stage": "", "done": 0, "total": 0,
                         "message": "", "file": slug}

        def run():
            try:
                meta = qprep.reprocess_pages(STORE, slug, pages, progress=_progress(job))
                with LOCK:
                    JOBS[job].update(status="done", slug=slug, count=meta["count"],
                                     suspect=meta.get("suspect_count", 0))
            except Exception as e:  # noqa: BLE001
                with LOCK:
                    JOBS[job].update(status="error", error=str(e), trace=traceback.format_exc())

        threading.Thread(target=run, daemon=True).start()
        self._json({"job": job})

    def _handle_retag(self):
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length) if length else b""
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError):
            self._json({"error": "invalid json"}, 400)
            return
        slugs = payload.get("slugs") or []
        if not isinstance(slugs, list) or not slugs:
            self._json({"error": "slugs لازم است"}, 400)
            return
        tagged = {}
        try:
            for slug in slugs:
                meta = qprep.retag_exam(STORE, str(slug))
                tagged[str(slug)] = meta.get("tagged_count", 0)
        except qprep.QPrepError as e:
            self._json({"error": str(e)}, 404)
            return
        except Exception as e:  # noqa: BLE001
            self._json({"error": str(e)}, 500)
            return
        self._json({"ok": True, "tagged": tagged})

    def _handle_build(self):
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length) if length else b""
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError):
            self._json({"error": "invalid json"}, 400)
            return
        selections = payload.get("selections") or []
        if not selections:
            self._json({"error": "no selections"}, 400)
            return
        title = str(payload.get("title") or "آزمون")
        try:
            start = max(1, int(payload.get("start") or 1))
        except (TypeError, ValueError):
            start = 1
        try:
            variants_count = max(1, min(10, int(payload.get("variants") or 4)))
        except (TypeError, ValueError):
            variants_count = 4
        seed = payload.get("seed")
        if seed in (None, ""):
            seed = None
        else:
            try:
                seed = int(seed)
            except (TypeError, ValueError):
                seed = None
        shuffle_questions = bool(payload.get("shuffle_questions", True))
        shuffle_options = bool(payload.get("shuffle_options", True))
        review_ai = bool(payload.get("review_ai", False))
        review_autofix = bool(payload.get("review_autofix", True))
        review_model = str(payload.get("review_model") or "")
        overrides: dict[str, str | None] = {}
        for pair in payload.get("answer_map") or []:
            if not isinstance(pair, dict):
                continue
            qid = pair.get("q")
            aid = pair.get("a")
            if isinstance(qid, str) and qid:
                overrides[qid] = aid if isinstance(aid, str) and aid else None

        BUILD_DIR.mkdir(parents=True, exist_ok=True)
        token = uuid.uuid4().hex[:8]
        zip_path = BUILD_DIR / f"bundle-{token}.zip"
        try:
            import exam_builder
            try:
                result = exam_builder.build_bundle(
                    STORE, selections, zip_path,
                    title=title, start_number=start, count=variants_count,
                    seed=seed, shuffle_questions=shuffle_questions,
                    shuffle_options=shuffle_options, answer_overrides=overrides,
                )
            except exam_builder.NoQuestionError:
                name = f"exam-{token}.docx"
                exam_builder.build_docx(STORE, selections, BUILD_DIR / name,
                                        title=title, start_number=start)
                self._json({"ok": True, "url": f"build/{name}", "name": name,
                            "files": [name]})
                return
        except exam_builder.MatchError as e:
            self._json({"error": str(e), "issues": e.issues}, 409)
            return
        except Exception as e:  # noqa: BLE001
            self._json({"error": f"build failed: {e}"}, 500)
            return

        review = None
        review_error = None
        auto_fixed = False
        if review_ai:
            try:
                import exam_review
                model = review_model or exam_review.REVIEW_MODEL
                review = exam_review.review_bundle(result["zip"], model=model)
                if review_autofix and exam_review.needs_autofix(review):
                    try:
                        result = exam_builder.build_bundle(
                            STORE, selections, zip_path,
                            title=title, start_number=start, count=variants_count,
                            seed=seed, shuffle_questions=shuffle_questions,
                            shuffle_options=shuffle_options, answer_overrides=overrides,
                            style=exam_builder.COMPACT_STYLE,
                        )
                        auto_fixed = True
                    except Exception as e:  # noqa: BLE001
                        review_error = f"اصلاح خودکار ناموفق بود: {e}"
            except exam_review.ReviewError as e:
                review_error = str(e)
            except Exception as e:  # noqa: BLE001
                review_error = f"بازبینی ناموفق بود: {e}"

        name = result["zip"].name
        response = {"ok": True, "url": f"build/{name}", "name": name,
                    "files": result["files"], "seed": result["seed"]}
        if review is not None:
            response["review"] = review
        if review_error:
            response["review_error"] = review_error
        if auto_fixed:
            response["auto_fixed"] = True
        self._json(response)

    def _serve_file(self, path: Path):
        try:
            path = path.resolve()
            allowed = str(path).startswith(str(STORE.resolve())) or str(path).startswith(str(HERE.resolve()))
            if not allowed:
                self._json({"error": "forbidden"}, 403)
                return
            if not path.is_file():
                self._json({"error": "not found"}, 404)
                return
            ctype = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
            self._send(200, path.read_bytes(), ctype)
        except OSError:
            self._json({"error": "io"}, 500)


def main():
    import argparse
    ap = argparse.ArgumentParser(prog="qprep_ui")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8010)
    args = ap.parse_args()
    srv = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"[qprep_ui] http://{args.host}:{args.port}  (store: {STORE})")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
