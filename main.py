"""Stream Clipper: turns a Twitch VOD into wide clips and vertical Shorts.

Each step is its own command with a short answer, so a model can run the
steps one by one, tell the person how it is going, and pick up again in
a fresh conversation from the VOD id alone: everything lives on disk in
<clips folder>/<YYYY-MM>/<VOD id>/clipper.json. Steps re-run safely.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import threading
import time
import traceback
from pathlib import Path

import ai
import edits
import signals
import twitch
from olympus import Addon, OlympusError

addon = Addon()
PAD = 1.5  # seconds kept before and after each wide clip, for transitions
VIDEO = "stream.ts"  # the VOD as Twitch serves it (MPEG-TS); Olympus reads it as is
LAYOUT = "Stream: facecam over gameplay (vertical)"
DEFAULTS = {
    "clips_folder": str(Path.home() / "Videos" / "Stream Clips"),
    "layout": LAYOUT,
    "ai_provider": ai.DEFAULT_PROVIDER,   # openai | google | claude | ollama
    "ai_urls": {},                        # provider -> the person's own address (empty: the provider's)
    "ai_models": {},                      # provider -> the chosen model
    "twitch_client_id": "",
}
MAX_CLIPS, MIN_SECONDS, MAX_SECONDS = 12, 15, 60
lock = threading.Lock()  # one step at a time
ui = {"status": "", "progress": None, "login": None, "setup": False, "view": "streams",
      "settings": False, "vods": None, "vod": None, "busy": False, "cancel": False,
      "models": None, "models_problem": "", "twitch": None, "confirm": None}
token = {"access": None, "expires": 0.0}


# --- settings and state ---------------------------------------------------

def data_dir() -> Path:
    return Path(addon.hello.get("data_dir") or Path(__file__).parent)


def settings() -> dict:
    path = data_dir() / "settings.json"
    cfg = dict(DEFAULTS)
    if path.exists():
        cfg.update(json.loads(path.read_text(encoding="utf-8")))
    return cfg


def model_key(cfg: dict) -> str | None:
    """The saved key for the chosen provider (None when there is none)."""
    p = ai.provider(cfg)
    key = addon.request("secret.get", {"key": ai.secret_name(p)}).get("value")
    return key or None


def save_settings(cfg: dict) -> None:
    (data_dir() / "settings.json").write_text(json.dumps(cfg, indent=2), encoding="utf-8")


def vod_dir(vod_id: str, create: bool = False) -> Path:
    root = Path(settings()["clips_folder"])
    for found in sorted(root.glob(f"*/{vod_id}")):
        if (found / "clipper.json").exists() or (create and found.is_dir()):
            return found
    if not create:
        raise RuntimeError(f"VOD {vod_id} is not started: call stream_clipper.start first")
    path = root / dt.date.today().strftime("%Y-%m") / vod_id
    path.mkdir(parents=True, exist_ok=True)
    return path


def load(vod_id: str) -> dict:
    folder = vod_dir(vod_id)
    state = json.loads((folder / "clipper.json").read_text(encoding="utf-8"))
    if state["done"].get("fetch") and not (folder / VIDEO).exists():
        state["done"] = {}  # the video is gone (or never came): start from the download
    return state


def save(state: dict) -> None:
    path = vod_dir(state["vod"]) / "clipper.json"
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=1, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)


def hms(seconds: float) -> str:
    s = int(seconds)
    return f"{s // 3600}h{s % 3600 // 60:02d}m{s % 60:02d}s"


def clip_name(state: dict, pick: dict) -> str:
    slug = re.sub(r"[^a-z0-9-]+", "-", (pick.get("slug") or "clip").lower()).strip("-")[:40] or "clip"
    return f"{state['vod']}_{hms(pick['start'])}_{slug}"


def vod_arg(params: dict) -> str:
    vod = str(params.get("vod") or "").strip()
    m = re.search(r"(\d{6,})", vod)
    if not m:
        raise RuntimeError("give the VOD id (the number in its twitch.tv/videos/ link)")
    return m.group(1)


class Cancelled(Exception):
    pass


def note(text: str, progress: float | None = None) -> None:
    if ui["cancel"]:
        raise Cancelled()
    ui["status"], ui["progress"] = text, progress
    addon.progress(text)
    show_panel()


# --- Twitch login (device code) --------------------------------------------

# Twitch refresh tokens of a public client work once: a refresh hands back
# a new one and voids the old. Two refreshes at once would both spend the
# same token, so one at a time, and the new token is stored before use.
token_lock = threading.Lock()


def access_token() -> str | None:
    with token_lock:
        cfg = settings()
        if token["access"] and token["expires"] > time.time() + 60:
            return token["access"]
        refresh_token = addon.request("secret.get", {"key": "twitch_refresh"}).get("value")
        if not refresh_token or not cfg["twitch_client_id"]:
            addon.log("Twitch login: no stored login" if not refresh_token
                      else "Twitch login: no client id in settings")
            return None
        client_secret = addon.request("secret.get", {"key": "twitch_client_secret"}).get("value")
        try:
            got = twitch.refresh(cfg["twitch_client_id"], refresh_token, client_secret)
        except twitch.TwitchError as e:
            addon.log(f"Twitch login: refresh failed: {e}")
            raise
        if got.get("refresh_token"):
            try:
                addon.request("secret.set", {"key": "twitch_refresh", "value": got["refresh_token"]})
            except OlympusError as e:
                # The old token is spent now; without the new one the next
                # start would need a fresh login.
                addon.log(f"Twitch login: could not store the new token: {e}")
                raise
        else:
            addon.log("Twitch login: Twitch sent no new refresh token; keeping the old one")
        token.update(access=got["access_token"], expires=time.time() + got.get("expires_in", 3600))
        addon.log("Twitch login: refreshed")
        return token["access"]


def check_login() -> str:
    """"ok", "expired", "secret" (Confidential app, secret missing) or "none" (never logged in), kept in ui["twitch"].
    Refreshes the token if needed, so it is the real answer."""
    cfg = settings()
    if not cfg.get("twitch_login"):
        ui["twitch"] = "none"
    else:
        try:
            ui["twitch"] = "ok" if access_token() else "expired"
        except twitch.NeedsSecret:
            ui["twitch"] = "secret"
        except twitch.TwitchError:
            ui["twitch"] = "expired"
        except OSError as e:
            addon.log(f"Twitch login: could not reach Twitch ({e}); keeping the login")
        except OlympusError as e:
            addon.log(f"Twitch login: Olympus refused: {e}")
    return ui["twitch"] or "none"


def login_alert() -> list[dict]:
    if ui["login"] or ui["setup"]:
        return []
    if ui["twitch"] == "secret":
        return [{"type": "alert", "level": "error", "title": "Twitch needs your app's client secret",
                 "text": "Your Twitch app is registered as Confidential, so Twitch will not renew the "
                         "login without its secret (this is why you had to log in after every restart). "
                         "On dev.twitch.tv open the app (Manage), press New Secret, and paste it below. "
                         "It is kept in Windows Credential Manager. You will not need to log in again.",
                 "button": {"label": "Open dev.twitch.tv", "action": "open_twitch_apps"}},
                secret_field()]
    if ui["twitch"] != "expired":
        return []
    return [{"type": "alert", "level": "error", "title": "Twitch login expired",
             "text": "Log in again so Stream Clipper can use your viewer clips and stream markers. "
                     "Without them it finds fewer highlights.",
             "button": {"label": "Log in to Twitch", "action": "login"}}]


def secret_field() -> dict:
    has = False
    try:
        has = bool(addon.request("secret.get", {"key": "twitch_client_secret"}).get("value"))
    except OlympusError:
        pass
    return {"type": "field", "key": "twitch_client_secret", "label": "Twitch client secret",
            "kind": "password",
            "placeholder": "Saved: type a new one to replace it" if has else "Not set",
            "help": "Only for Twitch apps registered as Confidential."}


@addon.action("open_twitch_apps")
def _open_apps(_value):
    addon.request("open_url", {"url": "https://dev.twitch.tv/console/apps"})


def start_login() -> str:
    cfg = settings()
    if not cfg["twitch_client_id"]:
        raise RuntimeError("Twitch login needs one-time setup: see the Stream Clipper panel")
    started = twitch.device_start(cfg["twitch_client_id"])
    ui["login"] = {"code": started["user_code"], "url": started["verification_uri"]}
    show_panel()

    def wait():
        deadline = time.time() + started.get("expires_in", 1800)
        try:
            while time.time() < deadline and ui["login"]:
                time.sleep(max(started.get("interval", 5), 2))
                got = twitch.device_poll(cfg["twitch_client_id"], started["device_code"])
                if got:
                    with token_lock:
                        addon.request("secret.set", {"key": "twitch_refresh", "value": got["refresh_token"]})
                    addon.log("Twitch login: logged in, token stored")
                    token.update(access=got["access_token"],
                                 expires=time.time() + got.get("expires_in", 3600))
                    who = twitch.validate(got["access_token"])
                    c = settings()
                    c.update(twitch_login=who["login"], twitch_user_id=who["user_id"])
                    save_settings(c)
                    ui["status"] = f"Logged in to Twitch as {who['login']}"
                    ui["twitch"] = "ok"
                    break
        except Exception as e:
            ui["status"] = f"Twitch login failed: {e}"
            addon.log(f"Twitch login failed: {e}")
        ui["login"] = None
        show_panel()

    threading.Thread(target=wait, daemon=True).start()
    return f"Open {started['verification_uri']} and enter {started['user_code']} (valid {started.get('expires_in', 1800) // 60} min)."


@addon.action("login")
def _login(_value):
    ui["confirm"] = None
    if not settings()["twitch_client_id"]:
        ui["setup"] = True
        show_panel()
        return
    try:
        start_login()
        addon.request("open_url", {"url": ui["login"]["url"]})
    except Exception as e:
        note(f"Twitch login: {e}")


@addon.action("open_activate")
def _open(_value):
    if ui["login"]:
        addon.request("open_url", {"url": ui["login"]["url"]})


@addon.action("logout")
def _logout(_value):
    addon.request("secret.delete", {"key": "twitch_refresh"})
    token.update(access=None, expires=0)
    c = settings()
    c.pop("twitch_login", None)
    save_settings(c)
    ui["status"] = "Logged out of Twitch"
    ui["twitch"] = "none"
    show_panel()


@addon.action("cancel_login")
def _cancel(_value):
    ui["login"] = None
    show_panel()


def layouts() -> list[str]:
    """The person's saved layouts (all layouts if none are saved)."""
    try:
        found = addon.query("templates.list", {"kind": "layout"}) or []
    except OlympusError:
        return []
    mine = [t["name"] for t in found if t.get("saved")]
    return mine or [t["name"] for t in found]


