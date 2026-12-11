"""Twitch: VOD facts, audio and video sections, chat replay, viewer clips,
stream markers and the device-code login.

The VOD, its playlist and chat come from Twitch's web API (GraphQL) the
way the Twitch website gets them; this needs no login (ported from
HighlightHunter's twitch_api.py). That API is unofficial: if Twitch
changes it, calls fail with a message saying so. Markers and the clips
list use the official Helix API and need the person's login (device
code: "enter this code at twitch.tv/activate").
"""
from __future__ import annotations

import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

GQL = "https://gql.twitch.tv/gql"
GQL_CLIENT_ID = "kimne78kx3ncx6brgo4mv6wki5h1ko"  # the website's; GQL accepts only it
CHAT_HASH = "b70a3591ff0f4e0313d126c6a1502d79a1c02baebb288227c582044aa76adf6a"
PLAYBACK_TOKEN_HASH = "0828119ded1c13477966434e15800ff57ddacf13ba1911c129dc2200705b0712"
HELIX = "https://api.twitch.tv/helix"
ID = "https://id.twitch.tv/oauth2"
SCOPES = "user:read:broadcast"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"
CHANGED = "Twitch's web API answered unexpectedly (it may have changed): "


class TwitchError(Exception):
    pass


def _http(url, data=None, headers=None, method=None, timeout=30):
    h = {"User-Agent": UA}
    h.update(headers or {})
    body = None
    if data is not None:
        if isinstance(data, (dict, list)) and h.get("Content-Type", "").startswith("application/json"):
            body = json.dumps(data).encode()
        elif isinstance(data, dict):
            body = urllib.parse.urlencode(data).encode()
            h.setdefault("Content-Type", "application/x-www-form-urlencoded")
        else:
            body = data
    req = urllib.request.Request(url, data=body, headers=h, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def _json(url, data=None, headers=None, method=None):
    return json.loads(_http(url, data, headers, method))


def gql(body):
    return _json(GQL, body, {"Client-ID": GQL_CLIENT_ID, "Content-Type": "application/json"})


@dataclass
class Vod:
    id: str
    title: str
    game: str
    login: str
    created_at: str
    seconds: int
    special_id: str
    cdn: str


def latest_vods(login: str, count: int = 5) -> list[dict]:
    q = ('{ user(login: "%s") { videos(first: %d, type: ARCHIVE, sort: TIME) { edges { node '
         '{ id title lengthSeconds createdAt game { name } } } } } }') % (login, count)
    data = gql({"query": q}).get("data") or {}
    user = data.get("user")
    if not user:
        raise TwitchError(f"no Twitch channel named {login}")
    return [e["node"] for e in user["videos"]["edges"]]


def vod(vod_id: str) -> Vod:
    q = ('{ video(id: "%s") { title lengthSeconds createdAt seekPreviewsURL '
         'owner { login } game { name } } }') % vod_id
    v = (gql({"query": q}).get("data") or {}).get("video")
    if not v:
        raise TwitchError(f"VOD {vod_id} not found (deleted, expired or sub-only?)")
    parts = v["seekPreviewsURL"].split("://", 1)[-1].split("/")
    special = parts[parts.index("storyboards") - 1] if "storyboards" in parts else parts[1]
    return Vod(vod_id, v.get("title") or "", (v.get("game") or {}).get("name") or "",
               v["owner"]["login"], v["createdAt"], int(v["lengthSeconds"]), special, parts[0])


def qualities(vod_id: str) -> dict[str, tuple[str, int]]:
    """{group: (playlist url, bandwidth)} from the signed master playlist."""
    raw = gql([{"operationName": "PlaybackAccessToken",
                "variables": {"isLive": False, "login": "", "isVod": True, "vodID": vod_id,
                              "playerType": "site"},
                "extensions": {"persistedQuery": {"version": 1, "sha256Hash": PLAYBACK_TOKEN_HASH}}}])
    try:
        token = raw[0]["data"]["videoPlaybackAccessToken"]
    except (KeyError, IndexError, TypeError):
        raise TwitchError(CHANGED + str(raw)[:300])
    url = (f"https://usher.ttvnw.net/vod/{vod_id}?sig={token['signature']}"
           f"&token={urllib.parse.quote(token['value'], safe='')}&allow_source=true&allow_audio_only=true")
    lines = _http(url).decode().splitlines()
    found = {}
    for i, line in enumerate(lines):
        if line.startswith("#EXT-X-MEDIA") and "TYPE=VIDEO" in line:
            g = re.search(r'GROUP-ID="([^"]+)"', line)
            if not g:
                continue
            bw = 0
            for nxt in lines[i + 1:i + 3]:
                if nxt.startswith("#EXT-X-STREAM-INF"):
                    m = re.search(r"BANDWIDTH=(\d+)", nxt)
                    bw = int(m.group(1)) if m else 0
                elif nxt and not nxt.startswith("#"):
                    found[g.group(1)] = (nxt, bw)
                    break
    if not found:
        raise TwitchError(f"VOD {vod_id} has no playable qualities (sub-only or deleted?)")
    return found


@dataclass
class Segment:
    url: str
    start: float  # seconds into the VOD
    length: float


def segments(playlist_url: str) -> list[Segment]:
    """The playlist's segments with their real start times (#EXTINF)."""
    base = playlist_url.rsplit("/", 1)[0] + "/"
    out, t, length = [], 0.0, None
    for line in _http(playlist_url).decode().splitlines():
        if line.startswith("#EXTINF:"):
            length = float(line[8:].split(",")[0])
        elif line and not line.startswith("#"):
            seg_len = length if length is not None else 10.0
            out.append(Segment(line if line.startswith("http") else base + line, t, seg_len))
            t += seg_len
            length = None
    return out


def _segment(url: str) -> bytes:
    for attempt in range(4):
        try:
            return _http(url, timeout=60)
        except urllib.error.HTTPError as e:
            # Muted parts are listed as "-unmuted" but served as "-muted".
            if e.code == 403 and "-unmuted.ts" in url:
                url = url.replace("-unmuted.ts", "-muted.ts")
                continue
            if attempt == 3:
                raise
        except OSError:
            if attempt == 3:
                raise
        time.sleep(0.5 * (attempt + 1))
    raise TwitchError(f"segment failed: {url}")


def download(segs: list[Segment], out: Path, progress=None, parallel: int = 16) -> None:
    """Writes the segments, in order, to `out` (MPEG-TS)."""
    tmp = out.with_suffix(out.suffix + ".part")
    try:
        with open(tmp, "wb") as f, ThreadPoolExecutor(parallel) as pool:
            for i in range(0, len(segs), parallel):
                for chunk in pool.map(_segment, [s.url for s in segs[i:i + parallel]]):
                    f.write(chunk)
                if progress:
                    progress(min(i + parallel, len(segs)), len(segs))
        tmp.replace(out)
    finally:
        tmp.unlink(missing_ok=True)


def chat(vod_id: str, progress=None) -> list[dict]:
    """Every chat message: {t (seconds), user, text}."""
    out, cursor, pages = [], None, 0
    while True:
        variables = ({"videoID": vod_id, "contentOffsetSeconds": 0} if cursor is None
                     else {"videoID": vod_id, "cursor": cursor})
        raw = gql([{"operationName": "VideoCommentsByOffsetOrCursor", "variables": variables,
                    "extensions": {"persistedQuery": {"version": 1, "sha256Hash": CHAT_HASH}}}])
        try:
            video = raw[0]["data"].get("video")
        except (KeyError, IndexError, TypeError, AttributeError):
            raise TwitchError(CHANGED + str(raw)[:300])
        comments = (video or {}).get("comments")
        if not comments:
            break
        edges = comments["edges"]
        for e in edges:
            n = e["node"]
            out.append({"t": n["contentOffsetSeconds"],
                        "user": (n.get("commenter") or {}).get("displayName", ""),
                        "text": "".join(f.get("text", "") for f in n["message"]["fragments"])})
        pages += 1
        if progress and pages % 20 == 0:
            progress(len(out))
        if not (comments["pageInfo"].get("hasNextPage") and edges):
            break
        cursor = edges[-1].get("cursor")
        if not cursor:
            break
    out.sort(key=lambda m: m["t"])
    return out


# --- login (device code) and Helix ------------------------------------

def device_start(client_id: str) -> dict:
    """{device_code, user_code, verification_uri, expires_in, interval}"""
    return _json(f"{ID}/device", {"client_id": client_id, "scopes": SCOPES})


def device_poll(client_id: str, device_code: str) -> dict | None:
    """The tokens once the person approved; None while pending."""
    try:
        return _json(f"{ID}/token", {
            "client_id": client_id, "scopes": SCOPES, "device_code": device_code,
            "grant_type": "urn:ietf:params:oauth:grant-type:device_code"})
    except urllib.error.HTTPError as e:
        detail = e.read().decode(errors="replace")
        if "authorization_pending" in detail or "slow_down" in detail:
            return None
        raise TwitchError(f"login failed: {detail[:200]}")


class NeedsSecret(TwitchError):
    """The Twitch app is Confidential: renewing a login needs its client secret."""


def refresh(client_id: str, refresh_token: str, client_secret: str | None = None) -> dict:
    form = {"client_id": client_id, "grant_type": "refresh_token", "refresh_token": refresh_token}
    if client_secret:
        form["client_secret"] = client_secret
    try:
        return _json(f"{ID}/token", form)
    except urllib.error.HTTPError as e:
        detail = e.read().decode(errors="replace")[:300]
        if "client secret" in detail.lower():
            # Twitch refused before looking at the token, so it is not spent.
            raise NeedsSecret("your Twitch app is Confidential: paste its client secret "
                              f"(Twitch said {e.code}: {detail})") from e
        raise TwitchError(f"the Twitch login expired; log in again (Twitch said {e.code}: {detail})") from e


def validate(access_token: str) -> dict:
    """{login, user_id, expires_in, ...}"""
    return _json(f"{ID}/validate", headers={"Authorization": f"OAuth {access_token}"})


def helix(client_id: str, access_token: str, path: str, params: dict) -> dict:
    url = f"{HELIX}/{path}?{urllib.parse.urlencode(params)}"
    return _json(url, headers={"Client-Id": client_id, "Authorization": f"Bearer {access_token}"})


def markers(client_id, token, vod_id: str) -> list[dict]:
    """Stream markers of a VOD: {t (seconds), text}."""
    data = helix(client_id, token, "streams/markers", {"video_id": vod_id, "first": 100})
    out = []
    for v in data.get("data", []):
        for video in v.get("videos", []):
            for m in video.get("markers", []):
                out.append({"t": m.get("position_seconds", 0), "text": m.get("description", "")})
    return out


def clips(client_id, token, broadcaster_id: str, vod: Vod) -> list[dict]:
    """Viewer clips made during the VOD that point into it: {t, seconds, views, title}."""
    start = vod.created_at
    end_ts = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(
        time.mktime(time.strptime(start, "%Y-%m-%dT%H:%M:%SZ")) - time.timezone + vod.seconds + 3600))
    out, cursor = [], None
    while True:
        params = {"broadcaster_id": broadcaster_id, "started_at": start, "ended_at": end_ts, "first": 100}
        if cursor:
            params["after"] = cursor
        data = helix(client_id, token, "clips", params)
        for c in data.get("data", []):
            if c.get("video_id") == vod.id and c.get("vod_offset") is not None:
                out.append({"t": c["vod_offset"], "seconds": c.get("duration", 30),
                            "views": c.get("view_count", 0), "title": c.get("title", "")})
        cursor = (data.get("pagination") or {}).get("cursor")
        if not cursor:
            return out
