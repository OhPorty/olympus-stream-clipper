"""The language model that judges moments and writes titles, from whichever
provider the person chose in Settings: OpenAI (or any OpenAI-compatible
server, such as llama.cpp or LM Studio), Google Gemini, Claude or Ollama.

Short, single-purpose prompts with JSON answers, sized so a small local model
copes too. Only the standard library: each provider is one plain HTTP call.
"""
from __future__ import annotations

import json
import re
import urllib.error
import urllib.parse
import urllib.request

# id -> (name shown in Settings, default address, needs a key, example model)
PROVIDERS = {
    "openai": ("OpenAI", "https://api.openai.com/v1", True, "gpt-5-mini"),
    "google": ("Google Gemini", "https://generativelanguage.googleapis.com/v1beta", True, "gemini-2.5-flash"),
    "claude": ("Claude", "https://api.anthropic.com/v1", True, "claude-haiku-5-5"),
    "ollama": ("Ollama", "http://localhost:11434", False, "qwen3:8b"),
}
DEFAULT_PROVIDER = "openai"
ANTHROPIC_VERSION = "2026-10-21"


class ModelError(Exception):
    pass


# --- which model -----------------------------------------------------------

def provider(cfg: dict) -> str:
    p = cfg.get("ai_provider") or DEFAULT_PROVIDER
    return p if p in PROVIDERS else DEFAULT_PROVIDER


def name(cfg: dict) -> str:
    return PROVIDERS[provider(cfg)][0]


def default_url(p: str) -> str:
    return PROVIDERS[p][1]


def url(cfg: dict) -> str:
    """The chosen provider's address: the person's own (a local OpenAI-compatible
    server, Ollama on another machine) or the provider's."""
    p = provider(cfg)
    return ((cfg.get("ai_urls") or {}).get(p) or default_url(p)).rstrip("/")


def model(cfg: dict) -> str:
    return (cfg.get("ai_models") or {}).get(provider(cfg), "")


def needs_key(cfg: dict) -> bool:
    """Ollama never does; OpenAI only at OpenAI's own address (a local
    OpenAI-compatible server usually takes none)."""
    p = provider(cfg)
    if p == "openai":
        return url(cfg) == default_url("openai")
    return PROVIDERS[p][2]


def secret_name(p: str) -> str:
    return f"ai_key_{p}"


# --- HTTP ------------------------------------------------------------------

def _call(target: str, headers: dict, body: dict | None, timeout: int, who: str) -> dict:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(target, data=data, headers={"Content-Type": "application/json", **headers})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        detail = e.read().decode(errors="replace")[:300]
        raise ModelError(f"{who} refused ({e.code}): {detail}") from e
    except OSError as e:
        raise ModelError(f"{who} at {target.split('?')[0]} did not answer: {e}") from e
    except ValueError as e:
        raise ModelError(f"{who}'s answer is not JSON") from e


def models(cfg: dict, key: str | None) -> list[str]:
    """The model names the chosen provider offers this key."""
    p, base, who = provider(cfg), url(cfg), name(cfg)
    if p == "openai":
        reply = _call(base + "/models", {"Authorization": f"Bearer {key}"} if key else {}, None, 20, who)
        return sorted(m["id"] for m in reply.get("data", []) if isinstance(m, dict) and m.get("id"))
    if p == "claude":
        reply = _call(base + "/models?limit=100", {"x-api-key": key or "", "anthropic-version": ANTHROPIC_VERSION},
                      None, 20, who)
        return [m["id"] for m in reply.get("data", []) if isinstance(m, dict) and m.get("id")]
    if p == "google":
        names, token = [], ""
        for _ in range(10):                     # pages of 100
            query = "?pageSize=100" + (f"&pageToken={urllib.parse.quote(token)}" if token else "")
            reply = _call(base + "/models" + query, {"x-goog-api-key": key or ""}, None, 20, who)
            for m in reply.get("models", []):
                if "generateContent" in (m.get("supportedGenerationMethods") or []):
                    names.append(m["name"].removeprefix("models/"))
            token = reply.get("nextPageToken") or ""
            if not token:
                break
        return names
    reply = _call(base + "/api/tags", {}, None, 20, who)      # ollama
    return [m["name"] for m in reply.get("models", []) if isinstance(m, dict) and m.get("name")]