def twitch_items(cfg: dict) -> list[dict]:
    if ui["login"]:
        return [{"type": "text", "text": "Enter this code at twitch.tv/activate:"},
                {"type": "text", "style": "code", "text": ui["login"]["code"]},
                {"type": "row", "items": [
                    {"type": "button", "label": "Open twitch.tv/activate", "action": "open_activate", "primary": True},
                    {"type": "button", "label": "Cancel", "action": "cancel_login"}]}]
    if cfg.get("twitch_login") and ui["twitch"] == "expired":
        return [{"type": "row", "items": [
            {"type": "text", "style": "error", "text": f"Login expired ({cfg['twitch_login']})"},
            {"type": "button", "label": "Log in again", "action": "login", "primary": True},
            {"type": "button", "label": "Log out", "action": "logout"}]}]
    if cfg.get("twitch_login"):
        return [{"type": "row", "items": [
            {"type": "text", "text": f"Logged in as {cfg['twitch_login']}"},
            {"type": "button", "label": "Log out", "action": "logout"}]}] + (
            [] if ui["twitch"] == "secret" else [secret_field()])  # the alert has it then
    if ui["setup"]:
        return [{"type": "text", "text": "One-time setup: Twitch only lets apps log in, so make one for "
                                         "yourself at dev.twitch.tv (Register Your Application: any name, "
                                         "redirect https://localhost, category Other, client type Public) "
                                         "and paste its Client ID here."},
                {"type": "button", "label": "Open dev.twitch.tv", "action": "open_twitch_dev"},
                {"type": "field", "key": "twitch_client_id", "label": "Client ID",
                 "value": cfg["twitch_client_id"] or None},
                {"type": "button", "label": "Cancel", "action": "cancel_setup"}]
    return [{"type": "button", "label": "Log in with Twitch", "action": "login", "primary": True}]


def settings_items(cfg: dict) -> list[dict]:
    has_key = False
    try:
        has_key = bool(model_key(cfg))
    except OlympusError:
        pass
    items = [{"type": "divider"}, {"type": "text", "style": "heading", "text": "Settings"}]
    if cfg.get("twitch_login"):
        items += twitch_items(cfg)
    items += [{"type": "field", "key": "clips_folder", "label": "Clips folder", "kind": "folder",
               "value": cfg["clips_folder"], "help": "Wide clips go in <month>\\<VOD ID>, Shorts in its edits folder."},
              {"type": "text", "text": "Vertical layout"}]
    names = layouts()
    if cfg["layout"] not in names:
        names.insert(0, cfg["layout"])
    items.append({"type": "row", "items": [
        {"type": "button", "label": n, "action": "layout", "value": n, "primary": n == cfg["layout"]}
        for n in names[:6]]})
    p = ai.provider(cfg)
    items += [{"type": "text", "text": "AI model provider"},
              {"type": "row", "items": [
                  {"type": "button", "label": label, "action": "provider", "value": pid, "primary": pid == p}
                  for pid, (label, _url, _needs, _example) in ai.PROVIDERS.items()]}]
    address_help = {"openai": "OpenAI's own address, or any OpenAI-compatible server (llama.cpp, LM Studio), ending in /v1.",
                    "ollama": "Where Ollama runs; leave it as is on this computer."}
    items.append({"type": "field", "key": "ai_url", "label": f"{ai.name(cfg)} address",
                  "value": (cfg.get("ai_urls") or {}).get(p) or "", "placeholder": ai.default_url(p),
                  "help": address_help.get(p, "Leave empty for the provider's own address.")})
    if p != "ollama":
        items.append({"type": "field", "key": "ai_key", "label": f"{ai.name(cfg)} API key", "kind": "password",
                      "placeholder": "Saved: type a new one to replace it" if has_key
                      else ("Not set" if ai.needs_key(cfg) else "Not needed for most local servers")})
    items += model_items(cfg, has_key)
    return items


def model_items(cfg: dict, has_key: bool) -> list[dict]:
    """The provider's models to pick from (asked of it), or a box to type one."""
    can_list = has_key or not ai.needs_key(cfg)
    if ui["models"] is None and can_list:
        try:
            ui["models"], ui["models_problem"] = ai.models(cfg, model_key(cfg)), ""
        except (ai.ModelError, OlympusError) as e:
            ui["models"], ui["models_problem"] = [], str(e)
    chosen = ai.model(cfg)
    items = [{"type": "row", "items": [
        {"type": "text", "text": "Model"},
        {"type": "button", "label": "Refresh list", "action": "refresh_models"}]}]
    names = list(ui["models"] or [])
    if chosen and chosen not in names:
        names.insert(0, chosen)
    for i in range(0, len(names), 3):
        items.append({"type": "row", "items": [
            {"type": "button", "label": n, "action": "model", "value": n,
             "primary": n == chosen} for n in names[i:i + 3]]})
    if not can_list:
        items.append({"type": "text", "style": "muted", "text": f"Save the key to see {ai.name(cfg)}'s models."})
    elif ui["models_problem"]:
        items.append({"type": "text", "style": "error", "text": f"Could not list models: {ui['models_problem']}"})
    elif not chosen:
        items.append({"type": "text", "style": "muted", "text": "Choose the model that judges clips and writes titles."})
    items.append({"type": "field", "key": "ai_model", "label": "Or type a model name",
                  "value": chosen, "placeholder": "e.g. " + ai.PROVIDERS[ai.provider(cfg)][3]})
    return items


def stream_state(vod_id: str) -> dict | None:
    try:
        return load(vod_id)
    except Exception:
        return None


def stream_line(state: dict | None) -> str:
    if not state:
        return "Not processed"
    picks = [p for p in state.get("picks", []) if not p.get("dropped")]
    done = state.get("done", {})
    if done.get("edit"):
        return f"Done: {len(picks)} Shorts"
    if done.get("find"):
        made = sum(1 for p in picks if p.get("edit"))
        return (f"{made} of {len(picks)} Shorts made" if made
                else f"{len(picks)} pick{'s' if len(picks) != 1 else ''} to review")
    return "Started"


