#!/usr/bin/env python3
"""Build a portable Windows bundle of qprep on a Linux/macOS host.

Everything runs offline on the target Windows machine: an embeddable CPython,
pillow + pymupdf (Windows wheels, so poppler-utils is not needed), the qprep
sources with static KaTeX/OMML assets, and node.exe for the Word (OMML) export.

Output: dist/qprep-portable-win64.zip

Usage:
    python3 tools/build_windows_portable.py [--outdir dist]
"""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
import urllib.request
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent

PY_VER = "3.14.0"
NODE_VER = "22.21.1"
WHEEL_PKGS = ["pillow", "pymupdf", "python-docx", "msvc-runtime"]
WHEEL_INDEX = "https://pypi.tuna.tsinghua.edu.cn/simple"

PY_URLS = [
    f"https://www.python.org/ftp/python/{PY_VER}/python-{PY_VER}-embed-amd64.zip",
    f"https://mirrors.huaweicloud.com/python/{PY_VER}/python-{PY_VER}-embed-amd64.zip",
    f"https://registry.npmmirror.com/-/binary/python/{PY_VER}/python-{PY_VER}-embed-amd64.zip",
]
NODE_URLS = [
    f"https://nodejs.org/dist/v{NODE_VER}/win-x64/node.exe",
    f"https://mirrors.huaweicloud.com/nodejs/v{NODE_VER}/win-x64/node.exe",
]

SRC_FILES = ["qprep.py", "qprep_ui.py", "exam_builder.py", "exam_review.py", "README.md"]
SRC_DIRS = ["static", "tools"]

START_BAT = """\
@echo off
chcp 65001 >nul
title qprep server
cd /d "%~dp0"
set "PATH=%~dp0node;%PATH%"
set "PYTHONDONTWRITEBYTECODE=1"

echo ================================================
echo  qprep server - http://127.0.0.1:8010
echo  In panjere log-haye server ra neshan midahad.
echo  Baraye tavaf: Ctrl+C ya bastan-e in panjere.
echo ================================================
echo.

rem Baz kardan-e morurgar ba takhir, ta server forsat-e balaa amadan dashte bashad
start "" cmd /c "timeout /t 3 /nobreak >nul & start "" http://127.0.0.1:8010"

"python\\python.exe" "qprep_ui.py" --port 8010

echo.
echo ================================================
echo  Server kharej shod (exit code: %errorlevel%).
echo  Agar irad vojood darad, matn-e bala ra bebinid.
echo ================================================
pause
"""

STOP_BAT = """\
@echo off
taskkill /fi "WINDOWTITLE eq qprep server*" /f
"""

README_TXT = """\
qprep — نسخهٔ قابل حمل ویندوز (64 بیتی)
==========================================

اجرا:
  1) start.bat را دوبار کلیک کنید؛ مرورگر روی http://127.0.0.1:8010 باز می‌شود.
  2) سرور در پنجرهٔ کوچک‌شدهٔ «qprep server» اجرا می‌شود؛ بستن همان پنجره (یا
     اجرای stop.bat) سرور را خاموش می‌کند.

نیازمندی‌ها:
  * هیچ نصبی لازم نیست؛ پایتون، pillow، pymupdf (جایگزین poppler) و node
    برای خروجی Word همه داخل همین پوشه هستند.
  * فقط کلید مدل زبانی: فایل api.txt را کنار start.bat بگذارید
    (همان قالب avalai؛ اگر نبود، از C:\\Users\\<نام‌کاربری>\\api.txt هم خوانده
    می‌شود. یا متغیر محیطی OPENAI_API_KEY را ست کنید).

نکته‌ها:
  * خروجی آزمون‌ها و پاسخ‌نامه‌ها در پوشهٔ prep/ کنار همین فایل‌ها ذخیره می‌شود.
  * اگر پورت 8010 اشغال بود، در start.bat عدد پورت را عوض کنید.
  * منوی مدل‌ها از بلوک VLM_Models در api.txt خوانده می‌شود.
  * DLLهای زمان‌اجرا VC++ هم داخل باندل هستند؛ نیازی به نصب VC++ Redist نیست.
"""


