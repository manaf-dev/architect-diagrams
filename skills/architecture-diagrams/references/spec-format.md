# Diagram spec format

One format for architecture diagrams, flowcharts, sequence diagrams and ER diagrams.

YAML (needs PyYAML) or JSON. Coordinates are absolute canvas pixels, origin top-left; keep them on an 8 px grid.

```yaml
canvas: {width: 1600, height: 860}          # default 1600 x 900
title: Orders platform — AWS serverless       # optional, drawn at (40, 20)
subtitle: API intake → event fan-out → lake   # optional, drawn at (40, 54) — start content at y >= 96
credits: "Icons: AWS Architecture Icons"      # optional, bottom-right
iconLibraries: {acme: ./icons/acme.xml}      # optional extra aliases for lib:<alias>#<Title>
theme: dark                                   # optional: light (default) | dark, or a mapping of overrides:
# theme: {base: dark, text: "#F1F5F9"}       # keys: font, text, muted, border, background, group, groupFill, boxFill,
                                              #   boxStroke, zoneHeader, zoneFill, panel, laneHeader, laneFill, key, foreignKey
sketch: false                                 # optional: hand-drawn line style (draw.io sketch, wobble filter in the SVG)
animate: false                                # optional: true = every edge flows; or a list of kinds, e.g. [data, async]
edgeKinds: {replication: {color: "#0EA5E9", dash: "6 3", width: 2, both: false, legend: Replication}}  # optional custom kinds

elements: [...]   # drawn in order: put boundaries first so they sit behind
edges: [...]
messages: [...]   # sequence diagrams only, see below
legend: {x: 40, y: 712, labels: {control: Orchestration}, order: [data, control]}   # or legend: false; height = 34 + 18 x kinds
```

## Labels

`label` is a string (`"\n"` separates lines) or a list. The first line is the name (bold), the rest are
details (10 px, muted). Any line can be an object to override: `{text, size, weight, color, mono}`.

## Elements

All need a unique `id`. Boxes, groups, zones and text use `x, y, w, h`. Icons use `cx, cy` (centre) or
`x, y`, plus `size` (height; width follows the icon's aspect ratio).

| type | fields |
|---|---|
| `group` | `label`, `icon` (optional ref shown top-left), `iconSize` (30), `color` (stroke), `fill`, `dashed` (default false) |
| `zone` | `title`, `subtitle`, `items` (list, monospace by default; `monoItems: false` for prose), `footer` (list), `color`, `headerFill`, `fill`, `headerHeight` (48) |
| `icon` | `icon` (ref), `size` (48), `label`, `labelPos`: `below` (default) / `right` / `left` / `above` |
| `box` | `label`, `color`, `fill`, `radius` (10), `dashed` |
| `text` | `label`, `align`: `center` (default) / `left` / `right` |
| `terminal` | flowchart start/end (pill): `label`, `color`, `fill` |
| `decision` | flowchart question (diamond): `label`, `color`, `fill`. Attach edges at slot 0.5 (its corners) |
| `lane` | swimlane: `label`, `orientation`: `horizontal` (default, title strip on the left; stack lanes top to bottom) / `vertical` (title on top; lanes side by side), `headerSize` (40), `color`, `fill`, `headerFill` |
| `entity` | ER table: `label` (table name), `columns`, `w`; height follows from the columns (`h` optional). Columns are strings `"name type KEYS"` (`"customer_id uuid FK"`, `"id uuid PK"`, keys comma-separated: `PK,FK`) or `{name, type, key}` |
| `lifeline` | sequence participant: `label`, `icon` (optional ref shown in the header), `x, y, w` (header width), `h` (total length down to the end of the dashed line), `headerHeight` (40), `color`, `fill` |

Every element also accepts `link` (http, https, mailto or a relative path; other schemes are refused) and
`tooltip`. Both are kept in the `.drawio` file and the SVG (GitHub shows README images without links).

## Edges

```yaml
- from: api            # element ids
  to: fn
  kind: data           # data | control | async | alert | telemetry | deploy | sync (two-way) | optional | <custom>
  label: put order     # optional, same label format
  labelAt: [612, 340]  # optional label centre; default = beside the longest segment
  fromSide: right      # optional: left | right | top | bottom (default: chosen from relative position)
  toSide: left
  fromSlot: 0.25       # optional position along the face, 0..1 (default 0.5)
  toSlot: 0.5
  via: [[701, 228], [560, 228]]   # optional waypoints; elbows are inserted to keep segments orthogonal
  animate: true        # optional: overrides the top-level animate for this edge
  id: e_api_fn         # optional; used in lint messages and the .drawio
```

Two more kinds exist for the new diagram types: `return` (dashed, open arrowhead) and `relation` (plain line,
left out of the legend unless listed in `legend.order`).

**ER relationships** attach to the rows that join and carry crow's-foot ends:

```yaml
- from: customer       # the referenced table
  to: orders           # the table holding the foreign key
  fromRow: id          # column names; the edge leaves/enters that row on the left or right face
  toRow: customer_id
  cardinality: [one, zero-or-many]   # [from end, to end]: one | zero-or-one | many | one-or-many | zero-or-many
  label: places        # optional
```

Without `fromRow`/`toRow` an ER edge attaches like any other edge (e.g. `fromSide: bottom` to a table below).

## Messages (sequence diagrams)

```yaml
messageGap: 48         # optional vertical step between messages (default 48)
messagesStart: 184     # optional y of the first message (default: 40 px below the lowest lifeline header)
messages:              # in order, top to bottom
  - {from: browser, to: app, label: GET /login}                       # kind: call (default) = solid arrow
  - {from: app, to: browser, kind: return, label: 302 to Auth0}       # dashed, open arrowhead
  - {from: app, to: queue, kind: async, label: publish}               # any edge kind works
  - {from: app, to: app, label: create session}                       # self-message: a small loop to the right
  - {from: browser, to: auth0, label: authorize, labelAt: [680, 267]} # move a label off a lifeline it skips
  - {from: app, to: db, label: upsert, y: 520}                        # optional fixed y
```

Auto-routing: straight when the endpoints line up (within 2 px), otherwise a Z-shape through the midpoint
(side→opposite side), an L-shape (side→top/bottom), or a U-shape (same side). Anchors are on the icon
image itself, not its caption — so an edge leaving the bottom of an icon with a caption below will cross
the caption (lint reports it).

## Outputs

`archdiagram.py spec --out-dir DIR [--name NAME] [--strict] [--json] [--no-svg]` writes `NAME.drawio` and
`NAME.svg` (each replaced in one step, never half-written) and prints lint findings as `[code] message`.

- `--strict`: exit 1 when lint finds anything, and leave existing output files untouched in that case.
- `--json`: print one object instead of text:
  `{"ok", "written", "outputs", "elements", "edges", "svgPlaceholders", "findings": [{"code", "subject", "message", "fix"}]}`.
  A spec error gives `{"ok": false, "error": "..."}` and exit code 2.

Lint codes: `outside-canvas`, `overlap`, `text-overflow`, `text-on-border`, `diagonal-segment`,
`short-last-segment`, `edge-through-caption`, `edge-through-element`, `shared-attachment`, `label-on-edge`,
`edges-overlap`, `edges-cross`, `low-contrast`, `decision-slot`, `label-on-lifeline`, `message-outside-lifeline`.