def streams_items(cfg: dict) -> list[dict]:
    items = []
    if not cfg.get("twitch_login"):
        items += [{"type": "text", "style": "muted", "text": "Log in to see your streams here."},
                  *twitch_items(cfg)]
    else:
        if ui["vods"] is None:
            try:
                ui["vods"] = twitch.latest_vods(cfg["twitch_login"], 6)
            except Exception as e:
                ui["vods"] = []
                ui["status"] = f"Could not list your streams: {e}"
        items.append({"type": "row", "items": [
            {"type": "text", "style": "heading", "text": "Your streams"},
            {"type": "button", "label": "Refresh", "action": "refresh"}]})
        if not ui["vods"]:
            items.append({"type": "text", "style": "muted", "text": "No past broadcasts on your channel."})
        for v in ui["vods"]:
            state = stream_state(v["id"])
            date = (v.get("createdAt") or "")[:10]
            items += [{"type": "text", "text": v.get("title") or "(untitled)"},
                      {"type": "row", "items": [
                          {"type": "text", "style": "muted",
                           "text": f"{date} \u00b7 {hms(v.get('lengthSeconds', 0))} \u00b7 {stream_line(state)}"},
                          {"type": "button", "label": "Open" if state else "Process",
                           "action": "process", "value": v["id"], "primary": not state,
                           "disabled": ui["busy"]}]}]
    items.append({"type": "field", "key": "vod_link", "label": "Or paste a VOD link",
                  "placeholder": "twitch.tv/videos/\u2026 (press Enter)"})
    return items


def busy_items() -> list[dict]:
    state = stream_state(ui["vod"]) if ui["vod"] else None
    items = [{"type": "text", "style": "heading", "text": (state or {}).get("title") or f"VOD {ui['vod']}"},
             {"type": "progress", "value": ui["progress"] or 0.0, "label": ui["status"] or "Working\u2026"}]
    if ui["cancel"]:
        items.append({"type": "text", "style": "muted", "text": "Stopping after this step\u2026"})
    else:
        items.append({"type": "button", "label": "Cancel", "action": "cancel"})
    return items


def review_items() -> list[dict]:
    state = load(ui["vod"])
    picks = state.get("picks", [])
    keep = [p for p in picks if not p.get("dropped")]
    items = [{"type": "text", "style": "heading", "text": state.get("title") or f"VOD {state['vod']}"},
             {"type": "text", "style": "muted",
              "text": f"{len(picks)} moments found. Untick the ones you don't want."}]
    for p in picks:
        made = " \u2713 made" if p.get("edit") else ""
        items.append({"type": "field", "key": f"keep_{p['n']}", "kind": "toggle", "value": not p.get("dropped"),
                      "label": f"{hms(p['start'])} \u00b7 {p['end'] - p['start']:.0f} s{made}",
                      "help": "\n".join([(p.get("reason") or "") + (" (found by reading the transcript)"
                                                                   if p.get("sources") == ["transcript"] else "")]
                                        + [f"\u2022 {d}" for d in p.get("decisions", [])]).strip() or None})
    todo = [p for p in keep if not p.get("edit")]
    items.append({"type": "row", "items": [
        {"type": "button", "label": f"Make {len(todo)} clip{'s' if len(todo) != 1 else ''}", "action": "make",
         "primary": True, "disabled": not todo or ui["busy"]},
        {"type": "button", "label": "Show in Olympus", "action": "show"},
        {"type": "button", "label": "Open folder", "action": "open_folder"},
        {"type": "button", "label": "Find again", "action": "refind", "disabled": ui["busy"]},
        {"type": "button", "label": "Back", "action": "back"}]})
    return items


def done_items() -> list[dict]:
    state = load(ui["vod"])
    made = [p for p in state.get("picks", []) if p.get("edit")]
    return [{"type": "text", "style": "heading", "text": state.get("title") or f"VOD {state['vod']}"},
            {"type": "text", "text": f"{len(made)} Shorts made, each with its wide clip and a text file "
                                     "with title, description and hashtags."},
            {"type": "row", "items": [
                {"type": "button", "label": "Open folder", "action": "open_folder", "primary": True},
                {"type": "button", "label": "Show in Olympus", "action": "show"},
                {"type": "button", "label": "Review picks", "action": "review"},
                {"type": "button", "label": "Find again", "action": "refind", "disabled": ui["busy"]},
                {"type": "button", "label": "Back", "action": "back"}]}]


def show_panel() -> None:
    cfg = settings()
    try:
        if ui["login"] or ui["setup"]:
            items = twitch_items(cfg)
        elif ui["busy"]:
            items = busy_items()
        elif ui["view"] == "review" and ui["vod"]:
            items = review_items()
        elif ui["view"] == "done" and ui["vod"]:
            items = done_items()
        else:
            items = streams_items(cfg)
        if ui["confirm"] and not ui["busy"]:
            items = [{"type": "alert", "level": "warning", "title": "Process without Twitch?",
                      "text": "Your Twitch login has expired, so this stream would be processed without "
                              "its viewer clips and stream markers, and fewer highlights would be found."},
                     {"type": "row", "items": [
                         {"type": "button", "label": "Log in first", "action": "login", "primary": True},
                         {"type": "button", "label": "Process without it", "action": "process_anyway"},
                         {"type": "button", "label": "Cancel", "action": "cancel_confirm"}]},
                     {"type": "divider"}] + items
        else:
            items = login_alert() + items
        if not ui["busy"] and ui["status"]:
            items += [{"type": "text", "style": "error" if ui["status"].startswith(("Could", "Failed", "Stopped"))
                       else "muted", "text": ui["status"]}]
        if not ui["busy"] and not ui["login"] and not ui["setup"]:
            items += settings_items(cfg) if ui["settings"] else [
                {"type": "divider"}, {"type": "button", "label": "Settings", "action": "toggle_settings"}]
            if ui["settings"]:
                items.append({"type": "button", "label": "Hide settings", "action": "toggle_settings"})
        addon.request("panel.set", {"title": "Stream Clipper", "items": items})
    except OlympusError as e:
        addon.log(f"panel: {e}")


def run_steps(vod_id: str, steps: list[str]) -> None:
    """Runs steps in order from a panel button, showing progress in the panel."""
    if ui["busy"]:
        return
    ui.update(busy=True, cancel=False, vod=vod_id, status="Starting\u2026", progress=0.0)
    show_panel()
    try:
        for step in steps:
            if ui["cancel"]:
                raise Cancelled()
            addon.log(f"VOD {vod_id}: {step}")
            answer = STEPS[step]({"vod": vod_id, "limit": 999}, {})
            addon.log(f"VOD {vod_id}: {step} done: {str(answer).splitlines()[0][:200]}")
        state = load(vod_id)
        ui["view"] = "done" if state["done"].get("edit") else "review"
        ui["status"] = ""
    except Cancelled:
        ui["status"] = "Stopped. Open the stream again to carry on where it left off."
        ui["view"] = "streams"
    except Exception as e:
        addon.log(f"VOD {vod_id} failed:\n{traceback.format_exc()}")
        ui["status"] = f"Failed: {e}"
        ui["view"] = "streams"
    ui.update(busy=False, cancel=False, progress=None)
    show_panel()


@addon.action("process")
def _process(vod_id):
    state = stream_state(str(vod_id))
    done = (state or {}).get("done", {})
    ui["vod"] = str(vod_id)
    if done.get("edit"):
        ui["view"] = "done"
        show_panel()
    elif done.get("find"):
        ui["view"] = "review"
        show_panel()
    else:
        if not done.get("fetch") and check_login() in ("expired", "secret") and ui["confirm"] != str(vod_id) + "!":
            ui["confirm"] = str(vod_id)  # asked first: log in, or go on without
            show_panel()
            return
        ui["confirm"] = None
        steps = ["fetch", "transcribe", "find"] if state else ["start", "fetch", "transcribe", "find"]
        run_steps(str(vod_id), [s for s in steps if not done.get(s)])


@addon.action("process_anyway")
def _process_anyway(_value):
    vod = ui["confirm"]
    if vod:
        ui["confirm"] = vod + "!"  # the person said go on without the login
        _process(vod)


@addon.action("cancel_confirm")
def _cancel_confirm(_value):
    ui["confirm"] = None
    show_panel()


@addon.action("refind")
def _refind(_value):
    """Finds the moments again (new picks; Shorts already made stay on disk)."""
    if ui["vod"]:
        run_steps(ui["vod"], ["find"])


@addon.action("make")
def _make(_value):
    run_steps(ui["vod"], ["cut", "edit"])


@addon.action("cancel")
def _cancel_run(_value):
    ui["cancel"] = True
    show_panel()


@addon.action("open_folder")
def _open_folder(_value):
    os.startfile(vod_dir(ui["vod"]))


