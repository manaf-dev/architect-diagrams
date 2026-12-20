#!/usr/bin/env python3
"""Build an iconified diagram (.drawio + .svg) from a JSON/YAML spec, and lint its layout.

  python archdiagram.py spec.yaml --out-dir docs/architecture [--name my-arch] [--strict] [--json]

Outputs <name>.drawio (editable in draw.io, icons embedded) and <name>.svg (standalone vector image for
READMEs). Native draw.io stencils (stencil:aws4/...) render as labelled placeholders in the SVG; use
render.py on the .drawio to get the real look as PNG. See references/spec-format.md for the spec.

Diagram kinds share one spec format: architecture (icons, groups, zones, boxes), flowcharts (terminal,
decision, lane), entity-relationship diagrams (entity + cardinality edges) and sequence diagrams
(lifeline + messages).

--strict  exit 1 when lint finds problems, and leave existing output files untouched in that case.
--json    print one JSON object (outputs, findings with rule codes and suggested fixes) instead of text.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tempfile
from html import escape as hesc
from pathlib import Path
from xml.sax.saxutils import quoteattr

sys.path.insert(0, str(Path(__file__).resolve().parent))
import icons as iconlib  # noqa: E402

THEMES = {
    "light": {
        "font": "Segoe UI, Inter, Helvetica, Arial, sans-serif",
        "text": "#1E293B", "muted": "#64748B", "border": "#CBD5E1", "background": "#FFFFFF",
        "group": "#2563EB", "groupFill": "#F5F9FF",
        "boxFill": "#FFFFFF", "boxStroke": "#475569", "zoneHeader": "#EEF2F7", "zoneFill": "#FFFFFF",
        "panel": "#FFFFFF", "laneHeader": "#EEF2F7", "laneFill": "#FBFCFE",
        "placeholderFill": "#F1F5F9", "placeholderStroke": "#94A3B8",
        "key": "#B45309", "foreignKey": "#2563EB",
    },
    "dark": {
        "font": "Segoe UI, Inter, Helvetica, Arial, sans-serif",
        "text": "#E2E8F0", "muted": "#94A3B8", "border": "#334155", "background": "#0F172A",
        "group": "#60A5FA", "groupFill": "#13203A",
        "boxFill": "#1E293B", "boxStroke": "#64748B", "zoneHeader": "#1E293B", "zoneFill": "#111C30",
        "panel": "#111C30", "laneHeader": "#1E293B", "laneFill": "#111A2E",
        "placeholderFill": "#1E293B", "placeholderStroke": "#64748B",
        "key": "#FBBF24", "foreignKey": "#60A5FA",
    },
}
# head: arrowhead at the target - block (filled), open (UML open arrow) or None (plain line)
EDGE_KINDS = {
    "data":      {"color": "#1E293B", "dash": None,  "width": 2,   "both": False, "head": "block", "legend": "Data flow"},
    "control":   {"color": "#2563EB", "dash": "8 4", "width": 2,   "both": False, "head": "block", "legend": "Orchestration / control"},
    "alert":     {"color": "#DC2626", "dash": "8 4", "width": 2,   "both": False, "head": "block", "legend": "Alert / failure path"},
    "sync":      {"color": "#475569", "dash": None,  "width": 2,   "both": True,  "head": "block", "legend": "Two-way sync"},
    "deploy":    {"color": "#475569", "dash": "8 4", "width": 1.5, "both": False, "head": "block", "legend": "Deployment (CI/CD)"},
    "telemetry": {"color": "#0891B2", "dash": "6 3", "width": 1.5, "both": False, "head": "block", "legend": "Telemetry / logs"},
    "async":     {"color": "#7C3AED", "dash": "4 3", "width": 2,   "both": False, "head": "block", "legend": "Async / event"},
    "optional":  {"color": "#94A3B8", "dash": "2 3", "width": 1.5, "both": False, "head": "block", "legend": "Optional / weak"},
    "return":    {"color": "#64748B", "dash": "6 4", "width": 1.5, "both": False, "head": "open",  "legend": "Return / response"},
    "relation":  {"color": "#475569", "dash": None,  "width": 1.5, "both": False, "head": None,    "legend": "Relationship"},
}
DARK_EDGE_COLORS = {"data": "#E2E8F0", "control": "#60A5FA", "alert": "#F87171", "sync": "#94A3B8", "deploy": "#94A3B8",
                    "telemetry": "#22D3EE", "async": "#A78BFA", "optional": "#64748B", "return": "#94A3B8", "relation": "#94A3B8"}
NO_LEGEND_BY_DEFAULT = {"relation"}       # ER lines explain themselves through their cardinality marks
CARDINALITIES = {"one": "ERmandOne", "zero-or-one": "ERzeroToOne", "many": "ERmany",
                 "one-or-many": "ERoneToMany", "zero-or-many": "ERzeroToMany"}
SKETCH = "sketch=1;curveFitting=1;jiggle=2;"
GRID = 8
MIN_LAST_SEGMENT = 30
ENTITY_HEADER, ENTITY_ROW = 32, 22
LIFELINE_HEADER = 40
ELEMENT_TYPES = ("group", "zone", "icon", "box", "text", "terminal", "decision", "lane", "entity", "lifeline")
SAFE_LINK_SCHEMES = ("http", "https", "mailto")


# --------------------------------------------------------------------------- validation
# Spec values end up inside XML/SVG attributes and draw.io style strings, so anything that is not plain text
# (rendered escaped) is checked against a strict shape here; a spec cannot inject markup or style keys.

COLOUR_RE = re.compile(r"^(#[0-9A-Fa-f]{3,8}|none|[A-Za-z]{3,30})$")
FONT_RE = re.compile(r"^[A-Za-z0-9 ,._-]+$")
DASH_RE = re.compile(r"^\d+(\.\d+)?( \d+(\.\d+)?)*$")
NAME_RE = re.compile(r"^[A-Za-z0-9_-]+$")
CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def check_colour(v, where: str) -> str:
    if not isinstance(v, str) or not COLOUR_RE.match(v):
        raise ValueError(f"{where}: {v!r} is not a colour (use #RRGGBB, #RGB, a colour name or none)")
    return v


def check_number(v, where: str):
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        raise ValueError(f"{where}: {v!r} must be a number")
    return v


def check_point(v, where: str):
    if not (isinstance(v, (list, tuple)) and len(v) == 2):
        raise ValueError(f"{where}: {v!r} must be [x, y]")
    for c in v:
        check_number(c, where)
    return v


def clean_text(v) -> str:
    """Plain text for labels and tooltips: drop control characters, which XML 1.0 does not allow."""
    return CONTROL_RE.sub("", str(v))


# --------------------------------------------------------------------------- text helpers

def lines_of(label, kind: str, theme: dict) -> list[dict]:
    """Normalise a label (str | list[str|dict]) into styled lines. First line is the name, the rest are details."""
    if label is None:
        return []
    raw = label.split("\n") if isinstance(label, str) else list(label)
    first = {"group": (15, 700), "box": (12, 700), "icon": (11, 600), "text": (12, 400)}.get(kind, (12, 700))
    out = []
    for i, ln in enumerate(raw):
        base = {"text": "", "size": first[0] if i == 0 else 10, "weight": first[1] if i == 0 else 400,
                "color": theme["text"] if i == 0 else theme["muted"], "mono": False}
        if kind == "text":
            base.update(size=first[0], weight=first[1], color=theme["text"])
        if isinstance(ln, dict):
            ln = dict(ln)
            if "color" in ln:
                check_colour(ln["color"], f"label line {ln.get('text', '')!r}")
            for k in ("size", "weight"):
                if k in ln:
                    check_number(ln[k], f"label line {ln.get('text', '')!r} {k}")
            ln["text"] = clean_text(ln.get("text", ""))
        else:
            ln = {"text": clean_text(ln)}
        base.update(ln)
        out.append(base)
    return out


def text_width(ln: dict) -> float:
    k = 0.55 if ln.get("mono") else 0.54 if ln["weight"] >= 600 else 0.52  # average glyph width / font size (Consolas = 0.55em)
    return len(ln["text"]) * ln["size"] * k


def block_size(lines: list[dict], gap: float = 3) -> tuple[float, float]:
    if not lines:
        return 0, 0
    return max(text_width(l) for l in lines), sum(l["size"] + gap for l in lines) - gap


def html_label(lines: list[dict]) -> str:
    parts = []
    for ln in lines:
        css = f"font-size:{ln['size']}px;color:{ln['color']};"
        if ln["weight"] >= 600:
            css += "font-weight:bold;"
        if ln.get("mono"):
            css += "font-family:Consolas,Menlo,monospace;"
        parts.append(f'<span style="{css}">{hesc(ln["text"])}</span>')
    return "<br>".join(parts)


def snap(v: float) -> float:
    return round(v / GRID) * GRID


def luminance(colour: str) -> float | None:
    """WCAG relative luminance of #RGB / #RRGGBB, or None for anything else (named colours, none)."""
    c = str(colour).strip().lstrip("#")
    if len(c) == 3:
        c = "".join(ch * 2 for ch in c)
    if not re.fullmatch(r"[0-9A-Fa-f]{6}", c):
        return None
    ch = [int(c[i:i + 2], 16) / 255 for i in (0, 2, 4)]
    ch = [v / 12.92 if v <= 0.03928 else ((v + 0.055) / 1.055) ** 2.4 for v in ch]
    return 0.2126 * ch[0] + 0.7152 * ch[1] + 0.0722 * ch[2]


def contrast(a: str, b: str) -> float | None:
    la, lb = luminance(a), luminance(b)
    if la is None or lb is None:
        return None
    hi, lo = max(la, lb), min(la, lb)
    return (hi + 0.05) / (lo + 0.05)


def brand_colour(ref: str) -> str | None:
    """Fill colour of a simpleicons: logo (its brand colour, or the #RRGGBB override in the ref)."""
    if not ref.startswith("simpleicons:"):
        return None
    slug, _, colour = ref[len("simpleicons:"):].partition("#")
    if colour:
        return "#" + colour
    entry = next((e for e in iconlib.load_catalog("simpleicons")["icons"] if e["slug"] == slug), None)
    return "#" + entry["hex"] if entry else None


