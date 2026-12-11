"""Finding candidate moments from measured signals, before any model is
asked: chat activity (rate against the stream's own baseline, laughter
and hype emotes, clip commands), loudness peaks (measured by Olympus), viewer clips and stream
markers. Only the best few windows reach the language model.
"""
from __future__ import annotations

import re
import statistics

HYPE = re.compile(
    r"\b(lul|lol|lmao|lmfao|kekw|omegalul|icant|pog|pogg+ers|poggers|pogchamp|w|ww+|"
    r"hahah+a*|xd+|dead|💀|😂|🤣|clip it|clipit|no way|omg|wtf|sheesh)\b", re.I)
BOTS = {"nightbot", "streamelements", "streamlabs", "moobot", "fossabot", "wizebot", "sery_bot"}
CLIP_COMMAND = re.compile(r"^\s*!(clip|hunter)\b|twitch\.tv/\w+/clip/", re.I)


def _z(values: list[float], window: int) -> list[float]:
    """Each value against the median and spread of the `window` seconds
    around it (a stream's quiet and busy stretches each have their own
    baseline)."""
    out = []
    half = window // 2
    for i, v in enumerate(values):
        around = values[max(0, i - half):i + half]
        med = statistics.median(around)
        spread = statistics.median([abs(a - med) for a in around]) or 1.0
        out.append((v - med) / (1.4826 * spread))
    return out


def _smooth(values: list[float], width: int) -> list[float]:
    out, acc = [], 0.0
    for i, v in enumerate(values):
        acc += v
        if i >= width:
            acc -= values[i - width]
        out.append(acc / min(i + 1, width))
    return out


def candidates(seconds: int, chat: list[dict], levels: list[float], clips: list[dict],
               markers: list[dict], count: int, lead: int = 20, tail: int = 12) -> list[dict]:
    """The `count` strongest moments: {peak, start, end, score, why}."""
    rate = [0.0] * seconds
    hype = [0.0] * seconds
    commands = [0.0] * seconds
    for m in chat:
        if m.get("user", "").lower().endswith("bot") or m.get("user", "").lower() in BOTS:
            continue  # bots are not reactions
        t = int(m["t"])
        if 0 <= t < seconds:
            rate[t] += 1
            hype[t] += len(HYPE.findall(m["text"]))
            if CLIP_COMMAND.search(m["text"]):
                commands[t] += 1
    # Chat reacts a few seconds after the moment: look back 10 s.
    chat_z = _z(_smooth(rate, 10), 600)
    hype_s = _smooth(hype, 10)
    loud_z = _z(_smooth(levels, 3), 300)
    score = []
    for t in range(seconds):
        later = min(seconds - 1, t + 8)  # the reaction that follows t
        s = max(chat_z[later], 0) * 1.0 + min(hype_s[later], 6) * 0.6 + max(loud_z[t], 0) * 0.8
        score.append(s)
    for c in clips:  # viewers clipped it: strong
        t = int(c["t"] + c.get("seconds", 30) * 0.6)
        for u in range(max(0, t - 5), min(seconds, t + 5)):
            score[u] += 6 + min(c.get("views", 0), 50) / 10
    for m in markers:  # the streamer marked it: strong
        for u in range(max(0, int(m["t"]) - 30), min(seconds, int(m["t"]))):
            score[u] += 5
    for t, n in enumerate(commands):
        if n:
            for u in range(max(0, t - 30), t):
                score[u] += 3 * n
    # Peaks at least a minute apart, strongest first.
    order = sorted(range(seconds), key=lambda t: score[t], reverse=True)
    picked: list[int] = []
    for t in order:
        if score[t] <= 0.5 or len(picked) >= count:
            break
        if all(abs(t - p) >= 60 for p in picked):
            picked.append(t)
    out = []
    for p in picked:
        why = []
        if chat_z[min(seconds - 1, p + 8)] > 2:
            why.append(f"chat x{max(chat_z[min(seconds - 1, p + 8)], 0):.0f}")
        if hype_s[min(seconds - 1, p + 8)] > 1:
            why.append("laughs/hype")
        if loud_z[p] > 2:
            why.append("loud")
        if any(abs(c["t"] - p) < 40 for c in clips):
            why.append("viewer clip")
        if any(0 <= m["t"] - p < 40 for m in markers):
            why.append("marker")
        out.append({"peak": p, "start": max(0, p - lead), "end": min(seconds, p + tail),
                    "score": round(score[p], 1), "why": ", ".join(why) or "activity"})
    return out


def snap(start: float, end: float, words: list[dict], min_len: int, max_len: int):
    """Moves a window's edges to speech boundaries: start where a sentence
    or a pause begins, end after a sentence ends."""
    if not words:
        return start, end
    before = [w for w in words if start - 8 <= w["s"] <= start + 2]
    for i, w in enumerate(before):
        prev = words[words.index(w) - 1] if words.index(w) > 0 else None
        if prev is None or w["s"] - prev["e"] > 0.6 or prev["text"].rstrip().endswith((".", "?", "!")):
            start = w["s"] - 0.3
            break
    after = [w for w in words if end - 3 <= w["e"] <= end + 8]
    for w in after:
        if w["text"].rstrip().endswith((".", "?", "!")):
            end = w["e"] + 0.5
            break
    end = max(end, start + min_len)
    end = min(end, start + max_len)
    return max(0.0, start), end