@addon.action("show")
def _show(_value):
    """Opens the stream's project at the VOD timeline, picks marked on it."""
    if ui["busy"] or not lock.acquire(blocking=False):
        return
    try:
        state = load(ui["vod"])
        open_vod(state)
        ui["status"] = ""
    except Exception as e:
        ui["status"] = f"Could not open the project: {e}"
    finally:
        lock.release()
    show_panel()


@addon.action("review")
def _review(_value):
    ui["view"] = "review"
    show_panel()


@addon.action("back")
def _back(_value):
    ui.update(view="streams", status="")
    show_panel()


@addon.action("refresh")
def _refresh(_value):
    ui.update(vods=None, status="")
    show_panel()


@addon.action("toggle_settings")
def _toggle_settings(_value):
    ui["settings"] = not ui["settings"]
    show_panel()


@addon.change
def _changed(key, value):
    value = value.strip() if isinstance(value, str) else value
    if key == "vod_link":
        m = re.search(r"(\d{6,})", value or "")
        if not m:
            ui["status"] = "Could not find a VOD id in that link"
            show_panel()
            return
        _process(m.group(1))
        return
    if key.startswith("keep_") and ui["vod"]:
        state = load(ui["vod"])
        for p in state.get("picks", []):
            if f"keep_{p['n']}" == key:
                p["dropped"] = not value
        save(state)
        show_panel()
        return
    if key in ("ai_key", "ai_url", "ai_provider"):
        ui["models"] = None  # asked again with the new provider, address or key
    if key == "twitch_client_secret":
        if value:
            addon.request("secret.set", {"key": "twitch_client_secret", "value": value.strip()})
            check_login()
            ui["status"] = ("Twitch client secret saved; login renewed" if ui["twitch"] == "ok"
                            else "Twitch client secret saved")
    elif key == "ai_key":
        if value:
            cfg = settings()
            addon.request("secret.set", {"key": ai.secret_name(ai.provider(cfg)), "value": value.strip()})
            ui["status"] = f"{ai.name(cfg)} key saved"
    elif key == "ai_url" and value and not value.startswith(("http://", "https://")):
        ui["status"] = "The address starts with http:// or https://"
    elif key in ("ai_url", "ai_model", "ai_provider"):
        cfg = settings()
        p = ai.provider(cfg)
        if key == "ai_provider":
            cfg["ai_provider"] = value if value in ai.PROVIDERS else ai.DEFAULT_PROVIDER
        else:
            field = "ai_urls" if key == "ai_url" else "ai_models"
            value = (value or "").strip().rstrip("/") if key == "ai_url" else (value or "").strip()
            cfg[field] = {**(cfg.get(field) or {}), p: value}
        save_settings(cfg)
        ui["status"] = ""
    elif key in ("clips_folder", "twitch_client_id", "layout"):
        if key == "clips_folder":
            ui["vods"] = None
        cfg = settings()
        cfg[key] = value or DEFAULTS[key]
        save_settings(cfg)
        ui["status"] = ""
        if key == "twitch_client_id" and value:
            ui["setup"] = False
            _login(None)
            return
    show_panel()


@addon.action("model")
def _model(value):
    _changed("ai_model", value)


@addon.action("provider")
def _provider(value):
    _changed("ai_provider", value)


@addon.action("refresh_models")
def _refresh_models(_value):
    ui["models"] = None
    show_panel()


@addon.action("layout")
def _layout(value):
    _changed("layout", value)


@addon.action("cancel_setup")
def _cancel_setup(_value):
    ui["setup"] = False
    show_panel()


@addon.action("open_twitch_dev")
def _open_dev(_value):
    addon.request("open_url", {"url": "https://dev.twitch.tv/console/apps/create"})


def on_ready() -> None:
    show_panel()
    if check_login() in ("expired", "secret"):
        addon.progress("Twitch needs your app's client secret: see the Stream Clipper panel"
                       if ui["twitch"] == "secret"
                       else "Twitch login expired: log in again in the Stream Clipper panel")
        try:
            addon.request("panel.show")
        except OlympusError:
            pass
    show_panel()


addon.on_ready = on_ready


# --- commands -------------------------------------------------------------

@addon.command("stream_clipper.open", "Open Stream Clipper",
               "Shows Stream Clipper's panel (Add-ons side tab): your streams, picks to review, "
               "and settings.")
def cmd_settings(_params, _context):
    show_panel()
    addon.request("panel.show")
    return "Stream Clipper is open in the Add-ons tab"


@addon.query_handler("stream_clipper.configure", "Change settings",
                     "For models: sets clips_folder or layout (a layout template's name). "
                     "Answers the settings.", {
    "type": "object", "properties": {"clips_folder": {"type": "string"}, "layout": {"type": "string"}}}, menu=False)
def q_configure(params):
    for k in ("clips_folder", "layout"):
        if params.get(k):
            _changed(k, params[k])
    cfg = settings()
    return {"clips_folder": cfg["clips_folder"], "layout": cfg["layout"]}


@addon.command("stream_clipper.login", "Log in to Twitch",
               "Starts the Twitch login: answers with a code for the person to enter at "
               "twitch.tv/activate (on any device). Needed for markers and viewer clips only.", menu=False)
def cmd_login(_params, _context):
    return start_login()


def summary(state: dict) -> str:
    steps = ["fetch", "transcribe", "find", "cut", "edit"]
    done = [s for s in steps if state.get("done", {}).get(s)]
    nxt = next((s for s in steps if s not in done), None)
    picks = [p for p in state.get("picks", []) if not p.get("dropped")]
    line = f"VOD {state['vod']} \u201c{state.get('title', '')[:50]}\u201d ({hms(state.get('seconds', 0))})"
    if picks:
        line += f", {len(picks)} clips"
    return line + (f". Next: stream_clipper.{nxt}" if nxt else ". All done") + f". Folder: {vod_dir(state['vod'])}"


@addon.query_handler("stream_clipper.status", "Status",
                     "Where each stream is (or one VOD's state and picks), and the next step.", {
    "type": "object", "properties": {"vod": {"type": "string", "description": "VOD id (blank: all recent)."}}}, menu=False)
def q_status(params):
    cfg = settings()
    if params.get("vod"):
        state = load(vod_arg(params))
        return {"summary": summary(state), "picks": picks_lines(state)}
    root = Path(cfg["clips_folder"])
    states = sorted(root.glob("*/*/clipper.json"), key=lambda p: p.stat().st_mtime, reverse=True)[:5]
    return {"twitch": cfg.get("twitch_login") or "not logged in",
            "streams": [summary(json.loads(p.read_text(encoding="utf-8"))) for p in states]}


def picks_lines(state: dict) -> list[str]:
    out = []
    for p in state.get("picks", []):
        flag = " (dropped)" if p.get("dropped") else ""
        out.append(f"{p['n']}. {hms(p['start'])} {p['end'] - p['start']:.0f}s "
                   f"score {p.get('score', '?')}: {p.get('reason', '')}{flag}")
    return out


VOD_PARAM = {"type": "object", "required": ["vod"], "properties": {
    "vod": {"type": "string", "description": "VOD id or link, or \"latest\" (start only)."}}}


@addon.command("stream_clipper.start", "Start a stream…",
               "Step 1: makes the VOD's folder (<clips>/<YYYY-MM>/<VOD id>) and reads its title, "
               "game and length. `vod`: an id, a twitch.tv/videos link, or \"latest\".", VOD_PARAM, menu=False)
def cmd_start(params, _context):
    with lock:
        cfg = settings()
        if str(params.get("vod", "")).strip().lower() == "latest":
            channel = cfg.get("twitch_login") or cfg.get("channel")
            if not channel:
                raise RuntimeError("log in with Twitch (Stream Clipper panel) to use \"latest\", or give a VOD id or link")
            vods = twitch.latest_vods(channel, 1)
            if not vods:
                raise RuntimeError(f"{channel} has no VODs")
            vod_id = vods[0]["id"]
        else:
            vod_id = vod_arg(params)
        v = twitch.vod(vod_id)
        path = vod_dir(vod_id, create=True) / "clipper.json"
        state = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {"vod": vod_id, "done": {}}
        state.update(title=v.title, game=v.game, channel=v.login, created_at=v.created_at, seconds=v.seconds)
        path.write_text(json.dumps(state, indent=1, ensure_ascii=False), encoding="utf-8")
        note(f"Started VOD {vod_id}")
        return summary(state)


@addon.command("stream_clipper.fetch", "Download a stream…",
               "Step 2: downloads the VOD's video at source quality (as Twitch serves it, no "
               "conversion), its chat replay and (when logged in) stream markers and viewer "
               "clips. A few minutes for a long stream.", VOD_PARAM, menu=False)