def ask(cfg: dict, key: str | None, system: str, user: str, max_tokens: int = 150) -> dict:
    """One question, one JSON answer, from the chosen provider."""
    p, base, who, chosen = provider(cfg), url(cfg), name(cfg), model(cfg)
    if p == "openai":
        body = {"model": chosen or "local",
                "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
                "response_format": {"type": "json_object"}}
        if base == default_url("openai"):
            # OpenAI's newer models take max_completion_tokens and only their own temperature;
            # reasoning models spend part of it thinking, hence the headroom
            body["max_completion_tokens"] = max(max_tokens * 8, 2048)
        else:
            # a local server (llama.cpp and the like): thinking models answer directly
            body.update(max_tokens=max_tokens, temperature=0.2, chat_template_kwargs={"enable_thinking": False})
        reply = _call(base + "/chat/completions", {"Authorization": f"Bearer {key}"} if key else {}, body, 180, who)
        try:
            text = reply["choices"][0]["message"].get("content") or ""
        except (KeyError, IndexError, TypeError) as e:
            raise ModelError(f"{who} gave no answer: {str(reply)[:200]}") from e
    elif p == "claude":
        # Current Claude models always think and reject temperature; low effort keeps it quick,
        # and max_tokens leaves room for the thinking before the short answer
        body = {"model": chosen, "max_tokens": max(max_tokens * 8, 2048), "system": system,
                "messages": [{"role": "user", "content": user}], "output_config": {"effort": "low"}}
        reply = _call(base + "/messages", {"x-api-key": key or "", "anthropic-version": ANTHROPIC_VERSION},
                      body, 180, who)
        if reply.get("stop_reason") == "refusal":
            raise ModelError(f"{who} declined to answer")
        text = "".join(b.get("text", "") for b in reply.get("content", []) if b.get("type") == "text")
    elif p == "google":
        body = {"systemInstruction": {"parts": [{"text": system}]},
                "contents": [{"role": "user", "parts": [{"text": user}]}],
                # Gemini's thinking models count their thinking in maxOutputTokens
                "generationConfig": {"temperature": 0.2, "maxOutputTokens": max(max_tokens * 8, 2048),
                                     "responseMimeType": "application/json"}}
        target = f"{base}/models/{urllib.parse.quote(chosen)}:generateContent"
        reply = _call(target, {"x-goog-api-key": key or ""}, body, 180, who)
        candidates = reply.get("candidates") or []
        if not candidates:
            raise ModelError(f"{who} gave no answer: {str(reply.get('promptFeedback') or reply)[:200]}")
        parts = (candidates[0].get("content") or {}).get("parts") or []
        text = "".join(part.get("text", "") for part in parts if not part.get("thought"))
    else:                                                       # ollama
        body = {"model": chosen, "stream": False, "format": "json", "think": False,
                "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
                "options": {"temperature": 0.2, "num_predict": max_tokens}}
        reply = _call(base + "/api/chat", {}, body, 300, who)
        text = (reply.get("message") or {}).get("content") or ""
    return _json(text, who)


def _json(text: str, who: str) -> dict:
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.S)
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        raise ModelError(f"{who} did not answer in JSON: {text[:200]}")
    try:
        return json.loads(m.group(0))
    except ValueError as e:
        raise ModelError(f"{who}'s JSON is broken: {text[:200]}") from e


# --- the questions -----------------------------------------------------------

JUDGE = ("You pick moments from a gaming livestream for YouTube Shorts. Judge ONE moment "
         "from its transcript and chat. Good: a funny line or reaction, a clutch or "
         "fail, a surprise, a story with a payoff, hype from chat. Bad: quiet play, "
         "reading chat, logistics, unclear context. Answer JSON only: "
         '{"score": 0-10, "keep": true|false, "reason": "at most 8 words", '
         '"slug": "2-4 lowercase words joined by -"}')


