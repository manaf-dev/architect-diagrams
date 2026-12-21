#!/usr/bin/env python3
"""Render diagrams to PNG so you can *look* at them before delivering.

  python render.py file.svg out.png [--scale 2]
  python render.py file.drawio out.png [--engine auto|desktop|viewer] [--scale 2]

SVG -> PNG uses a headless Chromium browser (Edge or Chrome).
.drawio -> PNG uses draw.io's own renderer, so native stencils (AWS/GCP/Kubernetes) look exactly as in draw.io:
  desktop  draw.io Desktop CLI, fully offline (preferred when installed)
  viewer   draw.io's public viewer script (viewer.diagrams.net) inside a local HTML page in headless Chromium.
           The diagram XML stays in the local page; only the viewer script is downloaded (cached in
           ~/.cache/archdiagram and refreshed weekly). A blank render is retried up to three times.
Set CHROME_PATH / DRAWIO_PATH to override executable discovery.
"""
from __future__ import annotations

import argparse
import html
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
import zlib
from pathlib import Path

BROWSERS = [
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
    "/Applications/Chromium.app/Contents/MacOS/Chromium",
]
BROWSER_NAMES = ["google-chrome", "google-chrome-stable", "chromium", "chromium-browser", "microsoft-edge", "msedge", "chrome"]
DRAWIO = [
    r"C:\Program Files\draw.io\draw.io.exe",
    os.path.expandvars(r"%LOCALAPPDATA%\Programs\draw.io\draw.io.exe"),
    "/Applications/draw.io.app/Contents/MacOS/draw.io",
]
DRAWIO_NAMES = ["drawio", "draw.io"]
VIEWER_URL = "https://viewer.diagrams.net/js/viewer-static.min.js"
VIEWER_CACHE = Path.home() / ".cache" / "archdiagram" / "viewer-static.min.js"
VIEWER_MAX_AGE = 7 * 24 * 3600


def viewer_script() -> str:
    """URL for draw.io's viewer script: a local copy (downloaded once, refreshed weekly) so the headless
    browser does not race a slow download; the online script if no copy can be made."""
    try:
        fresh = VIEWER_CACHE.exists() and time.time() - VIEWER_CACHE.stat().st_mtime < VIEWER_MAX_AGE
        if not fresh:
            req = urllib.request.Request(VIEWER_URL, headers={"User-Agent": "archdiagram-skill"})
            with urllib.request.urlopen(req, timeout=120) as r:
                data = r.read(30_000_000)
            if b"mxGraph" not in data[:2_000_000] and b"mxgraph" not in data[:2_000_000]:
                raise ValueError("unexpected viewer download")
            VIEWER_CACHE.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=VIEWER_CACHE.parent, prefix=".viewer-", suffix=".tmp")  # unique per process
            try:
                with os.fdopen(fd, "wb") as f:
                    f.write(data)
                os.replace(tmp, VIEWER_CACHE)
            except BaseException:
                Path(tmp).unlink(missing_ok=True)
                raise
    except (OSError, ValueError):
        pass  # keep a stale copy if there is one
    return VIEWER_CACHE.resolve().as_uri() if VIEWER_CACHE.exists() else VIEWER_URL


def find(env: str, paths: list[str], names: list[str]) -> str | None:
    if os.environ.get(env):
        return os.environ[env]
    for p in paths:
        if Path(p).exists():
            return p
    for n in names:
        if shutil.which(n):
            return shutil.which(n)
    return None


def canvas_size(drawio_xml: str) -> tuple[int, int]:
    w = re.search(r'pageWidth="(\d+)"', drawio_xml)
    h = re.search(r'pageHeight="(\d+)"', drawio_xml)
    return (int(w.group(1)) if w else 1600, int(h.group(1)) if h else 900)


def screenshot(url: str, out: Path, w: int, h: int, scale: float, wait_ms: int = 0) -> None:
    browser = find("CHROME_PATH", BROWSERS, BROWSER_NAMES)
    if not browser:
        sys.exit("No Chromium-based browser found (Edge/Chrome/Chromium). Set CHROME_PATH.")
    with tempfile.TemporaryDirectory(prefix="archdiagram-") as profile:
        cmd = [browser, "--headless=new", "--disable-gpu", "--hide-scrollbars", "--no-first-run",
               f"--user-data-dir={profile}", f"--window-size={w},{h}", f"--force-device-scale-factor={scale}",
               f"--screenshot={out.resolve()}"]
        if wait_ms:
            cmd.append(f"--virtual-time-budget={wait_ms}")
        cmd.append(url)
        subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=180)
    if not out.exists():
        sys.exit("Screenshot failed (browser produced no file).")


