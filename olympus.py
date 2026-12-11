"""A small helper for Olympus add-ons in Python: it speaks the JSON-lines
protocol (docs/ADDONS.md) so an add-on only writes functions.

    addon = Addon()

    @addon.command("my_addon.hello", "Say hello", "Shows a message.")
    def hello(params, context):
        return "Hello"            # a message, or {"steps": [...]}

    addon.run()

Inside a command (or a panel action, or a thread of your own) call
`addon.request(method, params)` for any window operation (`export`,
`media.import`, `panel.set`...) or `addon.query(name, params)`; each
returns when Olympus answers, i.e. when the work is done. Commands run on
their own threads, so stdin keeps being read (panel clicks, answers).
"""
from __future__ import annotations

import datetime
import json
import sys
from pathlib import Path
import threading
import traceback
from typing import Any, Callable

# Windows pipes default to the ANSI code page; the protocol is UTF-8.
sys.stdin.reconfigure(encoding="utf-8")
sys.stdout.reconfigure(encoding="utf-8")
sys.stderr.reconfigure(encoding="utf-8")


class OlympusError(Exception):
    """Olympus refused a request; the message says why."""


class Addon:
    def __init__(self) -> None:
        self.hello: dict[str, Any] = {}
        self._commands: dict[str, tuple[dict, Callable]] = {}
        self._queries: dict[str, tuple[dict, Callable]] = {}
        self._actions: dict[str, Callable] = {}
        self._change: Callable | None = None
        self._out = threading.Lock()
        self._lock = threading.Lock()
        self._next = 0
        self._waiting: dict[int, dict] = {}
        self.cancelled = threading.Event()
        self.on_ready: Callable[[], None] | None = None

    # --- declaring -----------------------------------------------------
    def _spec(self, name, label, summary, params, menu=True):
        spec = {"name": name, "label": label, "summary": summary, "menu": menu}
        if params is not None:
            spec["params"] = params
        return spec

    def command(self, name: str, label: str, summary: str, params: dict | None = None,
                menu: bool = True):
        """`menu=False`: for models only (people use the panel)."""
        def register(fn):
            self._commands[name] = (self._spec(name, label, summary, params, menu), fn)
            return fn
        return register

    def query_handler(self, name: str, label: str, summary: str, params: dict | None = None,
                menu: bool = True):
        """`menu=False`: for models only (people use the panel)."""
        def register(fn):
            self._queries[name] = (self._spec(name, label, summary, params, menu), fn)
            return fn
        return register

    def action(self, name: str):
        """A panel button's `action`; the function gets the button's value."""
        def register(fn):
            self._actions[name] = fn
            return fn
        return register

    def change(self, fn):
        """Handles a panel field's change: fn(key, value)."""
        self._change = fn
        return fn

    # --- talking to Olympus --------------------------------------------
    def send(self, message: dict) -> None:
        line = json.dumps(message, ensure_ascii=False)
        with self._out:
            sys.stdout.write(line + "\n")
            sys.stdout.flush()

    def request(self, method: str, params: dict | None = None) -> Any:
        with self._lock:
            self._next += 1
            rid = self._next
            slot = {"done": threading.Event()}
            self._waiting[rid] = slot
        self.send({"id": rid, "method": method, "params": params or {}})
        slot["done"].wait()
        if "error" in slot:
            raise OlympusError(slot["error"])
        return slot.get("result")

    def query(self, name: str, params: dict | None = None) -> Any:
        return self.request("query", {"name": name, "params": params or {}})

    def progress(self, message: str) -> None:
        self.send({"method": "progress", "params": {"message": message}})

    def log(self, message: str) -> None:
        """To Olympus (stderr) and to log.txt in the add-on's data folder
        (kept to about 1 MB), so a failure can be read afterwards."""
        print(message, file=sys.stderr, flush=True)
        folder = self.hello.get("data_dir")
        if not folder:
            return
        try:
            path = Path(folder) / "log.txt"
            if path.exists() and path.stat().st_size > 1_000_000:
                path.replace(path.with_suffix(".old.txt"))
            stamp = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            with open(path, "a", encoding="utf-8") as f:
                f.write(f"{stamp} {message}\n")
        except OSError:
            pass

    # --- the loop --------------------------------------------------------
    def _answer(self, rid, fn, *args) -> None:
        try:
            result = fn(*args)
            if isinstance(result, str):
                result = {"message": result}
            elif result is None:
                result = {"message": "Done"}
            self.send({"id": rid, "result": result})
        except Exception as e:  # reported to the person or model
            self.log(traceback.format_exc())
            self.send({"id": rid, "error": {"message": str(e) or type(e).__name__}})

    def _background(self, fn, *args) -> None:
        threading.Thread(target=fn, args=args, daemon=True).start()

    def _quietly(self, fn, *args) -> None:
        try:
            fn(*args)
        except Exception:
            self.log(traceback.format_exc())

    def run(self) -> None:
        for line in sys.stdin:
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            method, rid = msg.get("method"), msg.get("id")
            params = msg.get("params") or {}
            if method is None:  # an answer to one of our requests
                with self._lock:
                    slot = self._waiting.pop(rid, None)
                if slot is not None:
                    if msg.get("error"):
                        slot["error"] = msg["error"].get("message", "failed")
                    else:
                        slot["result"] = msg.get("result")
                    slot["done"].set()
            elif method == "hello":
                self.hello = params
                self.send({"id": rid, "result": {
                    "commands": [spec for spec, _ in self._commands.values()],
                    "queries": [spec for spec, _ in self._queries.values()],
                }})
                if self.on_ready:
                    self._background(self._quietly, self.on_ready)
            elif method == "run":
                entry = self._commands.get(params.get("command"))
                if entry is None:
                    self.send({"id": rid, "error": {"message": "unknown command"}})
                else:
                    self.cancelled.clear()
                    self._background(self._answer, rid, entry[1],
                                     params.get("params") or {}, params.get("context") or {})
            elif method == "query":
                entry = self._queries.get(params.get("name"))
                if entry is None:
                    self.send({"id": rid, "error": {"message": "unknown query"}})
                else:
                    self._background(self._answer, rid, entry[1], params.get("params") or {})
            elif method == "panel.action":
                fn = self._actions.get(params.get("action"))
                if fn is not None:
                    self._background(self._quietly, fn, params.get("value"))
            elif method == "panel.change":
                if self._change is not None:
                    self._background(self._quietly, self._change, params.get("key"), params.get("value"))
            elif method == "cancel":
                self.cancelled.set()
            elif rid is not None:
                self.send({"id": rid, "error": {"message": f"no method {method}"}})