def safe_link(link: str, where: str) -> str:
    # Normalise the way browsers do before they read a scheme (they drop tab/newline anywhere and strip
    # leading/trailing spaces and control characters), then check what is left.
    s = re.sub(r"[\t\n\r]", "", link).strip("".join(chr(c) for c in range(0x21)))
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in s):
        raise ValueError(f"{where}: link contains control characters")
    m = re.match(r"^([A-Za-z][A-Za-z0-9+.-]*):", s)
    if m and m.group(1).lower() not in SAFE_LINK_SCHEMES:
        raise ValueError(f"{where}: link scheme {m.group(1)!r} is not allowed (use http, https, mailto or a relative path)")
    if not s:
        raise ValueError(f"{where}: empty link")
    return s


def parse_column(col, where: str) -> dict:
    """'customer_id uuid FK' or {name, type, key} -> {name, type, keys}."""
    if isinstance(col, str):
        parts = col.split()
        if not parts:
            raise ValueError(f"{where}: empty column")
        keys = [k for part in parts[2:] for k in part.upper().split(",") if k]
        if any(not NAME_RE.match(k) for k in keys):
            raise ValueError(f"{where}: column keys are words such as PK, FK, UK")
        return {"name": clean_text(parts[0]), "type": clean_text(parts[1]) if len(parts) > 1 else "", "keys": keys}
    if "name" not in col:
        raise ValueError(f"{where}: column needs a name")
    key = col.get("key", "")
    keys = [str(k).upper() for k in (key if isinstance(key, list) else str(key).split(",")) if k]
    if any(not NAME_RE.match(k) for k in keys):
        raise ValueError(f"{where}: column keys are words such as PK, FK, UK")
    return {"name": clean_text(col["name"]), "type": clean_text(col.get("type", "")), "keys": keys}


# --------------------------------------------------------------------------- model

