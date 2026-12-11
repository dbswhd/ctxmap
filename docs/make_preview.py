"""Render `docs/preview-graph.png` and `docs/preview-spotlight.png`.

The pictures hold the same data `ctxmap ui` serves (`ctxmap.ui.graph`), laid
out and drawn with the same rules as `ctxmap/ui_static/ctxmap.js`: the force
simulation runs 240 steps, the result is fitted to the canvas, links are
weighed by zoom, labels are drawn in a second pass after every node and lose
to a crowd, the selected node's edges get arrowheads, and the palette is the
viewer's own: a node takes its file's colour (the eight files with the most
symbols get a hue, other files grey, tests pale grey), an edge takes the
calling file's colour, and the selection is blue. A key sits bottom-left.

Refresh the README pictures after the code moves:

    .venv/bin/python -m ctxmap index --root .
    .venv/bin/python docs/make_preview.py --root .

Needs Pillow and numpy — development only, not runtime dependencies
(`pip install -e ".[docs]"`).
"""
from __future__ import annotations

import argparse
import math
import re
import sys
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFont

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from ctxmap import ui  # noqa: E402

W, H = 800, 450           # logical stage size the viewer draws at
SS = 4                    # supersampling
PAD = 60

# light palette of ctxmap/ui_static/ctxmap.css (--bg --text --sub --rule --blue --cat-* --faint --tone-test)
hexrgb = lambda h: tuple(int(h[i:i + 2], 16) for i in (1, 3, 5))  # noqa: E731
PAPER = hexrgb("#ffffff")
INK = hexrgb("#16181d")
MUTE = hexrgb("#6a6f78")
LINE = hexrgb("#e7e9ec")
ACCENT = hexrgb("#2f5bea")
CATS = [hexrgb(h) for h in ("#d9730d", "#1f9d6b", "#8b5cf6", "#dc3d4b", "#b08900", "#db4fa0", "#8a6a4a", "#0f9aa8")]
OTHER = hexrgb("#a3a8b0")
TEST = hexrgb("#d3d6db")
TEST_FILE = re.compile(r"(^|/)(tests?|__tests__)/|(^|/)test_[^/]*$|_test\.\w+$|\.(test|spec)\.\w+$")  # isTestFile() in ctxmap.js
DASHES = {"calls": (), "imports": (1.5, 3), "inherits": (6, 3), "tests": (1, 4)}
FONT_PATHS = ["/usr/share/fonts/truetype/liberation/LiberationMono-Regular.ttf", "/System/Library/Fonts/Menlo.ttc"]
FONT_PATH = next((f for f in FONT_PATHS if Path(f).exists()), FONT_PATHS[0])


