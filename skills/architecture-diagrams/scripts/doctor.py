#!/usr/bin/env python3
"""Check that this machine can build and render diagrams, and say how to fix what is missing.

  python doctor.py            # everything, including a reachability check of the icon hosts
  python doctor.py --offline  # skip the network checks
  python doctor.py --json     # one JSON object instead of text

Exit code 1 when something required is missing (Python version, browser for PNG previews).
Optional items (PyYAML, draw.io Desktop, network) only warn.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import tempfile
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

# Hosts the scripts contact (see "Network access and local programs" in SKILL.md). HEAD requests only.
HOSTS = [
    ("raw.githubusercontent.com", "https://raw.githubusercontent.com/jgraph/drawio/dev/README.md",
     "draw.io and Microsoft Fabric icons can't be downloaded; already-cached icons still work"),
    ("cdn.jsdelivr.net", "https://cdn.jsdelivr.net/npm/simple-icons/package.json",
     "brand logos (simpleicons:) can't be downloaded; already-cached logos still work"),
    ("viewer.diagrams.net", "https://viewer.diagrams.net/js/viewer-static.min.js",
     "native AWS/Kubernetes icons can't be rendered to PNG unless draw.io Desktop is installed or the viewer is cached"),
]


def check(results: list, name: str, ok: bool, detail: str, fix: str = "", required: bool = False):
    results.append({"check": name, "status": "ok" if ok else ("fail" if required else "warn"), "detail": detail,
                    "fix": "" if ok else fix})


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--offline", action="store_true", help="skip the network reachability checks")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args()
    r: list[dict] = []

    v = sys.version_info
    check(r, "python", v >= (3, 10), f"Python {v.major}.{v.minor}.{v.micro}",
          "install Python 3.10 or newer", required=True)

    try:
        import yaml  # type: ignore  # noqa: F401
        check(r, "pyyaml", True, "PyYAML installed")
    except ImportError:
        check(r, "pyyaml", False, "PyYAML not installed", "pip install pyyaml, or write specs as .json")

    import render  # noqa: E402
    exists = lambda p: bool(p) and (Path(p).exists() or bool(shutil.which(p)))  # noqa: E731
    browser = render.find("CHROME_PATH", render.BROWSERS, render.BROWSER_NAMES)
    check(r, "browser", exists(browser),
          (browser if exists(browser) else f"{browser} (from CHROME_PATH) does not exist") if browser else "no Chrome, Edge or Chromium found",
          "install Chrome, Edge or Chromium, or set CHROME_PATH to its executable", required=True)
    drawio = render.find("DRAWIO_PATH", render.DRAWIO, render.DRAWIO_NAMES)
    check(r, "drawio-desktop", exists(drawio), drawio if exists(drawio) else "not installed (optional)",
          "optional: install draw.io Desktop to render AWS/Kubernetes icons offline, or set DRAWIO_PATH")
    cached = render.VIEWER_CACHE.exists()
    check(r, "viewer-cache", cached or exists(drawio),
          f"draw.io viewer cached at {render.VIEWER_CACHE}" if cached else "draw.io viewer not cached yet",
          "it is downloaded on the first .drawio render; nothing to do if the network check below passes")

    catalogs = sorted(p.name for p in (HERE.parent / "assets" / "catalogs").glob("*.json"))
    check(r, "catalogs", len(catalogs) >= 5, f"{len(catalogs)} icon catalogs: {', '.join(catalogs)}",
          "the skill folder is incomplete: reinstall it, or run icons.py build-catalogs", required=True)

    cache = Path.home() / ".cache" / "archdiagram"
    try:
        cache.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=cache):
            pass
        check(r, "cache", True, f"{cache} is writable")
    except OSError as exc:
        check(r, "cache", False, f"{cache} is not writable ({exc})", "make ~/.cache/archdiagram writable", required=True)

    if not a.offline:
        for host, url, impact in HOSTS:
            try:
                req = urllib.request.Request(url, method="HEAD", headers={"User-Agent": "archdiagram-skill"})
                with urllib.request.urlopen(req, timeout=10) as resp:
                    check(r, f"net:{host}", resp.status < 400, f"{host} reachable", impact)
            except urllib.error.HTTPError as exc:  # the host answered: it is reachable, it just dislikes HEAD
                check(r, f"net:{host}", True, f"{host} reachable (HTTP {exc.code})")
            except OSError as exc:
                check(r, f"net:{host}", False, f"{host} not reachable ({getattr(exc, 'reason', exc)})",
                      f"{impact}; check the connection or proxy (HTTPS_PROXY)")

    failed = any(x["status"] == "fail" for x in r)
    if a.json:
        print(json.dumps({"ok": not failed, "checks": r}, indent=2))
    else:
        for x in r:
            mark = {"ok": "OK  ", "warn": "WARN", "fail": "FAIL"}[x["status"]]
            print(f"{mark} {x['check']:<30} {x['detail']}")
            if x["fix"]:
                print(f"     {'':<30} -> {x['fix']}")
        print("\nReady to build and render." if not failed else "\nFix the FAIL lines above first.")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    os.environ.setdefault("PYTHONIOENCODING", "utf-8")
    main()
