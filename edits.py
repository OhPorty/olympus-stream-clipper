"""The model's editorial choices turned into exact Olympus edits: the model
names lines and words; this code does the arithmetic.
"""
from __future__ import annotations

TRANSFORM_KEYS = ("x", "y", "scale", "crop_left", "crop_top", "crop_right", "crop_bottom")
PUNCH_ZOOM = {"light": 1.15, "strong": 1.3}
RAMP_SECONDS = 0.25  # how long the zoom takes to go in and come back out


def punched(t: dict, zoom: float, source: tuple[int, int], canvas: tuple[int, int]) -> dict:
    """`t` zoomed in by `zoom` on the middle of its crop, keeping the part
    of the canvas it fills: the crop tightens, the scale grows, and the
    picture moves so the crop's centre stays put.

    Olympus: positions in thousandths of the canvas (x of its width, y of
    its height), scale per mille around the uncropped picture's centre,
    crop in thousandths of the picture; at scale 1000 the picture fits
    inside the canvas."""
    sw, sh = source
    cw, ch = canvas
    fit = min(cw / sw, ch / sh)
    wide, tall = sw * fit / cw, sh * fit / ch  # the picture at 100 %, in canvases
    cl, cr, ct, cb = (t.get(k, 0) for k in ("crop_left", "crop_right", "crop_top", "crop_bottom"))
    scale = t.get("scale", 1000)
    cx, cy = (cl + 1000 - cr) / 2000, (ct + 1000 - cb) / 2000  # crop centre, 0..1
    hx, hy = (1000 - cl - cr) / 2000 / zoom, (1000 - ct - cb) / 2000 / zoom
    new_scale = scale * zoom
    out = dict(t)
    out.update(
        scale=round(new_scale),
        crop_left=round((cx - hx) * 1000), crop_right=round(1000 - (cx + hx) * 1000),
        crop_top=round((cy - hy) * 1000), crop_bottom=round(1000 - (cy + hy) * 1000),
        # The crop centre sits (c - 0.5) picture-widths from the picture's
        # centre; scaling moves it by that times the change in size.
        x=round(t.get("x", 0) + (cx - 0.5) * wide * (scale - new_scale)),
        y=round(t.get("y", 0) + (cy - 0.5) * tall * (scale - new_scale)),
    )
    return out


def punch_steps(clip: int, base: dict, zoomed: dict, start: int, end: int, ramp: int) -> list[dict]:
    """keyframe.set steps: ease in to `zoomed` from `start`, hold, ease back
    out to `base` by `end` (timeline frames, inside the clip)."""
    steps = []
    marks = [(start, base, "ease_in_out"), (start + ramp, zoomed, "hold"),
             (max(start + ramp, end - ramp), zoomed, "ease_in_out"), (end, base, "hold")]
    for key in TRANSFORM_KEYS:
        if base.get(key, 0) == zoomed.get(key, 0):
            continue
        for at, values, interp in marks:
            steps.append({"command": "keyframe.set", "params": {
                "clip": clip, "param": f"transform.{key}", "at": {"frame": at},
                "value": values.get(key, 0), "interp": interp}})
    return steps


def lines_of(words: list[dict], start: float, end: float, most: int = 14) -> list[dict]:
    """The words in [start, end] as numbered lines (from 1): a new line at a
    sentence end, a pause of 0.6 s or `most` words. Each: {n, s, e, words}."""
    lines: list[dict] = []
    for w in (w for w in words if start <= w["s"] <= end):
        cur = lines[-1] if lines else None
        if (cur is None or len(cur["words"]) >= most or w["s"] - cur["e"] > 0.6
                or cur["words"][-1]["text"].rstrip().endswith((".", "?", "!"))):
            cur = {"n": len(lines) + 1, "s": w["s"], "e": w["e"], "words": []}
            lines.append(cur)
        cur["words"].append(w)
        cur["e"] = w["e"]
    return lines


def numbered(lines: list[dict], origin: float) -> str:
    """`n [m:ss] text` per line, times from `origin`."""
    out = []
    for ln in lines:
        t = max(0, int(ln["s"] - origin))
        out.append(f"{ln['n']} [{t // 60}:{t % 60:02d}] " + " ".join(w["text"] for w in ln["words"]))
    return "\n".join(out)


def by_number(lines: list[dict], n) -> dict | None:
    try:
        n = int(n)
    except (TypeError, ValueError):
        return None
    return lines[n - 1] if 1 <= n <= len(lines) else None


def norm(text: str) -> str:
    return "".join(c for c in text.lower() if c.isalnum() or c == "'")


def word_in(line: dict, text) -> dict | None:
    """The line's word matching `text` (case and punctuation ignored)."""
    want = norm(str(text or ""))
    return next((w for w in line["words"] if want and norm(w["text"]) == want), None)