def simulate(data: dict, steps: int = 240, seed: int = 7) -> dict:
    """The same forces as `tick()` in ctxmap.js, stepped `steps` times."""
    rng = np.random.default_rng(seed)
    nodes = data["nodes"]
    count = len(nodes)
    files = {f["path"]: i for i, f in enumerate(data["files"])}
    max_degree = max(1, max((n["degree"] for n in nodes), default=0))

    x = np.empty(count)
    y = np.empty(count)
    r = np.empty(count)
    for i, n in enumerate(nodes):
        angle = (i / max(1, count)) * math.pi * 2 * 3
        radius = 40 + math.sqrt(i + 1) * 26
        x[i], y[i] = math.cos(angle) * radius, math.sin(angle) * radius
        r[i] = 3.2 + 11 * math.sqrt(n["degree"] / max_degree)

    src = np.array([l["source"] for l in data["links"]], dtype=int)
    dst = np.array([l["target"] for l in data["links"]], dtype=int)
    keep = (src < count) & (dst < count)
    src, dst = src[keep], dst[keep]
    vx = np.zeros(count)
    vy = np.zeros(count)

    alpha = 1.0
    for _ in range(steps):
        dx = x[None, :] - x[:, None]
        dy = y[None, :] - y[:, None]
        d2 = dx * dx + dy * dy
        tiny = d2 < 1
        if tiny.any():
            dx = np.where(tiny, rng.uniform(-0.3, 0.3, d2.shape), dx)
            dy = np.where(tiny, rng.uniform(-0.3, 0.3, d2.shape), dy)
            d2 = np.where(tiny, 1.0, d2)
        d = np.sqrt(d2)
        force = np.where((d2 < 400000) & ~np.eye(count, dtype=bool), 5200 * alpha / d2, 0.0)
        fx, fy = (dx / d) * force, (dy / d) * force
        # node k takes -fx[k, j] as the pair's first point and +fx[i, k] as its second
        vx += fx.sum(axis=0) - fx.sum(axis=1)
        vy += fy.sum(axis=0) - fy.sum(axis=1)

        if len(src):
            ldx, ldy = x[dst] - x[src], y[dst] - y[src]
            ld = np.sqrt(ldx * ldx + ldy * ldy)
            ld[ld == 0] = 1
            f = (ld - (74 + r[src] + r[dst])) * 0.012 * alpha
            ux, uy = ldx / ld, ldy / ld
            np.add.at(vx, src, ux * f)
            np.add.at(vy, src, uy * f)
            np.add.at(vx, dst, -ux * f)
            np.add.at(vy, dst, -uy * f)

        vx -= x * 0.0009 * alpha
        vy -= y * 0.0009 * alpha
        vx *= 0.82
        vy *= 0.82
        speed = np.hypot(vx, vy)
        fast = speed > 12
        vx = np.where(fast, vx * 12 / np.where(fast, speed, 1), vx)
        vy = np.where(fast, vy * 12 / np.where(fast, speed, 1), vy)
        x += vx
        y += vy
        alpha *= 0.985

    # colour classes, as buildSim() in ctxmap.js: top 8 non-test files by symbol count
    counts: dict[str, int] = {}
    for n in nodes:
        if not TEST_FILE.search(n["file"]):
            counts[n["file"]] = counts.get(n["file"], 0) + 1
    top = [f for f, _ in sorted(counts.items(), key=lambda kv: -kv[1])[:8]]
    tone = [CATS[top.index(n["file"])] if n["file"] in top else TEST if TEST_FILE.search(n["file"]) else OTHER
            for n in nodes]
    return {"x": x, "y": y, "r": r, "tone": tone, "tinted": [n["file"] in top for n in nodes],
            "key": top, "has_tests": any(TEST_FILE.search(n["file"]) for n in nodes)}


def fit(place: dict) -> tuple[float, float, float]:
    x, y = place["x"], place["y"]
    k = min(1.6, max(0.2, min((W - PAD * 2) / max(1.0, x.max() - x.min()),
                              (H - PAD * 2) / max(1.0, y.max() - y.min()))))
    return (k,
            W / 2 - ((x.min() + x.max()) / 2) * k,
            H / 2 - ((y.min() + y.max()) / 2) * k)


def dashes(draw, a, b, width, pattern):
    if not pattern:
        draw.line([a, b], fill=(255, 255, 255, 255), width=width)
        return
    on, off = pattern
    length = math.dist(a, b)
    if not length:
        return
    ux, uy = (b[0] - a[0]) / length, (b[1] - a[1]) / length
    pos = 0.0
    while pos < length:
        end = min(pos + on, length)
        draw.line([(a[0] + ux * pos, a[1] + uy * pos), (a[0] + ux * end, a[1] + uy * end)],
                  fill=(255, 255, 255, 255), width=width)
        pos = end + off