def cmd_fetch(params, _context):
    with lock:
        state = load(vod_arg(params))
        folder = vod_dir(state["vod"])
        video = folder / VIDEO
        if not video.exists():
            q = twitch.qualities(state["vod"])
            source = q.get("chunked") or max(q.values(), key=lambda v: v[1])
            segs = twitch.segments(source[0])
            twitch.download(segs, video, lambda i, n: note(f"Downloading the stream: {i} of {n} pieces", i / n))
        (folder / "audio.m4a").unlink(missing_ok=True)  # left by older versions
        if not (folder / "chat.json").exists():
            note("Reading chat replay")
            try:
                msgs = twitch.chat(state["vod"], lambda n: note(f"Chat: {n} messages"))
            except twitch.TwitchError as e:
                msgs, state["chat_problem"] = [], str(e)
            (folder / "chat.json").write_text(json.dumps(msgs, ensure_ascii=False), encoding="utf-8")
        chat_count = len(json.loads((folder / "chat.json").read_text(encoding="utf-8")))
        cfg, extra = settings(), {"markers": [], "clips": []}
        tok = None
        try:
            tok = access_token()
        except twitch.TwitchError as e:
            state["login_problem"] = str(e)
            ui["twitch"] = "secret" if isinstance(e, twitch.NeedsSecret) else "expired"
        if tok:
            v = twitch.vod(state["vod"])
            extra["markers"] = twitch.markers(cfg["twitch_client_id"], tok, state["vod"])
            extra["clips"] = twitch.clips(cfg["twitch_client_id"], tok, cfg["twitch_user_id"], v)
        (folder / "twitch.json").write_text(json.dumps(extra, ensure_ascii=False), encoding="utf-8")
        state["done"]["fetch"] = True
        save(state)
        note("Downloaded")
        login = "" if tok else " (not logged in: no markers or viewer clips)"
        return (f"Video {hms(state['seconds'])}, {chat_count} chat messages, "
                f"{len(extra['markers'])} markers, {len(extra['clips'])} viewer clips{login}. "
                f"Next: stream_clipper.transcribe")


def open_project(state: dict) -> dict:
    """Opens (or makes) the VOD's Olympus project; its info."""
    path = vod_dir(state["vod"]) / f"{state['vod']}.ichor"
    method = "project.open" if path.exists() else "project.new"
    return addon.request(method, {"path": str(path)})


def open_vod(state: dict) -> None:
    """Opens the VOD's project at its VOD timeline (the whole stream)."""
    open_project(state)
    addon.request("timeline.open", {"timeline": state["timeline"]})


def frames(seconds: float, rate: dict) -> int:
    return int(round(seconds * rate["num"] / rate["den"]))


def seconds_of(frame: int, rate: dict) -> float:
    return frame * rate["den"] / rate["num"]


@addon.command("stream_clipper.transcribe", "Transcribe stream…",
               "Step 3: opens the VOD's Olympus project, puts the stream on its VOD timeline "
               "and transcribes it with Parakeet (local GPU). The open project must have no "
               "unsaved changes.", VOD_PARAM, menu=False)
def cmd_transcribe(params, _context):
    with lock:
        state = load(vod_arg(params))
        if not state["done"].get("fetch"):
            raise RuntimeError("download first: stream_clipper.fetch")
        info = open_project(state)
        note("Adding the stream to the project")
        media = addon.request("media.import", {"path": str(vod_dir(state["vod"]) / VIDEO)})
        state["media"], state["rate"] = media["media"], media["rate"]
        if state.get("timeline") not in {t["id"] for t in info["timelines"]}:
            size = next((m for m in addon.query("media.list", {}) if m["id"] == media["media"]), {})
            addon.request("apply", {"label": "Stream Clipper: the stream", "steps": [
                {"command": "timeline.create", "params": {
                    "name": "VOD", "rate": media["rate"], "open": True,
                    "width": size.get("width") or 1920, "height": size.get("height") or 1080}}]})
            state["timeline"] = addon.request("project.info")["timeline"]
            addon.request("apply", {"label": "Stream Clipper: place the stream", "steps": [
                {"command": "clip.insert", "params": {
                    "track": tracks_of("video")[0]["id"], "media": media["media"],
                    "source": {"start": 0, "end": media["duration"]}, "at": {"frame": 0}}}]})
            # The empty timeline a new project starts with is not needed.
            if len(info["timelines"]) == 1:
                addon.request("apply", {"label": "Stream Clipper: tidy", "steps": [
                    {"command": "timeline.delete", "params": {"timeline": info["timelines"][0]["id"]}}]})
        addon.request("timeline.open", {"timeline": state["timeline"]})
        save(state)
        note("Transcribing (Parakeet: progress in Olympus's status bar)")
        words = addon.request("media.transcribe", {"media": media["media"]})["words"]
        addon.request("project.save")
        state["done"]["transcribe"] = True
        save(state)
        note(f"Transcribed: {words} words")
        return f"{words} words transcribed. Next: stream_clipper.find"


def transcript_words(state: dict) -> list[dict]:
    """Every word of the stream: {text, s, e} in seconds."""
    words, start = [], None
    while True:
        params = {"media": state["media"], "view": "words"}
        if start is not None:
            params["start_ms"] = start
        page = addon.query("transcript.get", params)
        for w in page.get("words", []):
            words.append({"text": w["text"], "s": w["start_ms"] / 1000, "e": w["end_ms"] / 1000})
        start = page.get("next")
        if start is None:
            return words


def check_model(cfg: dict) -> str | None:
    """The chosen provider's key (None when it needs none), once the provider
    answers and offers the chosen model; otherwise why not (before any long
    work starts)."""
    who, chosen = ai.name(cfg), ai.model(cfg)
    if not chosen:
        raise RuntimeError(f"choose the {who} model in Settings first")
    key = model_key(cfg)
    if not key and ai.needs_key(cfg):
        raise RuntimeError(f"save the {who} API key in Settings first")
    try:
        offered = ai.models(cfg, key)
    except ai.ModelError as e:
        raise RuntimeError(f"{e} (check the {who} address and key in Settings)") from e
    if offered and chosen not in offered:
        raise RuntimeError(f"{who} has no model \"{chosen}\": choose one in Settings")
    return key


def loudness(state: dict) -> list[float]:
    """Level (dBFS) per second of the stream, measured by Olympus on the VOD
    timeline (two minutes per query, so the window stays responsive)."""
    rate, total = state["rate"], int(state["seconds"])
    levels = [-90.0] * total
    step = frames(120, rate)
    end = frames(total, rate)
    for at in range(0, end, step):
        note(f"Measuring loudness: {hms(seconds_of(at, rate))} of {hms(total)}", at / max(end, 1))
        began = time.time()
        heard = addon.query("audio.describe", {"start": at, "end": min(at + step, end)})
        if at == 0:
            addon.log(f"loudness: {time.time() - began:.1f} s per two minutes of stream")
        for sec in heard.get("seconds", []):
            t = int(seconds_of(sec["start"], rate))
            if 0 <= t < total:
                levels[t] = max(float(sec["level_db"]), -90.0)
    return levels


def mark_picks(state: dict) -> None:
    """The picks as markers on the VOD timeline (old pick markers removed)."""
    tl = addon.query("timeline.get", {"view": "json"})
    steps = [{"command": "marker.remove", "params": {"marker": m["id"]}}
             for m in tl.get("markers", []) if str(m.get("name", "")).startswith("Pick ")]
    steps += [{"command": "marker.add", "params": {
        "at": {"frame": frames(p["start"], state["rate"])},
        "name": f"Pick {p['n']}: {p.get('reason') or p['why']}"}} for p in state["picks"]]
    if steps:
        addon.request("apply", {"label": "Stream Clipper: picks", "steps": steps})
    addon.request("project.save")


SCAN_WINDOW, SCAN_OVERLAP = 240, 30  # seconds of speech per model call, and their overlap


