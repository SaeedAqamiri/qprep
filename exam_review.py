"""exam_review - optional visual QA of generated exam DOCX files.

The review is opt-in from the UI. It renders the generated booklets to images
(via Microsoft Word on Windows, or LibreOffice when available), sends the
images to a vision model and returns a small Persian report. When the model
flags a serious layout problem, the caller can rebuild once with a more
conservative style profile.

Nothing here runs unless the user ticks "بازبینی با AI".
"""

from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import subprocess
import tempfile
from pathlib import Path

REVIEW_MODEL = os.environ.get("QPREP_REVIEW_MODEL", "deepseek-v4.1-flash")
MAX_PAGES_PER_DOC = int(os.environ.get("QPREP_REVIEW_PAGES", "4"))

PROMPT = """تو ویرایشگر بصری یک آزمون فارسی هستی. تصاویر، صفحه‌های یک فایل Word
آزمون/پاسخنامه هستند. آن‌ها را فقط از نظر ظاهر و چیدمان بررسی کن.

معیارها:
- راست‌به‌چپ بودن و تراز درست متن
- سرریز/بریدگی متن یا فرمول از حاشیه یا جدول
- فرمول‌ها شکسته یا به‌صورت خام (مثلاً $ یا backslash) نباشند
- جدول گزینه‌ها مرتب باشد و برچسب «۱)» از متن گزینه جدا نیفتاده باشد
- اندازه و جای شکل‌ها معقول باشد
- خوانایی فونت، اندازه و فاصلهٔ سطرها
- در پاسخ‌نامه ساختار «Nـ پاسخ: گزینۀ X» و توضیح تشریحی درست باشد

گروه‌بندی تصاویر:
{groups}

فقط و فقط JSON معتبر برگردان (بدون متن اضافه):
{{
  "ok": true,
  "summary": "خلاصهٔ کوتاه فارسی",
  "issues": [
    {{"page": 1, "severity": "high|medium|low", "issue": "توضیح مشکل", "fix": "پیشنهاد اصلاح"}}
  ]
}}
اگر مشکل جدی چیدمانی وجود دارد ok را false بگذار؛ برای ایرادهای جزئی ok را true نگه دار.
"""


class ReviewError(RuntimeError):
    pass


def _powershell() -> str | None:
    return shutil.which("powershell.exe") or shutil.which("powershell")


def _is_wsl() -> bool:
    try:
        return "microsoft" in Path("/proc/version").read_text(encoding="utf-8", errors="ignore").lower()
    except OSError:
        return False


def _win_path(path: Path) -> str:
    path = Path(path).resolve()
    if os.name == "nt":
        return str(path)
    wslpath = shutil.which("wslpath")
    if wslpath:
        try:
            out = subprocess.run([wslpath, "-w", str(path)],
                                 capture_output=True, text=True, timeout=10)
            if out.returncode == 0 and out.stdout.strip():
                return out.stdout.strip()
        except Exception:  # noqa: BLE001
            pass
    return str(path)


def _work_root() -> Path:
    """A directory both Windows and this process can read/write."""
    if os.name != "nt" and _is_wsl() and Path("/mnt/c/Users/Public").is_dir():
        return Path("/mnt/c/Users/Public")
    return Path(tempfile.gettempdir())


def _word_to_pdf(docx: Path) -> Path:
    ps = _powershell()
    if not ps:
        raise ReviewError("PowerShell/Word در دسترس نیست")
    pdf = docx.with_suffix(".pdf")
    script = f"""$ErrorActionPreference='Stop'
$word=$null
try {{
  $word=New-Object -ComObject Word.Application
  $word.Visible=$false
  $word.DisplayAlerts=0
  $word.AutomationSecurity=3
  $doc=$word.Documents.Open('{_win_path(docx)}',$false,$true)
  $doc.ExportAsFixedFormat('{_win_path(pdf)}',17)
  $doc.Close($false)
}} finally {{
  if ($word) {{ $word.Quit() }}
}}
"""
    try:
        proc = subprocess.run(
            [ps, "-NoProfile", "-NonInteractive", "-Command", script],
            capture_output=True, text=True, timeout=180)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise ReviewError(f"تبدیل Word به PDF ناموفق بود: {e}") from e
    if proc.returncode != 0 or not pdf.is_file():
        msg = (proc.stderr or proc.stdout or "").strip()[:300]
        raise ReviewError(f"تبدیل Word به PDF ناموفق بود (Microsoft Word نصب است؟) {msg}")
    return pdf