def render_svg(src: Path, out: Path, scale: float) -> None:
    head = src.read_text(encoding="utf-8", errors="ignore")[:2000]
    w = re.search(r'<svg[^>]*\swidth="([\d.]+)', head)
    h = re.search(r'<svg[^>]*\sheight="([\d.]+)', head)
    screenshot(src.resolve().as_uri(), out, int(float(w.group(1))) if w else 1600, int(float(h.group(1))) if h else 900, scale)


def render_drawio(src: Path, out: Path, scale: float, engine: str) -> None:
    xml = src.read_text(encoding="utf-8")
    if engine in ("auto", "desktop"):
        exe = find("DRAWIO_PATH", DRAWIO, DRAWIO_NAMES)
        if exe:
            subprocess.run([exe, "--export", "--format", "png", "--scale", str(scale), "--border", "0",
                            "--output", str(out.resolve()), str(src.resolve())],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=180)
            if out.exists():
                print(f"rendered with draw.io Desktop -> {out}")
                return
        if engine == "desktop":
            sys.exit("draw.io Desktop not found (set DRAWIO_PATH) or export failed.")
    w, h = canvas_size(xml)
    bg = re.search(r'<mxGraphModel[^>]*\sbackground="(#[0-9A-Fa-f]{3,6})"', xml)
    bg = bg.group(1) if bg else "#fff"
    cfg = {"xml": xml, "toolbar": "", "nav": False, "resize": False, "lightbox": False, "border": 0, "zoom": 1}
    page = ('<!doctype html><html><head><meta charset="utf-8"><style>html,body{margin:0;padding:0;background:' + bg + '}'
            f'.mxgraph{{width:{w}px}}</style></head><body><div class="mxgraph" data-mxgraph="{html.escape(json.dumps(cfg), quote=True)}"></div>'
            f'<script src="{viewer_script()}"></script></body></html>')
    with tempfile.TemporaryDirectory(prefix="archdiagram-page-") as tmp:
        page_file = Path(tmp) / "view.html"
        page_file.write_text(page, encoding="utf-8")
        # The viewer draws the diagram ~24 px lower than its page origin; give it headroom so the
        # bottom row (legend, credits) is not cropped. The viewer script sometimes has not drawn yet
        # when the screenshot is taken, which gives a blank image: detect that and try again.
        for attempt in range(1, 4):
            if out.exists():
                out.unlink()
            screenshot(page_file.as_uri(), out, w, h + 48, scale, wait_ms=20000 * attempt)
            if not is_blank_png(out):
                break
        else:
            sys.exit("The draw.io viewer produced a blank image three times (no network to viewer.diagrams.net?). "
                     "Install draw.io Desktop or check the connection.")
    print(f"rendered with draw.io viewer -> {out}")


def is_blank_png(path: Path) -> bool:
    """True when a PNG is one flat colour. Filtered scanlines of a flat image hold only a handful of byte values."""
    data = path.read_bytes()
    pos, idat = 8, b""
    while pos < len(data):
        length = int.from_bytes(data[pos:pos + 4], "big")
        ctype = data[pos + 4:pos + 8]
        if ctype == b"IDAT":
            idat += data[pos + 8:pos + 8 + length]
        pos += 12 + length
    try:
        raw = zlib.decompress(idat)
    except zlib.error:
        return False
    return len(set(raw)) < 8


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("src")
    ap.add_argument("out")
    ap.add_argument("--scale", type=float, default=1.0)
    ap.add_argument("--engine", choices=["auto", "desktop", "viewer"], default="auto")
    a = ap.parse_args()
    src, out = Path(a.src), Path(a.out)
    if out.exists():
        out.unlink()
    if src.suffix.lower() == ".svg":
        render_svg(src, out, a.scale)
        print(f"rendered SVG -> {out}")
    elif src.suffix.lower() in (".drawio", ".xml"):
        render_drawio(src, out, a.scale, a.engine)
    else:
        sys.exit("source must be .svg or .drawio")


if __name__ == "__main__":
    main()