def paint(layer: Image.Image, colour, opacity: int) -> Image.Image:
    """Recolour a white-on-transparent drawing and give it one overall opacity."""
    out = Image.new("RGBA", layer.size, (0, 0, 0, 0))
    out.paste(Image.new("RGBA", layer.size, tuple(colour) + (255,)), (0, 0), layer.split()[3])
    if opacity < 255:
        out.putalpha(layer.split()[3].point(lambda v: v * opacity // 255))
    return out


def opacity(layer: Image.Image, alpha: int) -> Image.Image:
    """Keep the layer's colours and scale its alpha down."""
    if alpha >= 255:
        return layer
    out = layer.copy()
    out.putalpha(layer.split()[3].point(lambda v: v * alpha // 255))
    return out


def spotlight_sets(data: dict, selected: int | None) -> tuple[set, set, set]:
    """The `focusSet()` split: callers, downstream, tests of the selected node."""
    callers, downstream, tests = set(), set(), set()
    if selected is None:
        return callers, downstream, tests
    count = len(data["nodes"])
    for link in data["links"]:
        a, b = link["source"], link["target"]
        if a >= count or b >= count:
            continue
        if link["kind"] == "tests":
            if b == selected:
                tests.add(a)
            elif a == selected:
                tests.add(b)
        elif b == selected:
            callers.add(a)
        elif a == selected:
            downstream.add(b)
    return callers, downstream, tests


def render(data: dict, place: dict, selected: int | None, path: Path) -> None:
    k, tx, ty = fit(place)
    nodes = data["nodes"]
    x, y, r = place["x"], place["y"], place["r"]
    font = ImageFont.truetype(FONT_PATH, round(11 * SS))
    size = (W * SS, H * SS)

    px = lambda wx: (wx * k + tx) * SS      # noqa: E731  world → image
    py = lambda wy: (wy * k + ty) * SS      # noqa: E731

    callers, downstream, tests = spotlight_sets(data, selected)
    linked = callers | downstream | tests

    canvas = Image.new("RGBA", size, PAPER + (255,))

    # links — drawn white on one transparent layer per colour, then tinted: an edge takes the
    # calling file's colour (at 45 %), grey files and tests stay the line grey
    layers: dict[tuple, Image.Image] = {}
    near = Image.new("RGBA", size, (0, 0, 0, 0))
    dn = ImageDraw.Draw(near)
    for link in data["links"]:
        a, b = link["source"], link["target"]
        if a >= len(nodes) or b >= len(nodes):
            continue
        close = selected is not None and (a == selected or b == selected)
        colour = place["tone"][a] if place["tinted"][a] else LINE
        if not close and colour not in layers:
            layers[colour] = Image.new("RGBA", size, (0, 0, 0, 0))
        width = max(1, round((1.5 if close else 1) * SS))
        dashes(dn if close else ImageDraw.Draw(layers[colour]), (px(x[a]), py(y[a])), (px(x[b]), py(y[b])), width,
               [v * SS for v in DASHES.get(link["kind"], ())])
    strong = 1 if k > 0.55 else 0.7
    for colour, layer in layers.items():
        tint = 0.45 if colour != LINE else 1
        canvas.alpha_composite(paint(layer, colour, int((0.16 if selected is not None else strong * tint) * 255)))
    if near.getbbox():
        canvas.alpha_composite(paint(near, ACCENT, int(0.95 * 255)))

    # arrowheads on the selected node's call/import/inherit edges: which way the call goes
    if selected is not None:
        layer = Image.new("RGBA", size, (0, 0, 0, 0))
        d = ImageDraw.Draw(layer)
        head = 6 * SS
        for link in data["links"]:
            a, b = link["source"], link["target"]
            if a >= len(nodes) or b >= len(nodes) or link["kind"] == "tests":
                continue
            if a != selected and b != selected:
                continue
            ax, ay, bx, by = px(x[a]), py(y[a]), px(x[b]), py(y[b])
            dx, dy = bx - ax, by - ay
            dist = math.hypot(dx, dy)
            if dist < r[b] * k * SS + head * 2:
                continue
            ux, uy = dx / dist, dy / dist
            # `tx`/`ty` are the canvas translation — do not reuse those names here
            hx = bx - ux * (r[b] * k * SS + 2 * SS)
            hy = by - uy * (r[b] * k * SS + 2 * SS)
            d.polygon([(hx, hy),
                       (hx - ux * head - uy * head * 0.5, hy - uy * head + ux * head * 0.5),
                       (hx - ux * head + uy * head * 0.5, hy - uy * head - ux * head * 0.5)],
                      fill=(255, 255, 255, 255))
        canvas.alpha_composite(paint(layer, ACCENT, int(0.95 * 255)))

    # nodes — a lit layer and, under spotlight, a faded one
    for lit in (False, True) if selected is not None else (True,):
        layer = Image.new("RGBA", size, (0, 0, 0, 0))
        d = ImageDraw.Draw(layer)
        for i, n in enumerate(nodes):
            is_sel = selected == i
            on = is_sel or i in linked
            if selected is not None and on != lit:
                continue
            if selected is None and not lit:
                continue
            tone = place["tone"][i]
            cx, cy, rr = px(x[i]), py(y[i]), r[i] * k * SS
            if n["kind"] == "module":
                d.ellipse([cx - rr, cy - rr, cx + rr, cy + rr],
                          outline=ACCENT if is_sel else tone, width=max(1, round(2 * SS)))
            else:
                d.ellipse([cx - rr, cy - rr, cx + rr, cy + rr],
                          fill=ACCENT if (is_sel or i in tests) else tone)
            if n.get("modified"):
                d.ellipse([cx - rr - 3 * SS, cy - rr - 3 * SS,
                           cx + rr + 3 * SS, cy + rr + 3 * SS],
                          outline=ACCENT, width=max(1, round(1.4 * SS)))
        canvas.alpha_composite(opacity(layer, 255 if lit else int(0.18 * 255)))

    # labels — after every node, so a node never covers a name; hubs first by degree,
    # then the spotlight, and a crowd loses (drawNodes() in ctxmap.js)
    order = sorted(range(len(nodes)), key=lambda i: -nodes[i]["degree"])
    labelled = set(order[:16])
    forced = set(order[:4])
    picked = [i for i in order
              if (i in labelled or selected == i)
              and (selected is None or selected == i or i in linked)]
    ranked = ([selected] if selected is not None else []) + [i for i in picked if i != selected]
    taken: list[tuple] = []
    dots = [(px(x[i]) - r[i] * k * SS, py(y[i]) - r[i] * k * SS,
             px(x[i]) + r[i] * k * SS, py(y[i]) + r[i] * k * SS) for i in range(len(nodes))]
    measure = ImageDraw.Draw(canvas)

    def overlaps(box, other) -> bool:
        return not (box[2] < other[0] or box[0] > other[2]
                    or box[3] < other[1] or box[1] > other[3])

    for i in ranked:
        is_sel = selected == i
        lx = px(x[i]) + r[i] * k * SS + 5 * SS
        ly = py(y[i])
        tw = measure.textlength(nodes[i]["name"], font=font)
        box = (lx, ly - 6.5 * SS, lx + tw, ly + 6.5 * SS)
        if not is_sel and any(overlaps(box, t) for t in taken):
            continue  # a name never covers another name, hub or not
        crowded = any(overlaps(box, dots[j]) for j in range(len(nodes)) if j != i)
        if crowded and not (i in forced or is_sel):
            continue
        taken.append(box)
        tile = Image.new("RGBA", (int(tw) + 10 * SS, 20 * SS), (0, 0, 0, 0))
        td = ImageDraw.Draw(tile)
        origin = (5 * SS, tile.size[1] / 2)
        td.text(origin, nodes[i]["name"], font=font, anchor="lm",
                fill=ACCENT if is_sel else INK,
                stroke_width=max(1, round(3 * SS)), stroke_fill=PAPER)
        canvas.alpha_composite(tile, (int(lx - 5 * SS), int(ly - tile.size[1] / 2)))

    # key, bottom-left: which colour is which file
    kx, ky = 20 * SS, (H - 16) * SS
    key = [(CATS[j], Path(f).name) for j, f in enumerate(place["key"])]
    key += [(OTHER, "other files")] + ([(TEST, "tests")] if place["has_tests"] else [])
    small = ImageFont.truetype(FONT_PATH, round(10 * SS))
    kd = ImageDraw.Draw(canvas)
    for colour, name in key:
        tw = kd.textlength(name, font=small)
        if kx + 12 * SS + tw > (W - 20) * SS:
            break
        kd.ellipse([kx, ky - 4 * SS, kx + 8 * SS, ky + 4 * SS], fill=colour)
        kd.text((kx + 12 * SS, ky), name, font=small, anchor="lm", fill=MUTE)
        kx += 12 * SS + tw + 14 * SS

    canvas.convert("RGB").save(path, optimize=True)
    print(f"{path}  {size[0]}x{size[1]}  nodes={len(nodes)} links={len(data['links'])} "
          f"k={k:.3f} labels={len(taken)} "
          f"selected={nodes[selected]['name'] if selected is not None else '-'}")


def main() -> int:
    ap = argparse.ArgumentParser(description="render the README preview images")
    ap.add_argument("--root", default=".")
    ap.add_argument("--out", default="docs")
    ap.add_argument("--max-nodes", type=int, default=130)
    ap.add_argument("--spotlight", default="focus_payload")
    args = ap.parse_args()

    data = ui.graph(args.root, max_nodes=args.max_nodes)
    if not data["available"]:
        print(f"no index under {args.root}: run `ctxmap index --root {args.root}` first")
        return 1
    place = simulate(data)
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)

    render(data, place, None, out / "preview-graph.png")
    target = next((i for i, n in enumerate(data["nodes"]) if n["name"] == args.spotlight), None)
    if target is None:
        print(f"spotlight symbol {args.spotlight!r} is not among the drawn nodes")
        return 1
    render(data, place, target, out / "preview-spotlight.png")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