def _soffice_to_pdf(docx: Path) -> Path:
    exe = shutil.which("soffice") or shutil.which("libreoffice")
    if not exe:
        raise ReviewError("نه Microsoft Word و نه LibreOffice در دسترس نیست")
    try:
        subprocess.run([exe, "--headless", "--convert-to", "pdf",
                        "--outdir", str(docx.parent), str(docx)],
                       capture_output=True, text=True, timeout=180, check=True)
    except (OSError, subprocess.SubprocessError) as e:
        raise ReviewError(f"تبدیل LibraOffice به PDF ناموفق بود: {e}") from e
    pdf = docx.with_suffix(".pdf")
    if not pdf.is_file():
        raise ReviewError("PDF تولید نشد")
    return pdf


def _pdf_pages(pdf: Path, outdir: Path, max_pages: int) -> list[Path]:
    try:
        import pymupdf
    except ImportError as e:  # pragma: no cover
        raise ReviewError(f"PyMuPDF در دسترس نیست: {e}") from e
    doc = pymupdf.open(str(pdf))
    images: list[Path] = []
    try:
        for i, page in enumerate(doc):
            if i >= max_pages:
                break
            pix = page.get_pixmap(dpi=110)
            out = outdir / f"page-{i + 1}.png"
            pix.save(str(out))
            images.append(out)
    finally:
        doc.close()
    return images


def render_docx_pages(docx: Path, outdir: Path, max_pages: int = MAX_PAGES_PER_DOC) -> list[Path]:
    outdir.mkdir(parents=True, exist_ok=True)
    try:
        pdf = _word_to_pdf(docx)
    except ReviewError:
        pdf = _soffice_to_pdf(docx)
    return _pdf_pages(pdf, outdir, max_pages)


def _extract_json(text: str) -> dict:
    text = (text or "").strip()
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.S).strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        m = re.search(r"\{.*\}", text, re.S)
        if m:
            try:
                return json.loads(m.group(0))
            except json.JSONDecodeError:
                pass
    raise ReviewError("پاسخ مدل JSON معتبر نبود")


def review_bundle(zip_path: Path, model: str = REVIEW_MODEL,
                  max_pages: int = MAX_PAGES_PER_DOC) -> dict:
    """Extract exam/answer booklets from ``zip_path``, render and review them."""
    import zipfile

    token = secrets.token_hex(4)
    work = _work_root() / f"qprep-review-{token}"
    work.mkdir(parents=True, exist_ok=True)
    try:
        wanted = ("exam-v1.docx", "answers-v1.docx")
        with zipfile.ZipFile(zip_path) as zf:
            names = set(zf.namelist())
            docs: list[tuple[str, Path]] = []
            for name in wanted:
                if name in names:
                    target = work / name
                    target.write_bytes(zf.read(name))
                    docs.append((name, target))
            if not docs:
                raise ReviewError("فایلی برای بازبینی پیدا نشد")

        groups: list[str] = []
        all_images: list[Path] = []
        cursor = 1
        for name, docx in docs:
            label = "پاسخ‌نامه" if name.startswith("answers") else "دفترچهٔ سوال"
            images = render_docx_pages(docx, work / f"img-{name}", max_pages)
            if not images:
                continue
            end = cursor + len(images) - 1
            groups.append(f"- تصاویر {cursor} تا {end}: {label} ({name})")
            all_images.extend(images)
            cursor = end + 1
        if not all_images:
            raise ReviewError("تصویری برای بازبینی تولید نشد")

        import qprep
        reply = qprep.vlm_json_images(all_images, PROMPT.format(groups="\n".join(groups)),
                                      model, timeout=240)
        report = _extract_json(reply)
        report.setdefault("ok", True)
        report.setdefault("summary", "")
        report.setdefault("issues", [])
        report["model"] = model
        report["pages_reviewed"] = len(all_images)
        return report
    finally:
        shutil.rmtree(work, ignore_errors=True)


def needs_autofix(report: dict) -> bool:
    """True when the report flags a serious layout problem worth a safe rebuild."""
    if not isinstance(report, dict):
        return False
    issues = report.get("issues") or []
    if any(str(i.get("severity", "")).lower() == "high" for i in issues if isinstance(i, dict)):
        return True
    return report.get("ok") is False