class Diagram:
    def __init__(self, spec: dict, base_dir: Path):
        if not isinstance(spec, dict):
            raise ValueError("the spec must be a mapping with elements/edges")
        self.spec = spec
        raw = spec.get("theme", {})
        raw = {"base": raw} if isinstance(raw, str) else dict(raw)
        base = raw.pop("base", "light")
        if base not in THEMES:
            raise ValueError(f"unknown theme {base!r} ({', '.join(THEMES)})")
        self.dark = base == "dark"
        for k, v in raw.items():
            if k == "font":
                if not isinstance(v, str) or not FONT_RE.match(v):
                    raise ValueError(f"theme.font: {v!r} must be a plain font list such as 'Inter, Arial, sans-serif'")
            else:
                check_colour(v, f"theme.{k}")
        self.theme = {**THEMES[base], **raw}
        self.sketch = bool(spec.get("sketch", False))
        kinds = {k: dict(v, color=DARK_EDGE_COLORS.get(k, v["color"])) if self.dark else dict(v) for k, v in EDGE_KINDS.items()}
        self.kinds = {k: {**v, **spec.get("edgeKinds", {}).get(k, {})} for k, v in kinds.items()}
        for k, v in spec.get("edgeKinds", {}).items():
            self.kinds.setdefault(k, {**kinds["data"], **v})
        for k, v in self.kinds.items():
            where = f"edgeKinds.{k}"
            if not NAME_RE.match(str(k)):
                raise ValueError(f"{where}: kind names use letters, digits, - and _ only")
            check_colour(v["color"], where + ".color")
            check_number(v["width"], where + ".width")
            if v.get("dash") is not None and not DASH_RE.match(str(v["dash"])):
                raise ValueError(f"{where}.dash: {v['dash']!r} must be numbers separated by spaces, e.g. '6 3'")
            if v.get("head", "block") not in ("block", "open", None):
                raise ValueError(f"{where}.head must be block, open or null")
            v["legend"] = clean_text(v.get("legend", k))
        canvas = spec.get("canvas", {})
        self.W, self.H = canvas.get("width", 1600), canvas.get("height", 900)
        check_number(self.W, "canvas.width")
        check_number(self.H, "canvas.height")
        for k in ("messageGap", "messagesStart"):
            if k in spec:
                check_number(spec[k], k)
        self.aliases = spec.get("iconLibraries", {})
        self.base_dir = base_dir
        self.els: dict[str, dict] = {}
        self.order: list[dict] = []
        self.edges: list[dict] = []
        self._build()

    # ---- icons
    def icon(self, ref: str):
        if ref.startswith("svg:") and not ref[4:].startswith(("http://", "https://")):
            p = Path(ref[4:])
            ref = "svg:" + str(p if p.is_absolute() else (self.base_dir / p))
        return iconlib.resolve(ref, self.aliases)

    def _animated(self, e: dict, kind: str) -> bool:
        if "animate" in e:
            return bool(e["animate"])
        a = self.spec.get("animate", False)
        if isinstance(a, list):
            return kind in a
        return bool(a) and kind != "relation"

    # ---- elements
    def _build(self):
        t = self.theme
        if self.spec.get("title"):
            self._add({"id": "_title", "type": "text", "x": 40, "y": 20, "w": self.W - 80, "h": 30,
                       "label": [{"text": self.spec["title"], "size": 22, "weight": 700}]})
        if self.spec.get("subtitle"):
            self._add({"id": "_subtitle", "type": "text", "x": 40, "y": 54, "w": self.W - 80, "h": 22,
                       "label": [{"text": self.spec["subtitle"], "size": 13, "weight": 400, "color": t["muted"]}]})
        for e in self.spec.get("elements", []):
            self._add(dict(e))
        for e in self.spec.get("edges", []):
            self._edge(dict(e))
        self._messages(self.spec.get("messages", []))
        lg = self.spec.get("legend", {})
        if isinstance(lg, dict):
            for k in ("x", "y"):
                if k in lg:
                    check_number(lg[k], f"legend.{k}")
            lg = dict(lg, labels={k: clean_text(v) for k, v in lg.get("labels", {}).items()})
        order = lg.get("order") if isinstance(lg, dict) else None
        kinds_used = [k for k in self.kinds if any(e["kind"] == k for e in self.edges)
                      and (k not in NO_LEGEND_BY_DEFAULT or (order and k in order))]
        if lg is not False and kinds_used:
            labels = {**{k: self.kinds[k]["legend"] for k in kinds_used}, **lg.get("labels", {})}
            items = [k for k in (order or kinds_used) if k in kinds_used]
            width = max(220, 80 + max(len(labels[k]) for k in items) * 6.4)
            self._add({"id": "_legend", "type": "legend", "x": lg.get("x", 40), "y": lg.get("y", self.H - 40 - (34 + 18 * len(items))),
                       "w": width, "h": 34 + 18 * len(items), "items": [(k, labels[k]) for k in items]})
        if self.spec.get("credits"):
            self._add({"id": "_credits", "type": "text", "x": self.W - 840, "y": self.H - 30, "w": 800, "h": 18, "align": "right",
                       "label": [{"text": self.spec["credits"], "size": 10, "weight": 400, "color": t["muted"]}]})

    def _add(self, e: dict):
        t = self.theme
        if "id" not in e:
            raise ValueError(f"element without an id: {e}")
        kind = e.get("type", "box")
        if e["id"] in self.els:
            raise ValueError(f"duplicate element id {e['id']!r}")
        if kind not in ELEMENT_TYPES and kind != "legend":
            raise ValueError(f"element {e['id']!r}: unknown type {kind!r} ({', '.join(ELEMENT_TYPES)})")
        e["type"] = kind
        e["id"] = str(e["id"])
        where = f"element {e['id']!r}"
        for k in ("x", "y", "w", "h", "cx", "cy", "size", "radius", "headerHeight", "headerSize", "iconSize"):
            if k in e:
                check_number(e[k], f"{where} {k}")
        for k in ("color", "fill", "headerFill"):
            if k in e:
                check_colour(e[k], f"{where} {k}")
        if e.get("align", "center") not in ("left", "center", "right"):
            raise ValueError(f"{where}: align must be left, center or right")
        if e.get("labelPos", "below") not in ("below", "above", "left", "right"):
            raise ValueError(f"{where}: labelPos must be below, above, left or right")
        if "tooltip" in e:
            e["tooltip"] = clean_text(e["tooltip"])
        if e.get("link"):
            e["link"] = safe_link(str(e["link"]), f"element {e['id']!r}")
        if kind == "icon":
            ic = self.icon(e["icon"])
            h = e.get("size", 48)
            w = round(h * ic.aspect)
            if "cx" in e:
                e["x"], e["y"] = e["cx"] - w / 2, e["cy"] - h / 2
            e.update(w=w, h=h, _icon=ic, _lines=lines_of(e.get("label"), "icon", t))
            e.setdefault("labelPos", "below")
        elif kind in ("group", "lane"):
            e["_lines"] = lines_of(e.get("label"), "group", t)
            e["_icon"] = self.icon(e["icon"]) if e.get("icon") else None
            if kind == "group":
                e.setdefault("color", t["group"])
                e.setdefault("fill", t["groupFill"])
            else:
                e.setdefault("color", t["border"])
                e.setdefault("fill", t["laneFill"])
                e.setdefault("headerFill", t["laneHeader"])
                e.setdefault("headerSize", 40)
                e.setdefault("orientation", "horizontal")
                if e["orientation"] not in ("horizontal", "vertical"):
                    raise ValueError(f"lane {e['id']!r}: orientation must be horizontal or vertical")
        elif kind == "zone":
            e.setdefault("headerHeight", 48)
            e["_lines"] = lines_of([{"text": e.get("title", ""), "size": 14, "weight": 700, "color": e.get("color", t["text"])}]
                                   + ([{"text": e["subtitle"], "size": 11, "weight": 400, "color": t["muted"]}] if e.get("subtitle") else []), "box", t)
        elif kind in ("box", "text", "terminal", "decision"):
            e["_lines"] = lines_of(e.get("label"), "text" if kind == "text" else "box", t)
            if e.get("icon"):
                e["_icon"] = self.icon(e["icon"])
            if kind == "terminal" and "h" in e:
                e["radius"] = e["h"] / 2
        elif kind == "entity":
            e["_lines"] = lines_of(e.get("label", e["id"]), "box", t)
            e["_cols"] = [parse_column(c, f"entity {e['id']!r}") for c in e.get("columns", [])]
            need = ENTITY_HEADER + ENTITY_ROW * len(e["_cols"]) + 6
            e["h"] = max(e.get("h", 0), need)
        elif kind == "lifeline":
            e["_lines"] = lines_of(e.get("label", e["id"]), "box", t)
            e["_icon"] = self.icon(e["icon"]) if e.get("icon") else None
            e.setdefault("headerHeight", LIFELINE_HEADER)
        for k in ("x", "y", "w", "h"):
            if k not in e:
                raise ValueError(f"element {e['id']!r} needs {k} (icons accept cx/cy + size)")
        self.els[e["id"]] = e
        self.order.append(e)

    # ---- edges
    def _el(self, eid: str, where: str) -> dict:
        if eid not in self.els:
            raise ValueError(f"{where}: unknown element {eid!r}")
        return self.els[eid]

    def anchor(self, el: dict, side: str, slot: float, row: str | None = None):
        x, y, w, h = el["x"], el["y"], el["w"], el["h"]
        if row is not None and side in ("left", "right"):
            names = [c["name"] for c in el.get("_cols", [])]
            if row not in names:
                raise ValueError(f"entity {el['id']!r} has no column {row!r}")
            ry = y + ENTITY_HEADER + ENTITY_ROW * names.index(row) + ENTITY_ROW / 2
            return (x if side == "left" else x + w, ry)
        return {"left": (x, y + h * slot), "right": (x + w, y + h * slot),
                "top": (x + w * slot, y), "bottom": (x + w * slot, y + h)}[side]

    def _auto_sides(self, a: dict, b: dict):
        ax, ay = a["x"] + a["w"] / 2, a["y"] + a["h"] / 2
        bx, by = b["x"] + b["w"] / 2, b["y"] + b["h"] / 2
        if abs(bx - ax) >= abs(by - ay):
            return ("right", "left") if bx > ax else ("left", "right")
        return ("bottom", "top") if by > ay else ("top", "bottom")

    def _label_for(self, e: dict, kind: str) -> list[dict]:
        lines = lines_of(e.get("label"), "text", self.theme)
        style = self.kinds[kind]
        for ln in lines:
            ln.update(size=ln.get("size", 10) if isinstance(e.get("label"), list) and isinstance(e["label"][0], dict) else 10)
            if ln["color"] == self.theme["text"]:
                ln["color"] = style["color"] if kind != "data" else self.theme["text"]
        return lines

    def _edge(self, e: dict):
        where = f"edge {e.get('from')}->{e.get('to')}"
        a, b = self._el(e.get("from", ""), where), self._el(e.get("to", ""), where)
        for k in ("fromSide", "toSide"):
            if k in e and e[k] not in ("left", "right", "top", "bottom"):
                raise ValueError(f"{where}: {k} must be left, right, top or bottom")
        for k in ("fromSlot", "toSlot"):
            if k in e:
                check_number(e[k], f"{where} {k}")
        if "labelAt" in e:
            check_point(e["labelAt"], f"{where} labelAt")
        for v in e.get("via", []) or []:
            check_point(v, f"{where} via")
        fs, ts = self._auto_sides(a, b)
        if e.get("fromRow") is not None or e.get("toRow") is not None:   # ER: rows attach on the left/right faces
            fs, ts = ("right", "left") if b["x"] + b["w"] / 2 >= a["x"] + a["w"] / 2 else ("left", "right")
        fs, ts = e.get("fromSide", fs), e.get("toSide", ts)
        p0 = self.anchor(a, fs, e.get("fromSlot", 0.5), e.get("fromRow"))
        p1 = self.anchor(b, ts, e.get("toSlot", 0.5), e.get("toRow"))
        horiz = lambda s: s in ("left", "right")  # noqa: E731
        # near-aligned endpoints (< 2px apart) are meant to be straight: snap the source onto the target's line
        if not e.get("via"):
            if horiz(fs) and horiz(ts) and abs(p0[1] - p1[1]) < 2:
                p0 = (p0[0], p1[1])
            if not horiz(fs) and not horiz(ts) and abs(p0[0] - p1[0]) < 2:
                p0 = (p1[0], p0[1])
        pts = [p0]
        if e.get("via"):
            prev_h = horiz(fs)
            for v in [tuple(v) for v in e["via"]] + [p1]:
                last = pts[-1]
                if last[0] != v[0] and last[1] != v[1]:
                    pts.append((v[0], last[1]) if prev_h else (last[0], v[1]))
                    prev_h = not prev_h
                else:
                    prev_h = last[1] == v[1]
                pts.append(v)
        elif horiz(fs) and horiz(ts):
            if fs == ts:
                x = (max(p0[0], p1[0]) + 32) if fs == "right" else (min(p0[0], p1[0]) - 32)
                pts += [(x, p0[1]), (x, p1[1]), p1]
            elif p0[1] == p1[1]:
                pts.append(p1)
            else:
                mx = snap((p0[0] + p1[0]) / 2)
                pts += [(mx, p0[1]), (mx, p1[1]), p1]
        elif not horiz(fs) and not horiz(ts):
            if fs == ts:
                y = (max(p0[1], p1[1]) + 32) if fs == "bottom" else (min(p0[1], p1[1]) - 32)
                pts += [(p0[0], y), (p1[0], y), p1]
            elif p0[0] == p1[0]:
                pts.append(p1)
            else:
                my = snap((p0[1] + p1[1]) / 2)
                pts += [(p0[0], my), (p1[0], my), p1]
        elif horiz(fs):
            pts += [(p1[0], p0[1]), p1] if p1[0] != p0[0] and p1[1] != p0[1] else [p1]
        else:
            pts += [(p0[0], p1[1]), p1] if p1[0] != p0[0] and p1[1] != p0[1] else [p1]
        dedup = [pts[0]]
        for p in pts[1:]:
            if p != dedup[-1]:
                dedup.append(p)
        card = e.get("cardinality")
        if card is not None:
            if not (isinstance(card, (list, tuple)) and len(card) == 2 and all(c in CARDINALITIES for c in card)):
                raise ValueError(f"{where}: cardinality must be [from-end, to-end], each one of {', '.join(CARDINALITIES)}")
        kind = e.get("kind", "relation" if card else "data")
        if kind not in self.kinds:
            raise ValueError(f"{where}: unknown kind {kind!r} ({', '.join(self.kinds)})")
        lines = self._label_for(e, kind)
        edge = {"id": e.get("id", f"e{len(self.edges) + 1}_{e['from']}_{e['to']}"), "from": e["from"], "to": e["to"],
                "fromSide": fs, "toSide": ts, "fromSlot": e.get("fromSlot", 0.5), "toSlot": e.get("toSlot", 0.5),
                "rows": (e.get("fromRow"), e.get("toRow")), "pts": dedup, "kind": kind, "lines": lines,
                "card": tuple(card) if card else None, "animate": self._animated(e, kind)}
        if lines:
            if e.get("labelAt"):
                edge["labelAt"] = tuple(e["labelAt"])
            else:
                segs = list(zip(dedup, dedup[1:]))
                (x0, y0), (x1, y1) = max(segs, key=lambda s: abs(s[1][0] - s[0][0]) + abs(s[1][1] - s[0][1]))
                lw, lh = block_size(lines)
                edge["labelAt"] = (((x0 + x1) / 2, y0 - lh / 2 - 6) if y0 == y1 else (x0 + lw / 2 + 8, (y0 + y1) / 2))
        self._add_edge(edge)

    def _add_edge(self, edge: dict):
        edge["id"] = str(edge["id"])
        if edge["id"] in self.els or any(x["id"] == edge["id"] for x in self.edges):
            raise ValueError(f"duplicate id {edge['id']!r} (edge ids must differ from each other and from element ids)")
        self.edges.append(edge)

    def _messages(self, msgs: list[dict]):
        """Sequence-diagram messages between lifelines, stacked top to bottom in the order given."""
        if not msgs:
            return
        lifelines = [el for el in self.order if el["type"] == "lifeline"]
        if not lifelines:
            raise ValueError("messages need lifeline elements")
        cur = self.spec.get("messagesStart", max(l["y"] + l["headerHeight"] for l in lifelines) + 40)
        gap = self.spec.get("messageGap", 48)
        for i, m in enumerate(msgs, 1):
            m = dict(m)
            where = f"message {i} ({m.get('from')}->{m.get('to')})"
            a, b = self._el(m.get("from", ""), where), self._el(m.get("to", ""), where)
            if a["type"] != "lifeline" or b["type"] != "lifeline":
                raise ValueError(f"{where}: messages connect lifelines")
            kind = {"call": "data"}.get(m.get("kind", "call"), m.get("kind", "call"))
            if kind not in self.kinds:
                raise ValueError(f"{where}: unknown kind {kind!r} (call, return, async or an edge kind)")
            y = check_number(m.get("y", cur), f"{where} y")
            if "labelAt" in m:
                check_point(m["labelAt"], f"{where} labelAt")
            ax, bx = a["x"] + a["w"] / 2, b["x"] + b["w"] / 2
            lines = self._label_for(m, kind)
            lw, lh = block_size(lines)
            if a is b:
                pts = [(ax, y), (ax + 40, y), (ax + 40, y + 24), (ax, y + 24)]
                label_at = (ax + 48 + lw / 2, y + 12)
                cur = y + gap + 24
            else:
                pts = [(ax, y), (bx, y)]
                label_at = ((ax + bx) / 2, y - lh / 2 - 5)
                cur = y + gap
            edge = {"id": m.get("id", f"m{i}_{a['id']}_{b['id']}"), "from": a["id"], "to": b["id"], "message": True,
                    "fromSide": "msg", "toSide": "msg", "fromSlot": 0.5, "toSlot": 0.5, "rows": (None, None),
                    "pts": pts, "kind": kind, "lines": lines, "card": None, "animate": self._animated(m, kind)}
            if lines:
                edge["labelAt"] = tuple(m["labelAt"]) if m.get("labelAt") else label_at
            self._add_edge(edge)

    # ----------------------------------------------------------------------- geometry for lint
    def label_box(self, el: dict):
        """Bounding box of an icon's caption."""
        lw, lh = block_size(el["_lines"])
        if not el["_lines"]:
            return None
        if el["labelPos"] == "right":
            return (el["x"] + el["w"] + 10, el["y"] + el["h"] / 2 - lh / 2, lw, lh)
        if el["labelPos"] == "left":
            return (el["x"] - 10 - lw, el["y"] + el["h"] / 2 - lh / 2, lw, lh)
        if el["labelPos"] == "above":
            return (el["x"] + el["w"] / 2 - lw / 2, el["y"] - 4 - lh, lw, lh)
        return (el["x"] + el["w"] / 2 - lw / 2, el["y"] + el["h"] + 4, lw, lh)

    def text_box(self, el: dict):
        lw, lh = block_size(el["_lines"])
        align = el.get("align", "left" if el["id"].startswith("_") else "center")
        x = el["x"] if align == "left" else el["x"] + el["w"] - lw if align == "right" else el["x"] + (el["w"] - lw) / 2
        return (x, el["y"] + (el["h"] - lh) / 2, lw, lh)

    def edge_label_box(self, e: dict):
        lw, lh = block_size(e["lines"])
        lx, ly = e["labelAt"]
        return (lx - lw / 2 - 4, ly - lh / 2 - 2, lw + 8, lh + 4)

    def surface(self, x: float, y: float, skip: dict | None = None) -> str:
        """Fill of the innermost container drawn under the point (x, y), else the canvas background."""
        fill = self.theme["background"]
        for el in self.order:
            if el is skip or el["type"] not in ("group", "lane", "zone"):
                continue
            if el["x"] <= x <= el["x"] + el["w"] and el["y"] <= y <= el["y"] + el["h"]:
                fill = el.get("fill") or self.theme["zoneFill" if el["type"] == "zone" else "background"]
        return fill

    def lane_header(self, el: dict):
        hs = el["headerSize"]
        if el["orientation"] == "horizontal":
            return (el["x"], el["y"], hs, el["h"])
        return (el["x"], el["y"], el["w"], hs)

    def lifeline_line(self, el: dict):
        cx = el["x"] + el["w"] / 2
        return ((cx, el["y"] + el["headerHeight"]), (cx, el["y"] + el["h"]))

    def solids(self):
        """(name, box, owner_id) for everything that must not be overlapped."""
        out = []
        for el in self.order:
            box = (el["x"], el["y"], el["w"], el["h"])
            if el["type"] == "icon":
                out.append((f"icon {el['id']}", box, el["id"]))
                lb = self.label_box(el)
                if lb:
                    out.append((f"caption of {el['id']}", lb, el["id"] + ":label"))
            elif el["type"] == "text":
                out.append((f"text {el['id']}", self.text_box(el), el["id"]))
            elif el["type"] == "lane":
                out.append((f"header of lane {el['id']}", self.lane_header(el), el["id"]))
            elif el["type"] == "lifeline":
                out.append((f"lifeline {el['id']}", (el["x"], el["y"], el["w"], el["headerHeight"]), el["id"]))
            elif el["type"] != "group":
                out.append((f"{el['type']} {el['id']}", box, el["id"]))
        for e in self.edges:
            if e["lines"]:
                out.append((f"label of edge {e['id']}", self.edge_label_box(e), "edge:" + e["id"]))
        return out

    def lint(self) -> list[dict]:
        """Findings as dicts: code (stable rule id), subject, message, fix."""
        w: list[dict] = []
        t = self.theme

        def add(code, subject, message, fix):
            w.append({"code": code, "subject": subject, "message": message, "fix": fix})

        inter = lambda a, b, pad=0: (a[0] < b[0] + b[2] - pad and b[0] < a[0] + a[2] - pad and  # noqa: E731
                                     a[1] < b[1] + b[3] - pad and b[1] < a[1] + a[3] - pad)
        contains = lambda a, b: (a[0] <= b[0] and a[1] <= b[1] and a[0] + a[2] >= b[0] + b[2] and a[1] + a[3] >= b[1] + b[3])  # noqa: E731
        seg_box = lambda p, q: (min(p[0], q[0]), min(p[1], q[1]), abs(q[0] - p[0]) or 0.5, abs(q[1] - p[1]) or 0.5)  # noqa: E731
        solids = self.solids()
        # 1. canvas bounds
        for name, b, owner in solids:
            if b[0] < 0 or b[1] < 0 or b[0] + b[2] > self.W or b[1] + b[3] > self.H:
                add("outside-canvas", owner, f"{name} extends outside the {self.W}x{self.H} canvas",
                    "move it inside the canvas, or enlarge canvas width/height")
        # 2. overlaps between solids
        for i in range(len(solids)):
            for j in range(i + 1, len(solids)):
                (n1, b1, o1), (n2, b2, o2) = solids[i], solids[j]
                if o1.split(":")[0] == o2.split(":")[0]:
                    continue
                if inter(b1, b2, 1) and not contains(b1, b2) and not contains(b2, b1):
                    add("overlap", f"{o1} {o2}", f"{n1} overlaps {n2}", "move one of them apart, or shorten the text")
        # 2b. text that does not fit inside its own shape
        for el in self.order:
            k = el["type"]
            if k in ("box", "terminal", "decision") and el["_lines"]:
                lw, lh = block_size(el["_lines"])
                room_w, room_h = (el["w"] * 0.62 - 4, el["h"] * 0.55) if k == "decision" else \
                                 (el["w"] - el["h"] / 2 - 8, el["h"] - 8) if k == "terminal" else (el["w"] - 8, el["h"] - 8)
                if lw > room_w or lh > room_h:
                    add("text-overflow", el["id"],
                        f"label of {k} {el['id']} (~{lw:.0f}x{lh:.0f}px) does not fit in {el['w']}x{el['h']}; widen the {k} or shorten the text",
                        f"widen {el['id']} or shorten its text; never shrink fonts below 10 px")
            if k == "zone":
                mono = el.get("monoItems", True)
                for it in el.get("items", []):
                    iw = text_width({"text": "▸ " + it, "size": 11, "weight": 400, "mono": mono})
                    if iw > el["w"] - 20:
                        add("text-overflow", el["id"], f"zone {el['id']} item {it!r} (~{iw:.0f}px) is wider than the zone ({el['w']}px)",
                            f"widen zone {el['id']} or shorten the item")
                rows = len(el.get("items", [])) * 18 + 12 + 14 * len(el.get("footer", [])) + 16
                if el["headerHeight"] + 8 + rows > el["h"]:
                    add("text-overflow", el["id"], f"zone {el['id']} content (~{el['headerHeight'] + 8 + rows}px) is taller than the zone ({el['h']}px)",
                        f"make zone {el['id']} taller or drop items")
            if k == "entity":
                lw, _ = block_size(el["_lines"])
                if lw > el["w"] - 16:
                    add("text-overflow", el["id"], f"name of entity {el['id']} (~{lw:.0f}px) is wider than the entity ({el['w']}px)",
                        f"widen entity {el['id']}")
                for c in el["_cols"]:
                    cw = 36 + text_width({"text": c["name"], "size": 11, "weight": 400}) + 12 + \
                        text_width({"text": c["type"], "size": 10, "weight": 400, "mono": True}) + 8
                    if cw > el["w"]:
                        add("text-overflow", el["id"], f"column {c['name']!r} of entity {el['id']} (~{cw:.0f}px) is wider than the entity ({el['w']}px)",
                            f"widen entity {el['id']} or shorten the column type")
            if k == "lane" and el["_lines"]:
                lw, lh = block_size(el["_lines"])
                along = el["h"] if el["orientation"] == "horizontal" else el["w"]
                if lw > along - 16 or lh > el["headerSize"] - 6:
                    add("text-overflow", el["id"], f"title of lane {el['id']} (~{lw:.0f}x{lh:.0f}px) does not fit its header",
                        f"shorten the title, make lane {el['id']} longer, or raise headerSize")
            if k == "lifeline" and el["_lines"]:
                lw, lh = block_size(el["_lines"])
                room = el["w"] - 12 - (round(24 * el["_icon"].aspect) + 8 if el.get("_icon") else 0)
                if lw > room or lh > el["headerHeight"] - 6:
                    add("text-overflow", el["id"], f"label of lifeline {el['id']} (~{lw:.0f}x{lh:.0f}px) does not fit its header",
                        f"widen lifeline {el['id']} or shorten its label")
        # 3. text crossing container borders (groups, zones, lanes)
        for el in self.order:
            if el["type"] not in ("group", "zone", "lane"):
                continue
            x, y, ww, hh = el["x"], el["y"], el["w"], el["h"]
            borders = [(x - 2, y - 2, ww + 4, 4), (x - 2, y + hh - 2, ww + 4, 4), (x - 2, y - 2, 4, hh + 4), (x + ww - 2, y - 2, 4, hh + 4)]
            for name, b, owner in solids:
                if owner == el["id"] or not (name.startswith(("caption", "label", "text"))):
                    continue
                if any(inter(b, br) for br in borders):
                    add("text-on-border", f"{owner} {el['id']}", f"{name} sits on the border of {el['type']} {el['id']}",
                        "move the text (labelAt / labelPos) or give the container more padding")
        # 4. edges
        slots = {}
        segs_by_edge = {}
        for e in self.edges:
            pts = e["pts"]
            segs = list(zip(pts, pts[1:]))
            segs_by_edge[e["id"]] = segs
            for (x0, y0), (x1, y1) in segs:
                if x0 != x1 and y0 != y1:
                    add("diagonal-segment", e["id"], f"edge {e['id']} has a diagonal segment ({x0},{y0})->({x1},{y1})",
                        "add a via waypoint so every segment is horizontal or vertical")
            (x0, y0), (x1, y1) = segs[-1]
            if not e.get("message") and abs(x1 - x0) + abs(y1 - y0) < MIN_LAST_SEGMENT:
                add("short-last-segment", e["id"],
                    f"edge {e['id']} last segment is {abs(x1 - x0) + abs(y1 - y0):.0f}px (<{MIN_LAST_SEGMENT}); arrowhead will crowd the target",
                    "move the target or the elbow so the final straight run is at least 30 px")
            if not e.get("message"):
                for end, side, slot, row in ((e["from"], e["fromSide"], e["fromSlot"], e["rows"][0]),
                                             (e["to"], e["toSide"], e["toSlot"], e["rows"][1])):
                    slots.setdefault((end, side, row if row is not None else round(slot, 3)), []).append(e["id"])
                    if self.els[end]["type"] == "decision" and round(slot, 3) != 0.5:
                        add("decision-slot", e["id"], f"edge {e['id']} attaches to decision {end} off its corner (slot {slot})",
                            "attach edges to a diamond's corners: slot 0.5 on each side")
            for name, b, owner in solids:
                base = owner.split(":")[0]
                if owner == "edge:" + e["id"] or (base in (e["from"], e["to"]) and not owner.endswith(":label")):
                    continue
                if owner.startswith("edge:"):
                    continue
                for p, q in segs:
                    if inter(seg_box(p, q), b, 1):
                        if name.startswith("caption"):
                            add("edge-through-caption", f"{e['id']} {base}", f"edge {e['id']} passes through {name}",
                                f"move {base}'s caption (labelPos) or leave {base} from another side")
                        else:
                            add("edge-through-element", f"{e['id']} {base}", f"edge {e['id']} passes through {name}",
                                "add via waypoints around it, or move it off the corridor")
                        break
        for (el, side, slot), ids in slots.items():
            if len(ids) > 1:
                add("shared-attachment", el, f"edges {', '.join(ids)} share the same attachment point ({el}.{side} @ {slot}); use fromSlot/toSlot 0.25/0.5/0.75",
                    "spread the edges with fromSlot/toSlot 0.25 / 0.5 / 0.75")
        for e in self.edges:
            if e.get("message"):
                for end in (e["from"], e["to"]):
                    el = self.els[end]
                    if not (el["y"] + el["headerHeight"] + 8 <= e["pts"][-1][1] <= el["y"] + el["h"] - 8):
                        add("message-outside-lifeline", e["id"], f"message {e['id']} is outside lifeline {end} (y {e['pts'][-1][1]:.0f})",
                            f"make lifeline {end} taller (h) or start the messages lower")
        # 5. edge labels vs other edges' lines and lifelines
        lifelines = [el for el in self.order if el["type"] == "lifeline"]
        for e in self.edges:
            if not e["lines"]:
                continue
            lb = self.edge_label_box(e)
            for other, segs in segs_by_edge.items():
                if other == e["id"]:
                    continue
                for p, q in segs:
                    if inter(seg_box(p, q), lb, 1):
                        add("label-on-edge", e["id"], f"label of edge {e['id']} sits on edge {other}",
                            "move the label with labelAt, shorten it, or separate the edges")
                        break
            for ll in lifelines:
                p, q = self.lifeline_line(ll)
                if inter(seg_box(p, q), lb, 1):
                    add("label-on-lifeline", e["id"], f"label of {e['id']} sits on lifeline {ll['id']}",
                        "shorten the label, move it with labelAt, or space the lifelines further apart")
        # 6. collinear overlapping segments of different edges
        ids = list(segs_by_edge)
        for i in range(len(ids)):
            for j in range(i + 1, len(ids)):
                for (a0, a1) in segs_by_edge[ids[i]]:
                    for (b0, b1) in segs_by_edge[ids[j]]:
                        if a0[1] == a1[1] == b0[1] == b1[1]:
                            lo, hi = max(min(a0[0], a1[0]), min(b0[0], b1[0])), min(max(a0[0], a1[0]), max(b0[0], b1[0]))
                        elif a0[0] == a1[0] == b0[0] == b1[0]:
                            lo, hi = max(min(a0[1], a1[1]), min(b0[1], b1[1])), min(max(a0[1], a1[1]), max(b0[1], b1[1]))
                        else:
                            continue
                        if hi - lo > 4:
                            add("edges-overlap", f"{ids[i]} {ids[j]}", f"edges {ids[i]} and {ids[j]} run on top of each other for {hi - lo:.0f}px",
                                "give the edges different slots or a separate corridor")
        # 7. edges crossing each other (perpendicular segments intersecting away from shared endpoints)
        for i in range(len(ids)):
            for j in range(i + 1, len(ids)):
                ei, ej = self.edges[i], self.edges[j]
                shared = {ei["from"], ei["to"]} & {ej["from"], ej["to"]}
                for (a0, a1) in segs_by_edge[ids[i]]:
                    for (b0, b1) in segs_by_edge[ids[j]]:
                        h, v = ((a0, a1), (b0, b1)) if a0[1] == a1[1] and b0[0] == b1[0] else \
                               ((b0, b1), (a0, a1)) if b0[1] == b1[1] and a0[0] == a1[0] else (None, None)
                        if h is None:
                            continue
                        x, y = v[0][0], h[0][1]
                        if (min(h[0][0], h[1][0]) + 2 < x < max(h[0][0], h[1][0]) - 2 and
                                min(v[0][1], v[1][1]) + 2 < y < max(v[0][1], v[1][1]) - 2) and not shared:
                            add("edges-cross", f"{ids[i]} {ids[j]}", f"edges {ids[i]} and {ids[j]} cross at ({x:.0f},{y:.0f}); OK only if unavoidable, "
                                "at a right angle, in open space - otherwise reroute with slots/via",
                                "reroute with slots/via; keep it only if unavoidable, at a right angle, in open space")
        # 8. contrast: text on its own fill, brand logos on the surface behind them
        for el in self.order:
            k = el["type"]
            cx, cy = el["x"] + el["w"] / 2, el["y"] + el["h"] / 2
            bg = {"group": el.get("fill"), "zone": el.get("headerFill", t["zoneHeader"]), "lane": el.get("headerFill"),
                  "entity": el.get("headerFill", t["zoneHeader"]), "box": el.get("fill", t["boxFill"]),
                  "terminal": el.get("fill", t["boxFill"]), "decision": el.get("fill", t["boxFill"]),
                  "lifeline": el.get("fill", t["boxFill"])}.get(k) or self.surface(cx, cy, el)
            for ln in el.get("_lines", [])[:1]:
                r = contrast(ln["color"], bg)
                if r is not None and r < 2.5:
                    add("low-contrast", el["id"], f"text of {k} {el['id']} has low contrast ({r:.1f}:1) against {bg}",
                        "change the fill or text colour; with theme: dark, leave fill/color unset so the theme picks them")
            for ref_key, box in (("icon", (cx, cy)),):
                ref = el.get(ref_key) if k in ("icon", "group", "lifeline") else None
                col = brand_colour(ref) if ref else None
                if not col:
                    continue
                surface = el.get("fill", t["boxFill"]) if k == "lifeline" else el.get("fill") if k == "group" else self.surface(*box, el)
                r = contrast(col, surface)
                if r is not None and r < 1.5:
                    add("low-contrast", el["id"], f"logo of {el['id']} ({col}) almost disappears against {surface} ({r:.1f}:1)",
                        f"recolour it with {ref.split('#')[0]}#FFFFFF (or another light colour), or put it on a lighter surface")
        seen, out = set(), []
        for f in w:
            if f["message"] not in seen:
                seen.add(f["message"])
                out.append(f)
        return out

    # ----------------------------------------------------------------------- draw.io
    def _edge_style(self, e: dict, font: str) -> str:
        s = self.kinds[e["kind"]]
        st = f"edgeStyle=none;html=1;rounded=0;strokeColor={s['color']};strokeWidth={s['width']};fontFamily={font};"
        if e["card"]:
            st += f"startArrow={CARDINALITIES[e['card'][0]]};startFill=0;endArrow={CARDINALITIES[e['card'][1]]};endFill=0;startSize=12;endSize=12;"
        else:
            head = {"block": "endArrow=block;endFill=1;", "open": "endArrow=open;endFill=0;", None: "endArrow=none;"}[s.get("head", "block")]
            st += head + ("startArrow=block;startFill=1;" if s["both"] else "")
        if s["dash"]:
            st += f"dashed=1;dashPattern={s['dash']};"
        if e["animate"]:
            st += "flowAnimation=1;"
        if self.sketch:
            st += SKETCH
        return st

    def to_drawio(self) -> str:
        t = self.theme
        font = t["font"]  # full stack, so systems without the first font fall back to sans-serif, not serif
        common = f"html=1;whiteSpace=wrap;fontFamily={font};"
        sk = SKETCH if self.sketch else ""
        # invisible, locked canvas frame: keeps margins when draw.io crops exports/viewers to content bounds
        cells = [f'<mxCell id="_canvas" value="" style="rounded=0;fillColor=none;strokeColor=none;locked=1;selectable=0;" '
                 f'vertex="1" parent="1"><mxGeometry x="0" y="0" width="{self.W}" height="{self.H}" as="geometry"/></mxCell>']

        emitted = {"0", "1", "_canvas"}

        def claim(cid):
            if cid in emitted:
                raise ValueError(f"duplicate id {cid!r} in the draw.io output (an id clashes with another element, "
                                 "edge or a generated part such as <id>_label / <id>_n0); rename one of them")
            emitted.add(cid)

        def vertex(cid, value, style, x, y, w, h, parent="1", el=None):
            claim(cid)
            geo = f'<mxGeometry x="{x}" y="{y}" width="{w}" height="{h}" as="geometry"/>'
            link, tip = (el or {}).get("link"), (el or {}).get("tooltip")
            if link or tip:
                attrs = f"label={quoteattr(value)}" + (f" link={quoteattr(link)}" if link else "") + (f" tooltip={quoteattr(str(tip))}" if tip else "")
                cells.append(f'<UserObject {attrs} id={quoteattr(cid)}><mxCell style={quoteattr(style)} vertex="1" parent="{parent}">{geo}</mxCell></UserObject>')
            else:
                cells.append(f'<mxCell id={quoteattr(cid)} value={quoteattr(value)} style={quoteattr(style)} vertex="1" parent="{parent}">{geo}</mxCell>')

        for el in self.order:
            k, x, y, w, h = el["type"], el["x"], el["y"], el["w"], el["h"]
            if k == "icon":
                pos = {"below": "labelPosition=center;verticalLabelPosition=bottom;align=center;verticalAlign=top;spacingTop=2;",
                       "right": "labelPosition=right;verticalLabelPosition=middle;align=left;verticalAlign=middle;spacingLeft=10;",
                       "left": "labelPosition=left;verticalLabelPosition=middle;align=right;verticalAlign=middle;spacingRight=10;",
                       "above": "labelPosition=center;verticalLabelPosition=top;align=center;verticalAlign=bottom;spacingBottom=2;"}[el["labelPos"]]
                vertex(el["id"], html_label(el["_lines"]),
                       el["_icon"].drawio_style() + f"html=1;whiteSpace=nowrap;fontFamily={font};labelBackgroundColor=none;" + pos, x, y, w, h, el=el)
            elif k == "group":
                dash = "dashed=1;dashPattern=8 4;" if el.get("dashed", False) else ""
                vertex(el["id"], "", f"rounded=1;arcSize={max(1, round(14 * 100 / min(w, h)))};{common}fillColor={el['fill']};"
                       f"strokeColor={el['color']};strokeWidth=1.5;{dash}{sk}", x, y, w, h, el=el)
                tx = x + 16
                if el.get("_icon"):
                    ih = el.get("iconSize", 30)
                    iw = round(ih * el["_icon"].aspect)
                    vertex(el["id"] + "_icon", "", el["_icon"].drawio_style(), x + 16, y + 12, iw, ih)
                    tx = x + 24 + iw
                if el["_lines"]:
                    lw, lh = block_size(el["_lines"])
                    vertex(el["id"] + "_label", html_label(el["_lines"]),
                           f"text;{common}align=left;verticalAlign=middle;whiteSpace=nowrap;", tx, y + 12, lw + 20, max(30, lh + 4))
            elif k == "lane":
                horizontal = el["orientation"] == "horizontal"
                vertex(el["id"], html_label(el["_lines"]),
                       f"swimlane;horizontal={0 if horizontal else 1};startSize={el['headerSize']};{common}fillColor={el['headerFill']};"
                       f"swimlaneFillColor={el['fill']};strokeColor={el['color']};strokeWidth=1.5;collapsible=0;rounded=0;"
                       f"align=center;verticalAlign=middle;{sk}", x, y, w, h, el=el)
            elif k == "zone":
                hd = el["headerHeight"]
                vertex(el["id"], html_label(el["_lines"]),
                       f"swimlane;startSize={hd};rounded=1;arcSize=6;{common}fillColor={el.get('headerFill', t['zoneHeader'])};"
                       f"swimlaneFillColor={el.get('fill', t['zoneFill'])};strokeColor={el.get('color', t['border'])};strokeWidth=1.5;"
                       f"collapsible=0;align=center;verticalAlign=middle;{sk}", x, y, w, h, el=el)
                rows = [("▸ " if el.get("monoItems", True) else "• ", it, True) for it in el.get("items", [])]
                if rows:
                    value = "<br>".join(f'<span style="font-size:11px;color:{t["text"]};'
                                        + ("font-family:Consolas,Menlo,monospace;" if el.get("monoItems", True) else "")
                                        + f'">{hesc(b + s)}</span>' for b, s, _ in rows)
                    vertex(el["id"] + "_items", value, f"text;{common}align=left;verticalAlign=top;spacingLeft=14;spacingTop=4;",
                           x, y + hd + 8, w, 18 * len(rows) + 12)
                if el.get("footer"):
                    value = "<br>".join(f'<span style="font-size:10px;color:{t["muted"]};">{hesc(s)}</span>' for s in el["footer"])
                    vertex(el["id"] + "_footer", value, f"text;{common}align=left;verticalAlign=bottom;spacingLeft=14;spacingBottom=8;",
                           x, y + h - 14 * len(el["footer"]) - 20, w, 14 * len(el["footer"]) + 16)
            elif k in ("box", "terminal"):
                dash = "dashed=1;dashPattern=8 4;" if el.get("dashed") else ""
                arc = 50 if k == "terminal" else max(1, round(el.get("radius", 10) * 100 / min(w, h)))
                vertex(el["id"], html_label(el["_lines"]),
                       f"rounded=1;arcSize={arc};{common}fillColor={el.get('fill', t['boxFill'])};"
                       f"strokeColor={el.get('color', t['boxStroke'])};strokeWidth=1.5;{dash}align=center;verticalAlign=middle;{sk}",
                       x, y, w, h, el=el)
            elif k == "decision":
                vertex(el["id"], html_label(el["_lines"]),
                       f"rhombus;{common}fillColor={el.get('fill', t['boxFill'])};strokeColor={el.get('color', t['boxStroke'])};"
                       f"strokeWidth=1.5;align=center;verticalAlign=middle;{sk}", x, y, w, h, el=el)
            elif k == "entity":
                vertex(el["id"], html_label(el["_lines"]),
                       f"swimlane;startSize={ENTITY_HEADER};rounded=1;arcSize=4;{common}fillColor={el.get('headerFill', t['zoneHeader'])};"
                       f"swimlaneFillColor={el.get('fill', t['boxFill'])};strokeColor={el.get('color', t['boxStroke'])};strokeWidth=1.5;"
                       f"collapsible=0;align=center;verticalAlign=middle;{sk}", x, y, w, h, el=el)
                for i, c in enumerate(el["_cols"]):
                    ry = ENTITY_HEADER + i * ENTITY_ROW
                    if c["keys"]:
                        col = t["key"] if "PK" in c["keys"] else t["foreignKey"]
                        vertex(f"{el['id']}_k{i}", hesc(",".join(c["keys"])),
                               f"text;html=1;fontFamily=Consolas,Menlo,monospace;fontSize=9;fontStyle=1;fontColor={col};align=left;"
                               "verticalAlign=middle;spacingLeft=8;", 0, ry, 36, ENTITY_ROW, parent=el["id"])
                    vertex(f"{el['id']}_n{i}", hesc(c["name"]),
                           f"text;{common}fontSize=11;fontColor={t['text']};align=left;verticalAlign=middle;"
                           + ("fontStyle=1;" if "PK" in c["keys"] else ""), 36, ry, w / 2, ENTITY_ROW, parent=el["id"])
                    vertex(f"{el['id']}_t{i}", hesc(c["type"]),
                           f"text;html=1;fontFamily=Consolas,Menlo,monospace;fontSize=10;fontColor={t['muted']};align=right;"
                           "verticalAlign=middle;spacingRight=8;", w / 2, ry, w / 2, ENTITY_ROW, parent=el["id"])
            elif k == "lifeline":
                hd = el["headerHeight"]
                ic = el.get("_icon")
                iw = round(24 * ic.aspect) if ic else 0
                vertex(el["id"], html_label(el["_lines"]),
                       f"shape=umlLifeline;perimeter=lifelinePerimeter;{common}container=0;collapsible=0;recursiveResize=0;"
                       f"outlineConnect=0;size={hd};fillColor={el.get('fill', t['boxFill'])};strokeColor={el.get('color', t['boxStroke'])};"
                       f"strokeWidth=1.5;dashed=0;" + (f"spacingLeft={iw + 8};" if ic else "") + sk, x, y, w, h, el=el)
                if ic:
                    lw, _ = block_size(el["_lines"])
                    ix = x + (w - (lw + iw + 8)) / 2
                    vertex(el["id"] + "_icon", "", ic.drawio_style(), ix, y + (hd - 24) / 2, iw, 24)
            elif k == "text":
                align = el.get("align", "left" if el["id"].startswith("_") else "center")
                vertex(el["id"], html_label(el["_lines"]), f"text;{common}align={align};verticalAlign=middle;", x, y, w, h, el=el)
            elif k == "legend":
                vertex(el["id"], "", f"rounded=1;arcSize=8;fillColor={t['panel']};strokeColor={t['border']};{sk}", x, y, w, h)
                vertex(el["id"] + "_t", "Legend", f"text;html=1;fontStyle=1;fontSize=11;fontColor={t['text']};align=left;verticalAlign=middle;",
                       x + 12, y + 4, 100, 18)
                for i, (kind, label) in enumerate(el["items"]):
                    ly = y + 30 + i * 18 + 6
                    st = self._edge_style({"kind": kind, "card": None, "animate": False}, font)
                    claim(f"{el['id']}_e{i}")
                    cells.append(f'<mxCell id="{el["id"]}_e{i}" style={quoteattr(st)} edge="1" parent="1"><mxGeometry relative="1" as="geometry">'
                                 f'<mxPoint x="{x + 14}" y="{ly}" as="sourcePoint"/><mxPoint x="{x + 58}" y="{ly}" as="targetPoint"/></mxGeometry></mxCell>')
                    vertex(f"{el['id']}_l{i}", hesc(label), f"text;html=1;fontSize=11;fontColor={t['text']};align=left;verticalAlign=middle;",
                           x + 66, ly - 9, w - 70, 18)

        for e in self.edges:
            a, b = self.els[e["from"]], self.els[e["to"]]
            (sx, sy), (tx, ty) = e["pts"][0], e["pts"][-1]
            style = (self._edge_style(e, font) + f"labelBackgroundColor={t['background']};"
                     f"exitX={(sx - a['x']) / a['w']:.4f};exitY={(sy - a['y']) / a['h']:.4f};exitDx=0;exitDy=0;"
                     f"entryX={(tx - b['x']) / b['w']:.4f};entryY={(ty - b['y']) / b['h']:.4f};entryDx=0;entryDy=0;")
            pts = "".join(f'<mxPoint x="{x}" y="{y}"/>' for x, y in e["pts"][1:-1])
            off = ""
            if e["lines"]:
                mx, my = _midpoint(e["pts"])
                lx, ly = e["labelAt"]
                off = f'<mxPoint x="{lx - mx}" y="{ly - my}" as="offset"/>'
            claim(e["id"])
            cells.append(f'<mxCell id={quoteattr(e["id"])} value={quoteattr(html_label(e["lines"]))} style={quoteattr(style)} edge="1" parent="1" '
                         f'source={quoteattr(e["from"])} target={quoteattr(e["to"])}><mxGeometry relative="1" as="geometry">'
                         + (f'<Array as="points">{pts}</Array>' if pts else "") + off + "</mxGeometry></mxCell>")
        name = clean_text(self.spec.get("title", "Architecture"))
        return (f'<mxfile host="archdiagram" type="device"><diagram id="architecture" name={quoteattr(name[:60])}>'
                f'<mxGraphModel dx="{self.W}" dy="{self.H}" grid="1" gridSize="{GRID}" guides="1" tooltips="1" connect="1" arrows="1" '
                f'fold="1" page="1" pageScale="1" pageWidth="{self.W}" pageHeight="{self.H}" background="{t["background"]}" math="0" shadow="0">'
                '<root><mxCell id="0"/><mxCell id="1" parent="0"/>' + "".join(cells) + "</root></mxGraphModel></diagram></mxfile>")

    # ----------------------------------------------------------------------- SVG
    def to_svg(self) -> tuple[str, int]:
        t = self.theme
        placeholders = 0
        fx = ' filter="url(#sketch)"' if self.sketch else ""
        svg = [f'<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink" width="{self.W}" height="{self.H}" '
               f'viewBox="0 0 {self.W} {self.H}" font-family="{t["font"]}">',
               f"<title>{hesc(clean_text(self.spec.get('title', 'Architecture diagram')))}</title><defs>"]
        for name, s in self.kinds.items():
            head = s.get("head", "block")
            if head == "open":
                svg.append(f'<marker id="m_{name}" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="8" markerHeight="8" '
                           f'orient="auto-start-reverse"><path d="M0,0 L10,5 L0,10" fill="none" stroke="{s["color"]}" stroke-width="1.5"/></marker>')
            else:
                svg.append(f'<marker id="m_{name}" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" '
                           f'orient="auto-start-reverse"><path d="M0,0 L10,5 L0,10 z" fill="{s["color"]}"/></marker>')
        for kind, card in sorted({(e["kind"], c) for e in self.edges if e["card"] for c in e["card"]}):
            col = self.kinds[kind]["color"]
            foot = "M20,3 L8,10 L20,17"
            body = {"one": f'<path d="M12,3 V17 M16,3 V17" stroke="{col}"/>',
                    "zero-or-one": f'<path d="M16,3 V17" stroke="{col}"/><circle cx="7" cy="10" r="3.5" fill="{t["background"]}" stroke="{col}"/>',
                    "many": f'<path d="{foot}" fill="none" stroke="{col}"/>',
                    "one-or-many": f'<path d="{foot} M5,3 V17" fill="none" stroke="{col}"/>',
                    "zero-or-many": f'<path d="{foot}" fill="none" stroke="{col}"/><circle cx="4" cy="10" r="3.5" fill="{t["background"]}" stroke="{col}"/>'}[card]
            svg.append(f'<marker id="er_{kind}_{card}" viewBox="0 0 20 20" refX="20" refY="10" markerWidth="20" markerHeight="20" '
                       f'markerUnits="userSpaceOnUse" orient="auto-start-reverse"><g stroke-width="1.5">{body}</g></marker>')
        if self.sketch:
            svg.append(f'<filter id="sketch" filterUnits="userSpaceOnUse" x="0" y="0" width="{self.W}" height="{self.H}">'
                       '<feTurbulence type="fractalNoise" baseFrequency="0.03" numOctaves="2" seed="7"/>'
                       '<feDisplacementMap in="SourceGraphic" scale="3"/></filter>')
        svg.append("</defs>")
        if any(e["animate"] for e in self.edges):
            css = ["@media (prefers-reduced-motion: no-preference){"]
            for n in sorted({_dash_len(self.kinds[e["kind"]]["dash"]) for e in self.edges if e["animate"]}):
                css.append(f".flow{n}{{animation:flow{n} {n / 16:.2f}s linear infinite}}@keyframes flow{n}{{to{{stroke-dashoffset:-{n}}}}}")
            css.append("}")
            svg.append(f"<style>{''.join(css)}</style>")
        svg.append(f'<rect width="{self.W}" height="{self.H}" fill="{t["background"]}"/>')

        def text_block(lines, x, y, anchor="middle", gap=3):
            out, cy = [], y
            for ln in lines:
                cy += ln["size"]
                fam = ' font-family="Consolas, Menlo, monospace"' if ln.get("mono") else ""
                out.append(f'<text x="{x:.1f}" y="{cy:.1f}" text-anchor="{anchor}" font-size="{ln["size"]}" '
                           f'font-weight="{ln["weight"]}" fill="{ln["color"]}"{fam}>{hesc(ln["text"])}</text>')
                cy += gap
            return out

        def image(ic, x, y, w, h, title=""):
            nonlocal placeholders
            if ic.kind == "image":
                return [f'<image x="{x}" y="{y}" width="{w}" height="{h}" href="{ic.data_uri}" xlink:href="{ic.data_uri}"/>']
            placeholders += 1
            return [f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="6" fill="{t["placeholderFill"]}" stroke="{t["placeholderStroke"]}" stroke-dasharray="3 2"/>',
                    f'<text x="{x + w / 2}" y="{y + h / 2 + 3}" text-anchor="middle" font-size="8" fill="{t["muted"]}">{hesc((ic.title or title)[:14])}</text>']

        for el in self.order:
            k, x, y, w, h = el["type"], el["x"], el["y"], el["w"], el["h"]
            part: list[str] = []
            if k == "group":
                dash = ' stroke-dasharray="8 4"' if el.get("dashed", False) else ""
                part.append(f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="14" fill="{el["fill"]}" stroke="{el["color"]}" stroke-width="1.5"{dash}{fx}/>')
                tx = x + 16
                if el.get("_icon"):
                    ih = el.get("iconSize", 30)
                    iw = round(ih * el["_icon"].aspect)
                    part += image(el["_icon"], x + 16, y + 12, iw, ih)
                    tx = x + 24 + iw
                lw, lh = block_size(el["_lines"])
                part += text_block(el["_lines"], tx, y + 12 + (30 - lh) / 2 - 1, anchor="start")
            elif k == "lane":
                hx, hy, hw, hh = self.lane_header(el)
                part.append(f'<rect x="{x}" y="{y}" width="{w}" height="{h}" fill="{el["fill"]}" stroke="{el["color"]}" stroke-width="1.5"{fx}/>')
                part.append(f'<rect x="{hx}" y="{hy}" width="{hw}" height="{hh}" fill="{el["headerFill"]}" stroke="{el["color"]}" stroke-width="1.5"{fx}/>')
                lw, lh = block_size(el["_lines"])
                cx, cy = hx + hw / 2, hy + hh / 2
                if el["orientation"] == "horizontal":
                    part.append(f'<g transform="rotate(-90 {cx} {cy})">')
                    part += text_block(el["_lines"], cx, cy - lh / 2 - 2)
                    part.append("</g>")
                else:
                    part += text_block(el["_lines"], cx, cy - lh / 2 - 2)
            elif k in ("zone", "entity"):
                hd = el["headerHeight"] if k == "zone" else ENTITY_HEADER
                col = el.get("color", t["border"] if k == "zone" else t["boxStroke"])
                fill = el.get("fill", t["zoneFill"] if k == "zone" else t["boxFill"])
                r = 10 if k == "zone" else 6
                part.append(f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="{r}" fill="{fill}" stroke="{col}" stroke-width="1.5"{fx}/>')
                part.append(f'<path d="M{x},{y + hd} V{y + r} Q{x},{y} {x + r},{y} H{x + w - r} Q{x + w},{y} {x + w},{y + r} V{y + hd} Z" '
                            f'fill="{el.get("headerFill", t["zoneHeader"])}" stroke="{col}" stroke-width="1.5"{fx}/>')
                lw, lh = block_size(el["_lines"])
                part += text_block(el["_lines"], x + w / 2, y + (hd - lh) / 2 - 2)
                if k == "zone":
                    cy = y + hd + 8 + 4
                    mono = el.get("monoItems", True)
                    for it in el.get("items", []):
                        cy += 11 + 7
                        fam = ' font-family="Consolas, Menlo, monospace"' if mono else ""
                        part.append(f'<text x="{x + 14}" y="{cy}" font-size="11" fill="{t["text"]}"{fam}>{hesc(("▸ " if mono else "• ") + it)}</text>')
                    fy = y + h - 8 - 14 * len(el.get("footer", []))
                    for s in el.get("footer", []):
                        fy += 12
                        part.append(f'<text x="{x + 14}" y="{fy}" font-size="10" fill="{t["muted"]}">{hesc(s)}</text>')
                        fy += 2
                else:
                    for i, c in enumerate(el["_cols"]):
                        by = y + ENTITY_HEADER + i * ENTITY_ROW + ENTITY_ROW / 2 + 4
                        if c["keys"]:
                            kc = t["key"] if "PK" in c["keys"] else t["foreignKey"]
                            part.append(f'<text x="{x + 8}" y="{by - 0.5}" font-size="9" font-weight="700" fill="{kc}" '
                                        f'font-family="Consolas, Menlo, monospace">{hesc(",".join(c["keys"]))}</text>')
                        wt = 700 if "PK" in c["keys"] else 400
                        part.append(f'<text x="{x + 36}" y="{by}" font-size="11" font-weight="{wt}" fill="{t["text"]}">{hesc(c["name"])}</text>')
                        part.append(f'<text x="{x + w - 8}" y="{by}" text-anchor="end" font-size="10" fill="{t["muted"]}" '
                                    f'font-family="Consolas, Menlo, monospace">{hesc(c["type"])}</text>')
            elif k in ("box", "terminal"):
                dash = ' stroke-dasharray="8 4"' if el.get("dashed") else ""
                rx = h / 2 if k == "terminal" else el.get("radius", 10)
                part.append(f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="{rx}" fill="{el.get("fill", t["boxFill"])}" '
                            f'stroke="{el.get("color", t["boxStroke"])}" stroke-width="1.5"{dash}{fx}/>')
                lw, lh = block_size(el["_lines"])
                part += text_block(el["_lines"], x + w / 2, y + (h - lh) / 2 - 2)
            elif k == "decision":
                part.append(f'<polygon points="{x + w / 2},{y} {x + w},{y + h / 2} {x + w / 2},{y + h} {x},{y + h / 2}" '
                            f'fill="{el.get("fill", t["boxFill"])}" stroke="{el.get("color", t["boxStroke"])}" stroke-width="1.5"{fx}/>')
                lw, lh = block_size(el["_lines"])
                part += text_block(el["_lines"], x + w / 2, y + (h - lh) / 2 - 2)
            elif k == "lifeline":
                hd = el["headerHeight"]
                (lx0, ly0), (lx1, ly1) = self.lifeline_line(el)
                part.append(f'<line x1="{lx0}" y1="{ly0}" x2="{lx1}" y2="{ly1}" stroke="{el.get("color", t["boxStroke"])}" '
                            f'stroke-width="1.5" stroke-dasharray="6 4"{fx}/>')
                part.append(f'<rect x="{x}" y="{y}" width="{w}" height="{hd}" rx="6" fill="{el.get("fill", t["boxFill"])}" '
                            f'stroke="{el.get("color", t["boxStroke"])}" stroke-width="1.5"{fx}/>')
                lw, lh = block_size(el["_lines"])
                ic = el.get("_icon")
                if ic:
                    iw = round(24 * ic.aspect)
                    ix = x + (w - (lw + iw + 8)) / 2
                    part += image(ic, ix, y + (hd - 24) / 2, iw, 24)
                    part += text_block(el["_lines"], ix + iw + 8, y + (hd - lh) / 2 - 2, anchor="start")
                else:
                    part += text_block(el["_lines"], x + w / 2, y + (hd - lh) / 2 - 2)
            elif k == "icon":
                part += image(el["_icon"], x, y, w, h, el["_lines"][0]["text"] if el["_lines"] else "")
                lb = self.label_box(el)
                if lb:
                    if el["labelPos"] in ("right", "left"):
                        part += text_block(el["_lines"], lb[0], lb[1] - 1, anchor="start")
                    else:
                        part += text_block(el["_lines"], x + w / 2, lb[1] - 2)
            elif k == "text":
                bx, by, bw, bh = self.text_box(el)
                align = el.get("align", "left" if el["id"].startswith("_") else "center")
                anchor, tx = {"left": ("start", el["x"]), "right": ("end", el["x"] + el["w"]), "center": ("middle", el["x"] + el["w"] / 2)}[align]
                part += text_block(el["_lines"], tx, by - 2, anchor=anchor)
            elif k == "legend":
                part.append(f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="8" fill="{t["panel"]}" stroke="{t["border"]}"{fx}/>')
                part.append(f'<text x="{x + 12}" y="{y + 18}" font-size="11" font-weight="700" fill="{t["text"]}">Legend</text>')
                for i, (kind, label) in enumerate(el["items"]):
                    s, ly = self.kinds[kind], y + 30 + i * 18 + 6
                    dash = f' stroke-dasharray="{s["dash"]}"' if s["dash"] else ""
                    ms = f' marker-start="url(#m_{kind})"' if s["both"] else ""
                    me = f' marker-end="url(#m_{kind})"' if s.get("head", "block") else ""
                    part.append(f'<line x1="{x + 14}" y1="{ly}" x2="{x + 58}" y2="{ly}" stroke="{s["color"]}" stroke-width="{s["width"]}"{dash}{me}{ms}/>')
                    part.append(f'<text x="{x + 66}" y="{ly + 4}" font-size="11" fill="{t["text"]}">{hesc(label)}</text>')
            svg += _wrap_link(el, part)

        for e in self.edges:
            s = self.kinds[e["kind"]]
            pts = " ".join(f"{x},{y}" for x, y in e["pts"])
            dash_pat = s["dash"] or ("8 6" if e["animate"] else None)
            dash = f' stroke-dasharray="{dash_pat}"' if dash_pat else ""
            if e["card"]:
                me = f' marker-end="url(#er_{e["kind"]}_{e["card"][1]})"'
                ms = f' marker-start="url(#er_{e["kind"]}_{e["card"][0]})"'
            else:
                me = f' marker-end="url(#m_{e["kind"]})"' if s.get("head", "block") else ""
                ms = f' marker-start="url(#m_{e["kind"]})"' if s["both"] else ""
            cls = f' class="flow{_dash_len(s["dash"])}"' if e["animate"] else ""
            svg.append(f'<polyline points="{pts}" fill="none" stroke="{s["color"]}" stroke-width="{s["width"]}"{dash}{cls}{me}{ms}{fx}/>')
            if e["lines"]:
                bx, by, bw, bh = self.edge_label_box(e)
                svg.append(f'<rect x="{bx:.1f}" y="{by:.1f}" width="{bw:.1f}" height="{bh:.1f}" fill="{t["background"]}" fill-opacity="0.92" rx="3"/>')
                svg += text_block(e["lines"], e["labelAt"][0], by + 1)
        svg.append("</svg>")
        return "\n".join(svg), placeholders


def _dash_len(dash: str | None) -> int:
    """Length of one dash period; animated solid lines use an 8 6 dash."""
    return round(sum(float(v) for v in (dash or "8 6").split()))


def _wrap_link(el: dict, part: list[str]) -> list[str]:
    link, tip = el.get("link"), el.get("tooltip")
    if not (link or tip):
        return part
    title = f"<title>{hesc(str(tip))}</title>" if tip else ""
    if link:
        return [f'<a href={quoteattr(link)} target="_top">{title}'] + part + ["</a>"]
    return [f"<g>{title}"] + part + ["</g>"]


def _midpoint(pts):
    segs = list(zip(pts, pts[1:]))
    total = sum(abs(b[0] - a[0]) + abs(b[1] - a[1]) for a, b in segs)
    half = total / 2
    for a, b in segs:
        L = abs(b[0] - a[0]) + abs(b[1] - a[1])
        if half <= L:
            r = half / L if L else 0
            return (a[0] + (b[0] - a[0]) * r, a[1] + (b[1] - a[1]) * r)
        half -= L
    return pts[-1]


def load_spec(path: Path) -> dict:
    text = path.read_text(encoding="utf-8")
    if path.suffix.lower() in (".yaml", ".yml"):
        try:
            import yaml  # type: ignore
        except ImportError:
            raise ValueError("PyYAML is not installed: `pip install pyyaml`, or write the spec as .json")
        return yaml.safe_load(text)
    return json.loads(text)


def write_atomic(path: Path, text: str) -> None:
    """Write next to the target, then swap it in, so a crash never leaves a half-written file."""
    if path.exists():
        mode = path.stat().st_mode & 0o777
    else:
        umask = os.umask(0)
        os.umask(umask)
        mode = 0o666 & ~umask
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")  # mkstemp makes it 0600
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("spec")
    ap.add_argument("--out-dir", default=".")
    ap.add_argument("--name", help="output base name (default: spec file name)")
    ap.add_argument("--strict", action="store_true", help="exit 1 when lint finds problems, without touching existing outputs")
    ap.add_argument("--json", action="store_true", help="print one JSON object with outputs and coded findings")
    ap.add_argument("--no-svg", action="store_true")
    a = ap.parse_args()
    spec_path = Path(a.spec)

    def fail(msg: str):
        if a.json:
            print(json.dumps({"ok": False, "error": msg}, indent=2))
        else:
            print(f"ERROR: {msg}", file=sys.stderr)
        sys.exit(2)

    try:
        d = Diagram(load_spec(spec_path), spec_path.parent)
        drawio = d.to_drawio()
        svg, placeholders = (None, 0) if a.no_svg else d.to_svg()
    except (ValueError, KeyError, TypeError, OSError, json.JSONDecodeError) as exc:
        fail(f"{spec_path}: {exc}")
    except Exception as exc:  # YAML syntax errors and other spec mistakes
        fail(f"{spec_path}: {type(exc).__name__}: {exc}")
    findings = d.lint()
    out = Path(a.out_dir)
    name = a.name or spec_path.stem.replace(".spec", "")
    targets = [(out / f"{name}.drawio", drawio)] + ([(out / f"{name}.svg", svg)] if svg is not None else [])
    write = not (a.strict and findings)
    if write:
        out.mkdir(parents=True, exist_ok=True)
        for path, text in targets:
            write_atomic(path, text)
    if a.json:
        print(json.dumps({"ok": not findings, "written": write, "outputs": [str(p) for p, _ in targets] if write else [],
                          "elements": len(d.order), "edges": len(d.edges), "svgPlaceholders": placeholders,
                          "findings": findings}, indent=2))
    else:
        if write:
            for path, _ in targets:
                note = ""
                if path.suffix == ".svg" and placeholders:
                    note = (f"  ({placeholders} native stencil(s) drawn as placeholders - "
                            "render the .drawio with render.py for the real look)")
                print(f"wrote {path}{note}")
        print(f"{len(d.order)} elements, {len(d.edges)} edges")
        if findings:
            print(f"LINT: {len(findings)} issue(s)")
            for f in findings:
                print(f"  - [{f['code']}] {f['message']}")
            if not write:
                print("--strict: outputs not written; existing files were left as they were")
        else:
            print("LINT: clean")
    if a.strict and findings:
        sys.exit(1)


if __name__ == "__main__":
    main()