def judge(cfg: dict, key: str | None, game: str, transcript: str, chat: list[str], signals: str) -> dict:
    user = (f"Game: {game or 'unknown'}\nSignals: {signals}\n"
            f"Transcript (streamer):\n{transcript[:1200] or '(no speech)'}\n"
            f"Chat:\n" + "\n".join(chat[:12])[:600])
    return ask(cfg, key, JUDGE, user, 80)


WRITE = ("You write the text for a YouTube Short cut from a gaming livestream. Answer JSON "
         'only: {"title": "under 60 characters, hooky, no clickbait lies", '
         '"description": "1-2 sentences", "hashtags": ["#shorts", "4-6 more"]}')


def write(cfg: dict, key: str | None, game: str, channel: str, transcript: str, reason: str) -> dict:
    user = (f"Game: {game or 'unknown'}\nStreamer: {channel}\nWhy it's good: {reason}\n"
            f"Transcript:\n{transcript[:1200] or '(no speech)'}")
    return ask(cfg, key, WRITE, user, 160)


SHAPE = ("You edit a YouTube Short from a gaming livestream. The numbered lines are the "
         "streamer's speech around a good moment. Choose where the Short starts and ends: "
         "start on the line that sets the moment up or hooks at once (no slow lead-in), "
         "end right after the payoff or reaction (no trailing chatter). It must run "
         "{min}-{max} seconds. Answer JSON only: "
         '{{"start": line number, "end": line number, "reason": "at most 12 words"}}')


def shape(cfg: dict, key: str | None, game: str, lines: str, why: str, min_s: int, max_s: int) -> dict:
    user = (f"Game: {game or 'unknown'}\nWhy it was picked: {why}\n"
            f"Lines ([m:ss] from the first):\n{lines[:3000]}")
    return ask(cfg, key, SHAPE.format(min=min_s, max=max_s), user, 120)


POLISH = ("You edit a vertical YouTube Short from a gaming livestream: facecam on top, "
          "gameplay below, word-by-word captions. From the numbered lines, choose:\n"
          "- emphasis: up to 3 words that carry the moment (the punchline, a shout, a key "
          "name), each as its line number and the exact word;\n"
          "- punch_ins: up to 2 lines to zoom in on, \"facecam\" for a reaction or "
          "\"gameplay\" for the action, \"light\" or \"strong\".\n"
          "Fewer is fine; none when nothing stands out. Answer JSON only: "
          '{"emphasis": [{"line": n, "word": "...", "reason": "..."}], '
          '"punch_ins": [{"line": n, "target": "facecam"|"gameplay", '
          '"strength": "light"|"strong", "reason": "..."}]} (reasons at most 8 words)')


def polish(cfg: dict, key: str | None, game: str, lines: str, why: str) -> dict:
    user = f"Game: {game or 'unknown'}\nThe moment: {why}\nLines:\n{lines[:2500]}"
    return ask(cfg, key, POLISH, user, 300)


SCAN = ("You look for YouTube Shorts in a gaming livestream. The numbered lines are a few "
        "minutes of the streamer's speech. Name the moments a viewer would watch on their "
        "own: a funny line or reaction, a clutch or fail, a surprise, a rant or story with "
        "a payoff. Each runs from the line that sets it up to the line after the payoff, "
        "{min}-{max} seconds. Skip quiet play, reading chat, logistics and anything that "
        "needs earlier context. Most stretches have none or one; never more than 2. "
        "Answer JSON only: "
        '{{"moments": [{{"start": line number, "end": line number, "score": 0-10, '
        '"reason": "at most 8 words", "slug": "2-4 lowercase words joined by -"}}]}}')


def scan(cfg: dict, key: str | None, game: str, lines: str, min_s: int, max_s: int) -> dict:
    user = f"Game: {game or 'unknown'}\nLines ([m:ss] from the first):\n{lines[:4000]}"
    return ask(cfg, key, SCAN.format(min=min_s, max=max_s), user, 220)