def scan_transcript(state: dict, words: list[dict], cfg: dict, key: str | None) -> list[dict]:
    """Moments the model finds by reading the whole transcript, stretch by
    stretch: {start, end, scan_score, scan_reason, slug}. Each stretch's
    answer is kept in scan.json (next to the project), so a cancelled or
    repeated find goes on where it stopped; another model starts over."""
    path = vod_dir(state["vod"]) / "scan.json"
    cache = {}
    if path.exists():
        cache = json.loads(path.read_text(encoding="utf-8"))
    who = f"{ai.provider(cfg)}:{ai.model(cfg)}"
    if cache.get("model") != who or cache.get("window") != SCAN_WINDOW:
        cache = {"model": who, "window": SCAN_WINDOW, "stretches": {}}
    total = float(state["seconds"])
    found = []
    starts = range(0, int(total), SCAN_WINDOW - SCAN_OVERLAP)
    for i, lo in enumerate(starts):
        hi = min(total, lo + SCAN_WINDOW)
        note(f"Reading the transcript: {hms(lo)} of {hms(total)}", i / max(len(starts), 1))
        lines = edits.lines_of(words, lo, hi)
        if len(lines) < 3:
            continue  # too little speech to hold a moment
        answer = cache["stretches"].get(str(lo))
        if answer is None:
            try:
                answer = ai.scan(cfg, key, state.get("game", ""), edits.numbered(lines, lo),
                                 MIN_SECONDS, MAX_SECONDS)
            except ai.ModelError as e:
                addon.log(f"scan {hms(lo)}: the model failed: {e}")
                continue
            cache["stretches"][str(lo)] = answer
            path.write_text(json.dumps(cache), encoding="utf-8")
        moments = answer.get("moments") if isinstance(answer, dict) else None
        for m in (moments if isinstance(moments, list) else [])[:2]:
            if not isinstance(m, dict):
                continue
            first, last = edits.by_number(lines, m.get("start")), edits.by_number(lines, m.get("end"))
            if not first or not last or last["n"] < first["n"]:
                continue
            start = max(0.0, first["s"] - 0.3)
            end = last["e"] + 0.5
            if end - start < MIN_SECONDS:  # too short: give it a lead-in
                start = max(0.0, end - MIN_SECONDS)
            end = min(end, start + MAX_SECONDS, total)
            try:
                score = float(m.get("score", 0))
            except (TypeError, ValueError):
                score = 0.0
            found.append({"start": round(start, 2), "end": round(end, 2), "scan_score": score,
                          "scan_reason": str(m.get("reason", ""))[:80],
                          "slug": str(m.get("slug", "clip"))[:40]})
    return found


def overlap(a: dict, b: dict) -> float:
    """How much of the shorter of two windows the other covers (0-1)."""
    shared = min(a["end"], b["end"]) - max(a["start"], b["start"])
    return max(shared, 0) / max(min(a["end"] - a["start"], b["end"] - b["start"]), 1)


def merge_candidates(from_signals: list[dict], from_scan: list[dict]) -> list[dict]:
    """One list: the signal windows plus the transcript moments. Where both
    describe the same moment (or two stretches found it twice), it is one
    candidate: the model's edges win and both reasons stay."""
    out = [{"start": c["start"], "end": c["end"], "signal": c["score"], "why": f"signals: {c['why']}",
            "sources": ["signals"], "exact": False} for c in from_signals]
    for m in sorted(from_scan, key=lambda m: m["scan_score"], reverse=True):
        same = next((c for c in out if overlap(c, m) > 0.5), None)
        if same is None:
            out.append({"start": m["start"], "end": m["end"], "signal": 0.0,
                        "why": f"transcript: {m['scan_reason']}", "sources": ["transcript"],
                        "scan_score": m["scan_score"], "slug": m["slug"], "exact": True})
        elif "transcript" not in same["sources"]:
            same.update(start=m["start"], end=m["end"], exact=True,
                        scan_score=m["scan_score"], slug=m["slug"])
            same["sources"].append("transcript")
            same["why"] += f"; transcript: {m['scan_reason']}"
    return sorted(out, key=lambda c: c["start"])


def write_verdicts(state: dict, cands: list[dict], kept: int) -> Path:
    """Every candidate and what became of it: candidates.txt (readable) and
    candidates.json, next to the project."""
    folder = vod_dir(state["vod"])
    (folder / "candidates.json").write_text(json.dumps(cands, indent=1), encoding="utf-8")
    count = {s: sum(s in c["sources"] for c in cands) for s in ("signals", "transcript")}
    lines = [f"VOD {state['vod']}: {len(cands)} candidates ({count['signals']} from chat, loudness, "
             f"viewer clips and markers; {count['transcript']} from reading the transcript; "
             f"some from both). {kept} kept.", ""]
    for c in cands:
        judged = f"model {c['score']}/10: {c.get('reason', '')}" if "score" in c else "not judged"
        lines.append(f"{hms(c['start'])}-{hms(c['end'])}  {c['outcome']:<24} {judged}")
        lines.append(f"    {c['why']}"
                     + (f" (signal {c['signal']})" if c["signal"] else ""))
    path = folder / "candidates.txt"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


@addon.command("stream_clipper.find", "Find highlights…",
               "Step 4: finds moments two ways, from chat, loudness, viewer clips and markers, and "
               "by the model reading the whole transcript; has the model judge each one, marks the "
               "best on the VOD timeline and lists the picks (number, time, length, reason). Every "
               "candidate and its verdict is written to candidates.txt in the VOD folder.", {
    "type": "object", "required": ["vod"], "properties": {
        "vod": VOD_PARAM["properties"]["vod"],
        "max": {"type": "integer", "description": "Most clips to keep (default 12)."}}}, menu=False)
def cmd_find(params, _context):
    with lock:
        state = load(vod_arg(params))
        if not state["done"].get("transcribe"):
            raise RuntimeError("transcribe first: stream_clipper.transcribe")
        cfg = settings()
        keep = int(params.get("max") or MAX_CLIPS)
        folder = vod_dir(state["vod"])
        key = check_model(cfg)
        open_vod(state)
        levels = loudness(state)
        chat = json.loads((folder / "chat.json").read_text(encoding="utf-8"))
        extra = json.loads((folder / "twitch.json").read_text(encoding="utf-8"))
        words = transcript_words(state)
        cands = merge_candidates(
            signals.candidates(state["seconds"], chat, levels, extra["clips"], extra["markers"], keep * 2),
            scan_transcript(state, words, cfg, key))
        addon.log(f"VOD {state['vod']}: {len(cands)} candidates to judge")
        judged = []
        for i, c in enumerate(cands):
            note(f"Judging moment {i + 1} of {len(cands)}", i / max(len(cands), 1))
            if c["exact"]:  # the model chose these edges from the speech already
                start, end = c["start"], c["end"]
            else:
                start, end = signals.snap(c["start"], c["end"], words, MIN_SECONDS, MAX_SECONDS)
            c["start"], c["end"] = round(start, 2), round(end, 2)
            text = " ".join(w["text"] for w in words if start <= w["s"] <= end)
            lines = [f"{m['user']}: {m['text']}" for m in chat if start <= m["t"] <= end + 15]
            try:
                verdict = ai.judge(cfg, key, state.get("game", ""), text, lines[-12:], c["why"])
            except ai.ModelError as e:
                c["outcome"] = "judging failed"
                addon.log(f"judge {hms(start)}: the model failed: {e}")
                continue
            try:
                c["score"] = float(verdict.get("score", 0))
            except (TypeError, ValueError):
                c["score"] = 0.0
            c["reason"] = str(verdict.get("reason", ""))[:80]
            if verdict.get("keep") is False and c["score"] < 5:
                c["outcome"] = "rejected by the model"
                continue
            c.setdefault("slug", str(verdict.get("slug", "clip"))[:40])
            judged.append(c)
        if cands and not judged and all(c["outcome"] == "judging failed" for c in cands):
            raise RuntimeError("the model failed on every moment: see log.txt in the add-on's data folder")
        # The judge's score first; the measured signal and the reader's score break ties.
        judged.sort(key=lambda c: (c["score"], c["signal"], c.get("scan_score", 0)), reverse=True)
        best = judged[:keep]
        for c in judged[keep:]:
            c["outcome"] = f"not in the best {keep}"
        picks = []
        for n, c in enumerate(sorted(best, key=lambda c: c["start"]), 1):
            c["outcome"] = f"kept as pick {n}"
            picks.append({"n": n, "start": c["start"], "end": c["end"], "signal": c["signal"],
                          "why": c["why"], "score": c["score"], "reason": c["reason"],
                          "slug": c["slug"], "sources": c["sources"]})
        log_path = write_verdicts(state, cands, len(picks))
        state["picks"] = picks
        state["done"]["find"] = True
        for later in ("cut", "edit"):
            state["done"].pop(later, None)
        save(state)
        mark_picks(state)
        note(f"Found {len(picks)} clips from {len(cands)} candidates")
        return "\n".join([f"{len(picks)} picks from {len(cands)} candidates (every verdict: {log_path}):"]
                         + picks_lines(state) +
                         ["Drop or adjust with stream_clipper.drop / adjust, then stream_clipper.cut."])


