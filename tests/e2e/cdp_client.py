# -*- coding: utf-8 -*-
"""Zero-dependency headless Chrome (fallback Edge) CDP WebSocket client.

Uses ``websockets 13.1`` (bundled in ``vendor/python``), sets viewport to 1280x900
via ``Emulation.setDeviceMetricsOverride``, captures ``Runtime.exceptionThrown`` &
``console.error``, dispatches real pointer drag-box events via
``Input.dispatchMouseEvent``, and cleans up via ``taskkill /PID <pid> /T /F``.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import time
import urllib.request
from typing import Any, Dict, List, Optional

from websockets.sync.client import connect as ws_connect

BROWSER_CANDIDATES = (
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
)


def find_browser_exe() -> str:
    for path in BROWSER_CANDIDATES:
        if os.path.isfile(path):
            return path
    raise RuntimeError("Neither Google Chrome nor Microsoft Edge was found on this host")


class CdpPage:
    """Single isolated browser tab controlled over Chrome DevTools Protocol."""

    def __init__(self, browser: "HeadlessBrowser", target_id: str, ws_url: str):
        self.browser = browser
        self.target_id = target_id
        self.ws_url = ws_url
        self._ws = ws_connect(ws_url, max_size=16 * 1024 * 1024)
        self._next_id = 1
        self.exceptions: List[Dict[str, Any]] = []
        self.console_errors: List[str] = []
        self.dialogs: List[str] = []

        self.send("Page.enable")
        self.send("Runtime.enable")
        self.send("DOM.enable")
        self.send(
            "Emulation.setDeviceMetricsOverride",
            {"width": 1280, "height": 900, "deviceScaleFactor": 1, "mobile": False},
        )

    def send(self, method: str, params: Optional[Dict[str, Any]] = None, timeout: float = 15.0) -> Dict[str, Any]:
        cmd_id = self._next_id
        self._next_id += 1
        payload = {"id": cmd_id, "method": method, "params": params or {}}
        self._ws.send(json.dumps(payload))

        deadline = time.monotonic() + timeout
        while True:
            rem = max(0.1, deadline - time.monotonic())
            raw = self._ws.recv(timeout=rem)
            msg = json.loads(raw)
            if "id" in msg and msg["id"] == cmd_id:
                if "error" in msg:
                    raise RuntimeError(f"CDP {method} error: {msg['error']}")
                return msg.get("result") or {}
            self._handle_event(msg)

    def _drain_events(self) -> None:
        while True:
            try:
                raw = self._ws.recv(timeout=0.01)
            except TimeoutError:
                break
            except Exception:
                break
            self._handle_event(json.loads(raw))

    def _handle_event(self, msg: Dict[str, Any]) -> None:
        m = msg.get("method")
        p = msg.get("params") or {}
        if m == "Runtime.exceptionThrown":
            details = p.get("exceptionDetails") or {}
            self.exceptions.append(details)
        elif m == "Runtime.consoleAPICalled":
            if p.get("type") == "error":
                args = [str(a.get("value") or a.get("description") or "") for a in (p.get("args") or [])]
                self.console_errors.append(" ".join(args).strip())
        elif m == "Page.javascriptDialogOpening":
            self.dialogs.append(str(p.get("message") or ""))
            try:
                self._ws.send(
                    json.dumps(
                        {
                            "id": self._next_id,
                            "method": "Page.handleJavaScriptDialog",
                            "params": {"accept": True},
                        }
                    )
                )
                self._next_id += 1
            except Exception:
                pass

    def add_init_script(self, script_source: str) -> str:
        res = self.send("Page.addScriptToEvaluateOnNewDocument", {"source": script_source})
        return str(res.get("identifier") or "")

    def goto(self, url: str, timeout: float = 15.0) -> None:
        self.send("Page.navigate", {"url": url}, timeout=timeout)
        self.wait_for("document.readyState === 'complete'", timeout=timeout)
        self._drain_events()

    def eval(self, expr: str, await_promise: bool = True, timeout: float = 15.0) -> Any:
        res = self.send(
            "Runtime.evaluate",
            {
                "expression": expr,
                "returnByValue": True,
                "awaitPromise": await_promise,
            },
            timeout=timeout,
        )
        self._drain_events()
        if "exceptionDetails" in res:
            self.exceptions.append(res["exceptionDetails"])
            desc = (
                (res["exceptionDetails"].get("exception") or {}).get("description")
                or res["exceptionDetails"].get("text")
                or "JS exception"
            )
            raise RuntimeError(f"JS eval exception: {desc}")
        return (res.get("result") or {}).get("value")

    def wait_for(self, js_predicate: str, timeout: float = 10.0, poll: float = 0.05) -> Any:
        deadline = time.monotonic() + timeout
        last_err = None
        while time.monotonic() < deadline:
            try:
                val = self.eval(f"Boolean({js_predicate})", await_promise=False)
                if val:
                    return True
            except Exception as exc:
                last_err = exc
            time.sleep(poll)
        raise TimeoutError(f"Timed out waiting for JS predicate: {js_predicate!r} (last_err={last_err})")

    def get_rect(self, selector: str) -> Dict[str, float]:
        rect = self.eval(
            f"""(() => {{
                const el = document.querySelector({json.dumps(selector)});
                if (!el) return null;
                const r = el.getBoundingClientRect();
                return {{left: r.left, top: r.top, right: r.right, bottom: r.bottom, width: r.width, height: r.height}};
            }})()""",
            await_promise=False,
        )
        if not rect:
            raise AssertionError(f"Element not found for rect: {selector}")
        return rect

    def click_point(self, x: float, y: float) -> None:
        self.send("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": x, "y": y})
        self.send(
            "Input.dispatchMouseEvent",
            {"type": "mousePressed", "x": x, "y": y, "button": "left", "buttons": 1, "clickCount": 1},
        )
        self.send(
            "Input.dispatchMouseEvent",
            {"type": "mouseReleased", "x": x, "y": y, "button": "left", "buttons": 0, "clickCount": 1},
        )
        self._drain_events()

    def click(self, selector: str) -> None:
        self.eval(
            f"""(() => {{
                const el = document.querySelector({json.dumps(selector)});
                if (el) el.scrollIntoView({{block: 'nearest', inline: 'nearest'}});
            }})()""",
            await_promise=False,
        )
        r = self.get_rect(selector)
        if r["width"] <= 0 or r["height"] <= 0:
            raise AssertionError(f"Element {selector} has zero-area rect: {r}")
        self.click_point(r["left"] + r["width"] / 2.0, r["top"] + r["height"] / 2.0)

    def drag_box(self, x1: float, y1: float, x2: float, y2: float, steps: int = 10) -> None:
        """Dispatch a real CDP mouse drag-box sequence (mousePressed -> mouseMoved*N -> mouseReleased)."""
        self.send("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": x1, "y": y1})
        self.send(
            "Input.dispatchMouseEvent",
            {"type": "mousePressed", "x": x1, "y": y1, "button": "left", "buttons": 1, "clickCount": 1},
        )
        steps = max(2, int(steps))
        for i in range(1, steps + 1):
            xi = x1 + (x2 - x1) * (i / steps)
            yi = y1 + (y2 - y1) * (i / steps)
            self.send(
                "Input.dispatchMouseEvent",
                {"type": "mouseMoved", "x": xi, "y": yi, "button": "left", "buttons": 1},
            )
        self.send(
            "Input.dispatchMouseEvent",
            {"type": "mouseReleased", "x": x2, "y": y2, "button": "left", "buttons": 0, "clickCount": 1},
        )
        self._drain_events()

    def set_input_value(self, selector: str, text: str) -> None:
        ok = self.eval(
            f"""(() => {{
                const el = document.querySelector({json.dumps(selector)});
                if (!el) return false;
                el.focus();
                el.value = {json.dumps(text)};
                el.dispatchEvent(new Event('input', {{bubbles: true}}));
                el.dispatchEvent(new Event('change', {{bubbles: true}}));
                return true;
            }})()""",
            await_promise=False,
        )
        if not ok:
            raise AssertionError(f"Input element not found: {selector}")

    def select_option(self, selector: str, value: str) -> None:
        ok = self.eval(
            f"""(() => {{
                const el = document.querySelector({json.dumps(selector)});
                if (!el) return false;
                el.value = {json.dumps(value)};
                el.dispatchEvent(new Event('change', {{bubbles: true}}));
                return true;
            }})()""",
            await_promise=False,
        )
        if not ok:
            raise AssertionError(f"Select element not found: {selector}")

    def close(self) -> None:
        try:
            self._ws.close()
        except Exception:
            pass
        try:
            req = urllib.request.Request(f"http://127.0.0.1:{self.browser.cdp_port}/json/close/{self.target_id}")
            urllib.request.urlopen(req, timeout=2.0).read()
        except Exception:
            pass


class HeadlessBrowser:
    """Reusable headless Chrome/Edge browser instance managed over CDP."""

    def __init__(self, tmp_parent: Optional[str] = None):
        self.exe = find_browser_exe()
        self.user_data_dir = tempfile.mkdtemp(prefix="wcs-cdp-", dir=tmp_parent)
        self.proc: Optional[subprocess.Popen] = None
        self.cdp_port: int = 0
        self._start()

    def _start(self) -> None:
        cmd = [
            self.exe,
            "--headless=new",
            "--remote-debugging-port=0",
            f"--user-data-dir={self.user_data_dir}",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-extensions",
            "--disable-background-networking",
            "--disable-gpu",
            "about:blank",
        ]
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        self.proc = subprocess.Popen(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=creationflags,
        )
        port_file = os.path.join(self.user_data_dir, "DevToolsActivePort")
        deadline = time.monotonic() + 12.0
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                raise RuntimeError(f"Browser exited prematurely with code {self.proc.returncode}")
            if os.path.isfile(port_file):
                try:
                    with open(port_file, "r", encoding="utf-8") as pf:
                        raw = pf.read().strip().splitlines()
                    if raw and raw[0].isdigit():
                        self.cdp_port = int(raw[0])
                        break
                except OSError:
                    pass
            time.sleep(0.05)
        if not self.cdp_port:
            self.close()
            raise RuntimeError("Timed out waiting for DevToolsActivePort")

        # Wait for HTTP /json/version ready
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{self.cdp_port}/json/version", timeout=1.0) as r:
                    if r.status == 200:
                        return
            except Exception:
                time.sleep(0.05)
        self.close()
        raise RuntimeError("Timed out waiting for CDP HTTP endpoint")

    def new_page(self) -> CdpPage:
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.cdp_port}/json/new?about:blank",
            method="PUT",
        )
        try:
            with urllib.request.urlopen(req, timeout=5.0) as resp:
                info = json.loads(resp.read().decode("utf-8"))
        except Exception:
            # Older Edge fallback using GET
            with urllib.request.urlopen(f"http://127.0.0.1:{self.cdp_port}/json/new?about:blank", timeout=5.0) as resp:
                info = json.loads(resp.read().decode("utf-8"))
        return CdpPage(self, info["id"], info["webSocketDebuggerUrl"])

    def close(self) -> None:
        if self.proc is not None:
            pid = self.proc.pid
            try:
                subprocess.run(
                    ["taskkill", "/PID", str(pid), "/T", "/F"],
                    capture_output=True,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                    timeout=5.0,
                )
            except Exception:
                try:
                    self.proc.kill()
                except Exception:
                    pass
            try:
                self.proc.wait(timeout=3.0)
            except Exception:
                pass
            self.proc = None

        for _ in range(10):
            if not os.path.exists(self.user_data_dir):
                break
            shutil.rmtree(self.user_data_dir, ignore_errors=True)
            if not os.path.exists(self.user_data_dir):
                break
            time.sleep(0.1)

    def __enter__(self) -> "HeadlessBrowser":
        return self

    def __exit__(self, *args) -> None:
        self.close()