def download(urls: list[str], dest: Path) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.is_file() and dest.stat().st_size > 1_000_000:
        return dest  # cached from a previous run
    last_err: Exception | None = None
    for url in urls:
        for attempt in range(2):
            try:
                print(f"  downloading {url}")
                req = urllib.request.Request(url, headers={"User-Agent": "qprep-build"})
                with urllib.request.urlopen(req, timeout=120) as r, dest.open("wb") as f:
                    shutil.copyfileobj(r, f)
                return dest
            except Exception as e:  # noqa: BLE001 - try next mirror/retry
                last_err = e
                if attempt == 0:
                    import time
                    time.sleep(2)
    raise RuntimeError(f"download failed: {urls[0]} ({last_err})")


def uv_cross_install(target: Path) -> None:
    """Install Windows wheels (pillow, pymupdf) with uv into ``target``."""
    uv = shutil.which("uv")
    if not uv:
        raise RuntimeError("uv is required on the build host (https://docs.astral.sh/uv/)")
    tmp = target.parent / f".{target.name}-empty-venv"
    subprocess.run([uv, "venv", "--clear", str(tmp)], check=True, capture_output=True)
    try:
        subprocess.run([
            uv, "pip", "install",
            "--python", str(tmp / "bin" / "python"),
            "--target", str(target),
            "--python-platform", "windows",
            "--python-version", ".".join(PY_VER.split(".")[:2]),
            "--index-url", WHEEL_INDEX,
            *WHEEL_PKGS,
        ], check=True)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def patch_pth(python_dir: Path) -> None:
    pth = next(python_dir.glob("python*._pth"))
    pth.write_text(
        f"{pth.stem}.zip\n.\n..\nLib/site-packages\nimport site\n",
        encoding="utf-8",
    )


def build(outdir: Path) -> Path:
    cache = outdir / "cache"
    bundle = outdir / "qprep-portable-win64"
    if bundle.exists():
        shutil.rmtree(bundle)
    bundle.mkdir(parents=True)

    print("[1/6] embeddable python")
    pyzip = download(PY_URLS, cache / f"python-{PY_VER}-embed-amd64.zip")
    with zipfile.ZipFile(pyzip) as z:
        z.extractall(bundle / "python")
    patch_pth(bundle / "python")

    print("[2/6] windows wheels (pillow, pymupdf, msvc-runtime)")
    site = bundle / "python" / "Lib" / "site-packages"
    uv_cross_install(site)
    # msvc-runtime ships the VC++ runtime DLLs (msvcp140.dll & co) that
    # pymupdf's _mupdf.pyd needs; the embeddable python only carries the
    # vcruntime ones. Copy them next to python.exe so a fresh Windows
    # machine works without installing the VC++ redist.
    for sub in (site, site / "Scripts"):
        for dll in sorted(sub.glob("*.dll")):
            shutil.copy2(dll, bundle / "python" / dll.name)

    print("[3/6] node.exe")
    download(NODE_URLS, bundle / "node" / "node.exe")

    print("[4/6] sources")
    for f in SRC_FILES:
        shutil.copy2(ROOT / f, bundle / f)
    for d in SRC_DIRS:
        shutil.copytree(ROOT / d, bundle / d, ignore=shutil.ignore_patterns("__pycache__"))

    print("[5/6] launchers")
    (bundle / "start.bat").write_text(START_BAT.replace("\n", "\r\n"), encoding="utf-8")
    (bundle / "stop.bat").write_text(STOP_BAT.replace("\n", "\r\n"), encoding="utf-8")
    (bundle / "README-portable.txt").write_text(README_TXT, encoding="utf-8")

    print("[6/6] zip")
    zpath = outdir / "qprep-portable-win64.zip"
    if zpath.exists():
        zpath.unlink()
    with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as z:
        for p in sorted(bundle.rglob("*")):
            if p.is_file():
                z.write(p, p.relative_to(bundle.parent))
    return zpath


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--outdir", type=Path, default=ROOT / "dist")
    args = ap.parse_args()
    args.outdir.mkdir(parents=True, exist_ok=True)
    zpath = build(args.outdir)
    mb = zpath.stat().st_size / 1e6
    print(f"\nready: {zpath}  ({mb:.0f} MB)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