@addon.command("stream_clipper.drop", "Drop clips…",
               "Drops picks by number (they are not cut), or brings them back with restore.", {
    "type": "object", "required": ["vod", "clips"], "properties": {
        "vod": VOD_PARAM["properties"]["vod"],
        "clips": {"type": "array", "items": {"type": "integer"}, "description": "Pick numbers."},
        "restore": {"type": "boolean", "description": "Bring them back instead."}}}, menu=False)
def cmd_drop(params, _context):
    state = load(vod_arg(params))
    wanted = set(params.get("clips") or [])
    for p in state.get("picks", []):
        if p["n"] in wanted:
            p["dropped"] = not params.get("restore")
    save(state)
    left = sum(1 for p in state["picks"] if not p.get("dropped"))
    return f"{left} clips left."


@addon.command("stream_clipper.adjust", "Adjust a clip…",
               "Moves one pick's start or end by some seconds (negative: earlier).", {
    "type": "object", "required": ["vod", "clip"], "properties": {
        "vod": VOD_PARAM["properties"]["vod"],
        "clip": {"type": "integer", "description": "Pick number."},
        "start": {"type": "number", "description": "Seconds to move the start (e.g. -10)."},
        "end": {"type": "number", "description": "Seconds to move the end."}}}, menu=False)
def cmd_adjust(params, _context):
    state = load(vod_arg(params))
    pick = next((p for p in state.get("picks", []) if p["n"] == params.get("clip")), None)
    if pick is None:
        raise RuntimeError(f"no pick {params.get('clip')}")
    pick["start"] = max(0.0, pick["start"] + float(params.get("start") or 0))
    pick["end"] = min(float(state["seconds"]), pick["end"] + float(params.get("end") or 0))
    if pick["end"] - pick["start"] < 3:
        raise RuntimeError("that leaves less than 3 seconds")
    for key in ("wide", "edit"):
        pick.pop(key, None)
    save(state)
    return f"Clip {pick['n']}: {hms(pick['start'])}, {pick['end'] - pick['start']:.0f}s."


@addon.command("stream_clipper.cut", "Cut wide clips…",
               "Step 5: exports each kept pick from the VOD timeline as a wide 16:9 clip in the "
               "VOD's folder. Does `limit` clips per call (default 4) and says how many are left.", {
    "type": "object", "required": ["vod"], "properties": {
        "vod": VOD_PARAM["properties"]["vod"],
        "limit": {"type": "integer", "description": "Clips this call (default 4)."}}}, menu=False)
def cmd_cut(params, _context):
    with lock:
        state = load(vod_arg(params))
        if not state["done"].get("find"):
            raise RuntimeError("find first: stream_clipper.find")
        folder = vod_dir(state["vod"])
        cfg = settings()
        key = check_model(cfg)
        open_vod(state)
        rate = state["rate"]
        words = transcript_words(state)
        todo = [p for p in state["picks"] if not p.get("dropped") and not p.get("wide")]
        limit = int(params.get("limit") or 4)
        for i, p in enumerate(todo[:limit]):
            if not p.get("shaped"):
                note(f"Choosing where clip {p['n']} starts and ends", i / max(min(limit, len(todo)), 1))
                shape_pick(state, p, words, cfg, key)
                save(state)
            note(f"Exporting wide clip {p['n']} ({i + 1} of {min(limit, len(todo))})",
                 i / max(min(limit, len(todo)), 1))
            start, end = max(0.0, p["start"] - PAD), min(float(state["seconds"]), p["end"] + PAD)
            name = clip_name(state, p) + ".mp4"
            addon.request("export", {"path": str(folder / name), "preset": "youtube",
                                     "start": frames(start, rate), "end": frames(end, rate),
                                     "burn_captions": False})
            p["wide"] = name
            save(state)
        left = [p for p in state["picks"] if not p.get("dropped") and not p.get("wide")]
        if not left:
            state["done"]["cut"] = True
            save(state)
        done_count = sum(1 for p in state["picks"] if p.get("wide") and not p.get("dropped"))
        note(f"Wide clips: {done_count} saved")
        return (f"Wide clips {done_count} saved, {len(left)} left."
                + (" Call again." if left else " Next: stream_clipper.edit"))


def decide(pick: dict, text: str) -> None:
    """Records one of the model's editing decisions (shown in the review)."""
    pick.setdefault("decisions", []).append(text)
    addon.log(f"pick {pick['n']}: {text}")


def shape_pick(state: dict, pick: dict, words: list[dict], cfg: dict, key: str | None) -> None:
    """The model picks the first and last line of the clip from the speech
    around it; code turns the lines into times and keeps the length legal."""
    lo = max(0.0, pick["start"] - 20)
    hi = min(float(state["seconds"]), pick["end"] + 20)
    lines = edits.lines_of(words, lo, hi)
    pick.pop("decisions", None)
    pick["shaped"] = True
    if len(lines) < 2:
        decide(pick, "Edges: kept as found (too little speech to choose from)")
        return
    try:
        answer = ai.shape(cfg, key, state.get("game", ""), edits.numbered(lines, lo),
                          pick.get("reason") or pick["why"], MIN_SECONDS, MAX_SECONDS)
    except ai.ModelError as e:
        decide(pick, f"Edges: kept as found (the model failed: {e})")
        return
    first, last = edits.by_number(lines, answer.get("start")), edits.by_number(lines, answer.get("end"))
    if not first or not last or last["n"] < first["n"]:
        decide(pick, f"Edges: kept as found (the model answered lines {answer.get('start')}-{answer.get('end')})")
        return
    start = max(0.0, first["s"] - 0.15)
    end = last["e"] + 0.4
    end = min(max(end, start + MIN_SECONDS), start + MAX_SECONDS, float(state["seconds"]))
    pick["start"], pick["end"] = round(start, 2), round(end, 2)
    decide(pick, f"Starts on \u201c{' '.join(w['text'] for w in first['words'][:6])}\u2026\u201d, "
                 f"ends after \u201c\u2026{' '.join(w['text'] for w in last['words'][-5:])}\u201d "
                 f"({end - start:.0f} s): {str(answer.get('reason', ''))[:90]}")


EMPHASIS = {"r": 255, "g": 212, "b": 0, "a": 255}


def short_clips() -> tuple[dict | None, dict | None]:
    """The gameplay and facecam clips of the open Short (the layout copies
    the placed clip, which is the gameplay, onto the track above for the
    facecam)."""
    clips = [c for t in tracks_of("video") for c in t["clips"] if c.get("media") is not None]
    clips.sort(key=lambda c: c["id"])
    return (clips[0] if clips else None), (clips[1] if len(clips) > 1 else None)


def polish_choices(state: dict, pick: dict, lines: list[dict], cfg: dict, key: str | None) -> dict:
    if not lines:
        return {}
    try:
        return ai.polish(cfg, key, state.get("game", ""), edits.numbered(lines, pick["start"]),
                         pick.get("reason") or pick["why"])
    except ai.ModelError as e:
        decide(pick, f"Emphasis and punch-ins: none (the model failed: {e})")
        return {}


def punch_in(state: dict, pick: dict, lines: list[dict], choices: dict, clip_len: int) -> None:
    """The model's punch-ins as transform keyframes (before dead air is cut:
    the clip still starts at frame 0 and plays the pick from its start)."""
    rate = state["rate"]
    game, cam = short_clips()
    targets = {"gameplay": game, "facecam": cam}
    steps, made = [], []
    for c in (choices.get("punch_ins") or [])[:2]:
        if not isinstance(c, dict):
            continue
        line, clip = edits.by_number(lines, c.get("line")), targets.get(str(c.get("target")))
        if not line or not clip or not clip.get("transform"):
            continue
        zoom = edits.PUNCH_ZOOM.get(str(c.get("strength")), edits.PUNCH_ZOOM["light"])
        start = max(0, frames(line["s"] - pick["start"] - 0.2, rate))
        end = min(clip_len - 1, max(start + frames(1.2, rate), frames(line["e"] - pick["start"] + 0.3, rate)))
        end = min(end, start + frames(4, rate))
        if end - start < frames(0.8, rate) or any(a < end and start < b for a, b, _ in made):
            continue
        base = clip["transform"]
        zoomed = edits.punched(base, zoom, (1920, 1080), (1080, 1920))
        steps += edits.punch_steps(clip["id"], base, zoomed, start, end, frames(edits.RAMP_SECONDS, rate))
        made.append((start, end, c))
        decide(pick, f"Punch-in on the {c.get('target')} ({c.get('strength') or 'light'}) at line "
                     f"{line['n']} \u201c{' '.join(w['text'] for w in line['words'][:6])}\u201d: "
                     f"{str(c.get('reason', ''))[:60]}")
    if steps:
        addon.request("apply", {"label": "Punch-ins (model): " + "; ".join(
            str(c.get("reason", ""))[:40] for _, _, c in made), "steps": steps})


def emphasize(pick: dict, lines: list[dict], choices: dict, base_size: int) -> None:
    """The model's emphasis words: their captions in a bold colour, a
    little bigger. Captions are matched by counting words in order and
    checked by text."""
    order = [w for ln in lines for w in ln["words"]]
    caps = sorted((c for t in tracks_of("caption") for c in t["clips"]), key=lambda c: c["start"])
    spans, at = [], 0
    for c in caps:
        n = len((c.get("text") or "").split())
        spans.append((at, at + n, c))
        at += n
    steps, why = [], []
    for e in (choices.get("emphasis") or [])[:3]:
        if not isinstance(e, dict):
            continue
        line = edits.by_number(lines, e.get("line"))
        word = edits.word_in(line, e.get("word")) if line else None
        if not word:
            continue
        index = next(i for i, w in enumerate(order) if w is word)
        near = sorted(spans, key=lambda s: 0 if s[0] <= index < s[1] else min(abs(s[0] - index), abs(s[1] - 1 - index)))
        cap = next((c for _, _, c in near[:4] if edits.norm(word["text"]) in
                    [edits.norm(t) for t in (c.get("text") or "").split()]), None)
        if not cap or any(st["params"]["clip"] == cap["id"] for st in steps):
            continue
        steps.append({"command": "text.set", "params": {"clip": cap["id"], "style": {
            "color": EMPHASIS, "size": round(base_size * 1.25)}}})
        why.append(str(e.get("reason", ""))[:40])
        decide(pick, f"Emphasis on \u201c{word['text']}\u201d: {str(e.get('reason', ''))[:60]}")
    if steps:
        addon.request("apply", {"label": "Caption emphasis (model): " + "; ".join(why), "steps": steps})


def caption_style() -> dict:
    """Karaoke captions on the seam between camera and gameplay."""
    style = {}
    try:
        for p in addon.query("text.presets", {}) or []:
            if isinstance(p, dict) and p.get("id") == "karaoke" and isinstance(p.get("style"), dict):
                style = dict(p["style"])
    except OlympusError:
        pass
    # The seam is 775 of 1920 px down: 96 thousandths above the centre.
    style.update(anchor="center", offset_y=-96, max_width=900, size=style.get("size") or 62)
    return style


def tracks_of(kind: str) -> list[dict]:
    tl = addon.query("timeline.get", {"view": "json"})
    return [t for t in tl["tracks"] if t["kind"] == kind]


def edit_one(state: dict, pick: dict, cfg: dict, key: str | None, words: list[dict]) -> None:
    """A vertical timeline of the pick, cut straight from the stream's media
    (already transcribed), exported to edits/."""
    folder = vod_dir(state["vod"])
    name = Path(pick["wide"]).stem
    rate = state["rate"]
    old = [t["id"] for t in addon.request("project.info")["timelines"] if t["name"] == name]
    if old:  # made before the pick was adjusted: start it again
        addon.request("timeline.open", {"timeline": state["timeline"]})
        addon.request("apply", {"label": f"Stream Clipper: redo {name}", "steps": [
            {"command": "timeline.delete", "params": {"timeline": t}} for t in old]})
    addon.request("apply", {"label": f"Stream Clipper: {name}", "steps": [
        {"command": "timeline.create", "params": {"name": name, "width": 1080, "height": 1920,
                                                   "rate": rate, "open": True}}]})
    timeline = addon.request("project.info")["timeline"]
    addon.request("apply", {"label": "Place the clip", "steps": [
        {"command": "clip.insert", "params": {
            "track": tracks_of("video")[0]["id"], "media": state["media"],
            "source": {"start": frames(pick["start"], rate), "end": frames(pick["end"], rate)},
            "at": {"frame": 0}}}]})
    clip = tracks_of("video")[0]["clips"][0]["id"]
    addon.request("apply", {"label": "Vertical layout", "steps": [
        {"command": "layout.apply", "params": {"template": cfg.get("layout") or LAYOUT, "clips": [clip]}}]})
    note(f"The model is choosing emphasis and punch-ins for {name}")
    pick["decisions"] = [d for d in pick.get("decisions", []) if not d.startswith(("Punch", "Emphasis"))]
    lines = edits.lines_of(words, pick["start"], pick["end"])
    choices = polish_choices(state, pick, lines, cfg, key)
    punch_in(state, pick, lines, choices, frames(pick["end"] - pick["start"], rate))
    silences = addon.query("audio.find_silences", {"min_length": frames(0.7, rate),
                                                   "padding": frames(0.15, rate)})
    ranges = [{"start": x["start"], "end": x["end"]} for x in silences.get("silences", [])]
    if ranges:
        addon.request("apply", {"label": "Trim dead air", "steps": [
            {"command": "timeline.remove_ranges", "params": {"ranges": ranges}}]})
    addon.request("apply", {"label": "Captions", "steps": [
        {"command": "captions.from_transcript", "params": {"media": state["media"], "max_chars": 20,
                                                          "max_words": 3, "replace": True}}]})
    captions = tracks_of("caption")
    if captions:
        look = caption_style()
        addon.request("apply", {"label": "Caption look", "steps": [
            {"command": "track.set_style", "params": {"track": captions[0]["id"], "style": look,
                                                      "reset_captions": True}}]})
        emphasize(pick, lines, choices, int(look.get("size") or 62))
    if choices and not any(d.startswith(("Punch", "Emphasis")) for d in pick.get("decisions", [])):
        decide(pick, "Emphasis and punch-ins: none (nothing stood out to the model)")
    addon.request("project.save")
    note(f"Exporting {name}")
    addon.request("export", {"path": str(folder / "edits" / f"{name}.mp4"), "preset": "shorts",
                             "burn_captions": True})
    text = " ".join(w["text"] for w in words if pick["start"] <= w["s"] <= pick["end"])
    try:
        meta = ai.write(cfg, key, state.get("game", ""), state.get("channel", ""), text, pick.get("reason", ""))
        tags = " ".join(meta.get("hashtags") or [])
        body = f"{meta.get('title', '')}\n\n{meta.get('description', '')}\n\n{tags}\n"
    except ai.ModelError as e:
        body = f"(The model could not write the text: {e})\n"
    (folder / "edits" / f"{name}.txt").write_text(body, encoding="utf-8")
    pick["edit"] = f"edits/{name}.mp4"
    pick["timeline"] = timeline


@addon.command("stream_clipper.edit", "Edit vertical Shorts…",
               "Step 6: for each wide clip, a 1080x1920 timeline in the VOD's project cut from "
               "the stream, with the facecam layout, dead air trimmed and captions, exported to "
               "the edits folder with the same name, plus a .txt with title, description and "
               "hashtags. Does `limit` per call (default 3).", {
    "type": "object", "required": ["vod"], "properties": {
        "vod": VOD_PARAM["properties"]["vod"],
        "limit": {"type": "integer", "description": "Clips this call (default 3)."}}}, menu=False)
def cmd_edit(params, _context):
    with lock:
        state = load(vod_arg(params))
        if not any(p.get("wide") for p in state.get("picks", [])):
            raise RuntimeError("cut first: stream_clipper.cut")
        cfg = settings()
        key = check_model(cfg)
        open_vod(state)
        words = transcript_words(state)
        todo = [p for p in state["picks"] if p.get("wide") and not p.get("dropped") and not p.get("edit")]
        limit = int(params.get("limit") or 3)
        for i, p in enumerate(todo[:limit]):
            note(f"Editing clip {p['n']} ({i + 1} of {min(limit, len(todo))})", i / max(min(limit, len(todo)), 1))
            edit_one(state, p, cfg, key, words)
            save(state)
        addon.request("timeline.open", {"timeline": state["timeline"]})
        left = [p for p in state["picks"] if p.get("wide") and not p.get("dropped") and not p.get("edit")]
        if not left and state["done"].get("cut"):
            state["done"]["edit"] = True
            save(state)
        made = sum(1 for p in state["picks"] if p.get("edit"))
        note(f"Shorts: {made} exported")
        return (f"Shorts {made} exported to {vod_dir(state['vod']) / 'edits'}, {len(left)} left."
                + (" Call again." if left else " All done."))


STEPS = {"start": cmd_start, "fetch": cmd_fetch, "transcribe": cmd_transcribe, "find": cmd_find,
         "cut": cmd_cut, "edit": cmd_edit}

if __name__ == "__main__":
    addon.run()
