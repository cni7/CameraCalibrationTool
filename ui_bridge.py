"""
ui_bridge.py
============

A drop-in replacement for the small slice of OpenCV HighGUI and tkinter that
calibration_tool.py actually uses, drawn by the Qt desktop window
(desktop_app.py).

Replaces
--------
    cv2.imshow(name, frame)              ->  bridge.imshow(name, frame)
    cv2.waitKey(delay)                   ->  bridge.wait_key(delay)
    cv2.namedWindow / destroyWindow      ->  bridge.named_window / destroy_window
    cv2.setMouseCallback(n, cb, param)   ->  bridge.set_mouse_callback(n, cb, param)
    simpledialog.askfloat(...)           ->  bridge.ask_float(title, prompt, ...)
    simpledialog.askstring(...)          ->  bridge.ask_string(title, prompt)
    filedialog.askopenfilename(...)      ->  bridge.ask_open_file(title, start, exts)
    filedialog.askdirectory(...)         ->  bridge.ask_directory(title, start)
    messagebox.showerror / showwarning   ->  bridge.show_message(kind, title, text)
    the tkinter config screens           ->  bridge.ask_form(spec)

Threading model
---------------
The calibration pipeline is a blocking `while True:` loop, so it runs on a
worker thread. The Qt event loop owns the main thread and is the bridge's one
client: it polls snapshot() / read_control() on a timer, and answers through
post_key() / post_mouse() / resolve(). Every method here is safe to call from
either thread.

Frames are latest-only: if the window outruns the pipeline (or the other way
round), old frames are dropped rather than queued. That is the single most
important property for a live camera view -- a queue gives you a growing
latency spiral instead.
"""

from __future__ import annotations

import queue
import threading
import time
import uuid

import cv2
import numpy as np

# Sentinel returned by wait_key() when no key is pending. Matches OpenCV, so
# existing `key = bridge.wait_key(1) & 0xFF` comparisons keep working.
NO_KEY = -1


class _Window:
    """State for one logical 'window' (one video view)."""

    __slots__ = ("name", "frame", "width", "height", "seq", "last_encode")

    def __init__(self, name: str):
        self.name = name
        self.frame: np.ndarray | None = None
        self.width = 0
        self.height = 0
        self.seq = 0
        self.last_encode = 0.0


class UIBridge:
    def __init__(self, max_fps: float = 30.0, max_width: int = 1920,
                 dialog_timeout: float | None = None):
        # --- display -----------------------------------------------------
        self.min_interval = 1.0 / float(max_fps) if max_fps > 0 else 0.0
        self.max_width = int(max_width)
        self._windows: dict[str, _Window] = {}
        self._win_order: list[str] = []
        self._win_lock = threading.Lock()

        # --- input -------------------------------------------------------
        self._keys: queue.Queue[int] = queue.Queue(maxsize=64)
        self._mouse_cbs: dict[str, tuple] = {}     # name -> (callback, param)
        self._mouse_q: queue.Queue = queue.Queue(maxsize=256)

        # --- request/response dialogs ------------------------------------
        self._pending: dict[str, queue.Queue] = {}
        # The payload of every request still waiting for an answer, so the
        # window can re-show a dialog it has not answered yet.
        self._pending_payloads: dict[str, dict] = {}
        self._pending_lock = threading.Lock()
        # None waits for an answer however long it takes: on a desktop the
        # operator is at the screen, and a dialog that silently expired would
        # read to them as the tool cancelling on its own.
        self.dialog_timeout = dialog_timeout

        # --- client plumbing -----------------------------------------------
        # Control messages are a monotonic log, not a queue, so the window can
        # keep a read cursor and never miss a dialog raised between polls.
        self._outbox: list = []
        self._outbox_base = 0                      # count of messages dropped off the front
        self._outbox_cap = 500
        # Called (from any thread) when something new is available, so the
        # window can poll at once instead of waiting for its next tick.
        self.on_change = None
        self._log: list[str] = []
        # Latest UI state snapshot (coverage bars, live pose, per-bin counts),
        # sent as data and drawn by the window's side panels.
        self._state: dict | None = None
        self._state_at = 0.0
        # Finished calibration / validation result, shown as a results panel.
        self._result: dict | None = None
        # While non-None, log lines are also collected here, so the result
        # panel can carry the pipeline's own diagnostics verbatim.
        self._capture: list[str] | None = None
        self._closed = threading.Event()

    # =====================================================================
    # Client side (called by desktop_app.py on the Qt thread)
    # =====================================================================

    def _wake(self) -> None:
        """Tell the window something new is available."""
        cb = self.on_change
        if cb is not None:
            try:
                cb()
            except Exception:
                pass

    def snapshot(self) -> list[tuple[str, int, np.ndarray, int, int]]:
        """(name, seq, bgr, w, h) for every window that has a frame."""
        with self._win_lock:
            return [(n, w.seq, w.frame, w.width, w.height)
                    for n in self._win_order
                    for w in (self._windows[n],)
                    if w.frame is not None]

    def control_cursor(self) -> int:
        """Index a newly attached client should start reading from."""
        with self._win_lock:
            return self._outbox_base + len(self._outbox)

    def read_control(self, cursor: int) -> tuple[list, int]:
        """Return (messages after `cursor`, new cursor)."""
        with self._win_lock:
            start = max(0, cursor - self._outbox_base)
            msgs = self._outbox[start:]
            return msgs, self._outbox_base + len(self._outbox)

    def push_control(self, msg: dict) -> None:
        """Append a control message for the window and wake it."""
        with self._win_lock:
            self._outbox.append(msg)
            overflow = len(self._outbox) - self._outbox_cap
            if overflow > 0:
                del self._outbox[:overflow]
                self._outbox_base += overflow
        self._wake()

    # =====================================================================
    # Display  --  called from the pipeline (worker) thread
    # =====================================================================

    def named_window(self, name: str, flags=None) -> None:
        with self._win_lock:
            if name not in self._windows:
                self._windows[name] = _Window(name)
                self._win_order.append(name)
        self.push_control({"type": "window_open", "name": name})

    def destroy_window(self, name: str) -> None:
        with self._win_lock:
            self._windows.pop(name, None)
            if name in self._win_order:
                self._win_order.remove(name)
        self._mouse_cbs.pop(name, None)
        self.push_control({"type": "window_close", "name": name})

    def destroy_all_windows(self) -> None:
        with self._win_lock:
            names = list(self._win_order)
            self._windows.clear()
            self._win_order.clear()
        self._mouse_cbs.clear()
        for n in names:
            self.push_control({"type": "window_close", "name": n})

    def imshow(self, name: str, frame: np.ndarray) -> None:
        """Publish a copy of `frame` as the latest for `name`."""
        if frame is None or self._closed.is_set():
            return

        now = time.monotonic()
        with self._win_lock:
            win = self._windows.get(name)
            if win is None:
                win = _Window(name)
                self._windows[name] = win
                self._win_order.append(name)
            # Frame pacing: skip the copy entirely if we are ahead of the
            # target rate. Nobody is going to see the frames we would be
            # throwing away.
            if self.min_interval and (now - win.last_encode) < self.min_interval:
                return
            win.last_encode = now

        img = frame
        h, w = img.shape[:2]
        if self.max_width and w > self.max_width:
            scale = self.max_width / float(w)
            img = cv2.resize(img, (self.max_width, max(1, int(round(h * scale)))),
                             interpolation=cv2.INTER_AREA)
        else:
            img = img.copy()          # the pipeline draws on its buffer next frame
        if img.ndim == 2:
            img = cv2.cvtColor(img, cv2.COLOR_GRAY2BGR)

        with self._win_lock:
            win = self._windows.get(name)
            if win is None:
                return
            win.frame = img
            # NOTE: width/height are the *native* frame dimensions, not the
            # displayed ones. Click coordinates are scaled back to these.
            win.width, win.height = w, h
            win.seq += 1
        self._wake()

    # =====================================================================
    # Keyboard  --  cv2.waitKey replacement
    # =====================================================================

    def wait_key(self, delay_ms: int = 1) -> int:
        """
        Return the next pending key, or NO_KEY (-1) if none arrives within
        `delay_ms`. delay_ms <= 0 blocks indefinitely, as cv2.waitKey does.

        Like the real cv2.waitKey, this is also where the event queue gets
        pumped: queued mouse clicks are dispatched here, on the *pipeline*
        thread. That matters. Running them on the Qt thread instead would
        (a) let a blocking callback -- one that pops a dialog -- deadlock the
        window that has to draw that dialog, and (b) mutate collector state
        underneath a frame that is mid-render.
        """
        self.pump_events()
        timeout = None if delay_ms is None or delay_ms <= 0 else delay_ms / 1000.0
        try:
            return self._keys.get(timeout=timeout)
        except queue.Empty:
            return NO_KEY

    def drain_input(self) -> int:
        """
        Discard queued keys and mouse clicks, and report how many.

        Input is queued by the window and read by whichever pipeline loop is
        running at the time. A screen that has just taken over must not act on
        something aimed at the screen before it: a stray Escape left over from
        a configuration dialog should not be read as "abandon this check". A
        loop calls this when it takes the display.
        """
        dropped = 0
        for q in (self._keys, self._mouse_q):
            while True:
                try:
                    q.get_nowait()
                except queue.Empty:
                    break
                dropped += 1
        return dropped

    def pump_events(self) -> None:
        """Dispatch every queued mouse event on the calling thread."""
        while True:
            try:
                name, u, v, event = self._mouse_q.get_nowait()
            except queue.Empty:
                return
            self._dispatch_mouse(name, u, v, event)

    def post_key(self, code: int) -> None:
        try:
            self._keys.put_nowait(int(code))
        except queue.Full:
            pass

    # =====================================================================
    # Mouse  --  cv2.setMouseCallback replacement
    # =====================================================================

    def set_mouse_callback(self, name: str, callback, param=None) -> None:
        self._mouse_cbs[name] = (callback, param)

    def post_mouse(self, name: str, u: float, v: float, event: int) -> None:
        """Queue a click from the Qt thread. Dispatched later by pump_events()."""
        try:
            self._mouse_q.put_nowait((name, u, v, event))
        except queue.Full:
            pass

    def _dispatch_mouse(self, name: str, u: float, v: float, event: int) -> None:
        """
        `u`/`v` are NORMALISED (0..1) coordinates from the video widget -- the
        frame is almost never displayed at native size, so sending raw pixels
        would put every click in the wrong place. We scale them back to native
        frame coordinates here, which is what draw_ui() laid the button
        rectangles out in.
        """
        entry = self._mouse_cbs.get(name)
        if entry is None:
            return
        with self._win_lock:
            win = self._windows.get(name)
            if win is None or not win.width:
                return
            w, h = win.width, win.height
        x = int(round(max(0.0, min(1.0, u)) * (w - 1)))
        y = int(round(max(0.0, min(1.0, v)) * (h - 1)))
        callback, param = entry
        try:
            callback(event, x, y, 0, param)
        except Exception as e:                       # never kill the pipeline
            self.log(f"[mouse callback error] {e}")

    # =====================================================================
    # Dialogs  --  blocking request/response with the window
    # =====================================================================

    def _ask(self, payload: dict, timeout: float | None = None):
        """Send a dialog request and block this thread until the window answers."""
        rid = uuid.uuid4().hex
        reply: queue.Queue = queue.Queue(maxsize=1)
        payload = dict(payload, id=rid)
        with self._pending_lock:
            self._pending[rid] = reply
            self._pending_payloads[rid] = payload
        self.push_control(payload)
        budget = self.dialog_timeout if timeout is None else timeout
        try:
            left = None if budget is None else float(budget)
            while True:
                try:
                    return reply.get(timeout=1.0)
                except queue.Empty:
                    pass
                if self._closed.is_set():
                    return None                      # shutting down
                if left is not None:
                    left -= 1.0
                    if left <= 0.0:
                        return None                  # asked, and ignored
        finally:
            with self._pending_lock:
                self._pending.pop(rid, None)
                self._pending_payloads.pop(rid, None)

    def pending_requests(self) -> list[dict]:
        """Unanswered dialog/form requests."""
        with self._pending_lock:
            return list(self._pending_payloads.values())

    def resolve(self, rid: str, value) -> None:
        """Called by the window when the operator answers a dialog."""
        with self._pending_lock:
            q = self._pending.get(rid)
        if q is not None:
            try:
                q.put_nowait(value)
            except queue.Full:
                pass

    def ask_float(self, title: str, prompt: str,
                  minvalue: float | None = None, maxvalue: float | None = None,
                  initial: float | None = None) -> float | None:
        v = self._ask({"type": "dialog", "kind": "float", "title": title,
                       "prompt": prompt, "min": minvalue, "max": maxvalue,
                       "initial": initial})
        if v is None:
            return None
        try:
            return float(v)
        except (TypeError, ValueError):
            return None

    def ask_string(self, title: str, prompt: str, initial: str = "") -> str | None:
        v = self._ask({"type": "dialog", "kind": "string", "title": title,
                       "prompt": prompt, "initial": initial})
        return None if v is None else str(v)

    def ask_yes_no(self, title: str, prompt: str) -> bool:
        return bool(self._ask({"type": "dialog", "kind": "confirm",
                               "title": title, "prompt": prompt}))

    @staticmethod
    def _exts_from_filetypes(filetypes) -> list[str]:
        """
        Convert tkinter's filetypes= into a plain extension list.

        Accepts both shapes tkinter allows:
            [("Calibration YAML", ("*.yaml", "*.yml")), ("All files", "*")]
            [("Images", "*.png *.jpg *.jpeg")]
        Returns [] if any entry is the catch-all "*", which means "show all".
        """
        out: list[str] = []
        for entry in (filetypes or []):
            patterns = entry[1] if isinstance(entry, (tuple, list)) and len(entry) > 1 else entry
            if isinstance(patterns, str):
                patterns = patterns.split()
            for p in patterns:
                p = str(p).strip()
                if p in ("*", "*.*", ""):
                    return []                     # a catch-all defeats filtering
                if p.startswith("*"):
                    p = p[1:]
                if p and not p.startswith("."):
                    p = "." + p
                if p and p.lower() not in (x.lower() for x in out):
                    out.append(p.lower())
        return out

    def ask_open_file(self, title: str = "Select a file", start: str | None = None,
                      extensions: list[str] | None = None,
                      initialdir: str | None = None, filetypes=None,
                      **_ignored) -> str | None:
        """
        tkinter-compatible on purpose: `initialdir=` and `filetypes=` are
        accepted as aliases so filedialog.askopenfilename() call sites can be
        swapped mechanically, with no edits to their arguments.
        """
        if extensions is None and filetypes is not None:
            extensions = self._exts_from_filetypes(filetypes)
        v = self._ask({"type": "dialog", "kind": "openfile", "title": title,
                       "start": start or initialdir or "",
                       "extensions": extensions or []})
        return None if not v else str(v)

    def ask_directory(self, title: str = "Select a folder", start: str | None = None,
                      initialdir: str | None = None, mustexist=None,
                      **_ignored) -> str | None:
        v = self._ask({"type": "dialog", "kind": "directory", "title": title,
                       "start": start or initialdir or ""})
        return None if not v else str(v)

    def show_message(self, kind: str, title: str, text: str) -> None:
        """kind: 'info' | 'warning' | 'error'. Non-blocking by design."""
        self.push_control({"type": "toast", "kind": kind, "title": title, "text": text})

    def log(self, text: str) -> None:
        """Mirror a console line into the window's console."""
        line = str(text).rstrip()
        with self._win_lock:
            self._log.append(line)
            del self._log[:-400]
            if self._capture is not None:
                self._capture.append(line)
        self.push_control({"type": "log", "text": line})

    def publish_state(self, state: dict, min_interval: float = 0.2) -> None:
        """
        Push a UI state snapshot to the window.

        Deduplicated and paced: an unchanged state is resent at most once a
        second, and a changed one no more often than min_interval. Without
        this the pipeline would emit a control message per frame and the
        window would spend more time redrawing panels than pictures.
        """
        now = time.monotonic()
        changed = state != self._state
        if not changed and (now - self._state_at) < 1.0:
            return
        if (now - self._state_at) < min_interval:
            return
        with self._win_lock:
            self._state = state
            self._state_at = now
        self.push_control({"type": "state", "state": state})

    def begin_capture(self) -> None:
        """
        Start collecting log lines for the next result panel.

        Turns on stdout mirroring first (it is idempotent): capture works by
        teeing print(), so without it the panel's report would be silently
        empty whenever the pipeline was started by something other than
        desktop_app.real_pipeline().
        """
        self.mirror_stdout()          # outside the lock: log() takes it too
        with self._win_lock:
            self._capture = []

    def end_capture(self) -> list[str]:
        """Stop collecting and return what was printed."""
        with self._win_lock:
            out = self._capture or []
            self._capture = None
            return list(out)

    def ask_home(self) -> bool:
        """
        Block until the operator decides what to do with a finished session.

        True starts another session, False shuts the tool down. It re-asks
        rather than timing out: a session that finished while nobody was
        watching must still be waiting when they come back.
        """
        while not self._closed.is_set():
            v = self._ask({"type": "await_next"}, timeout=3600)
            if v is not None:
                return str(v) == "home"
        return False

    def publish_result(self, result: dict | None) -> None:
        """Show (or, with None, dismiss) the finished-calibration panel."""
        with self._win_lock:
            self._result = result
        self.push_control({"type": "result", "result": result})

    def last_result(self) -> dict | None:
        with self._win_lock:
            return self._result

    def last_state(self) -> dict | None:
        """The most recent snapshot."""
        with self._win_lock:
            return self._state

    def log_backlog(self) -> list[str]:
        """Recent log lines."""
        with self._win_lock:
            return list(self._log)

    def mirror_stdout(self) -> None:
        """
        Tee sys.stdout/sys.stderr into the window's console.

        calibration_tool.py reports everything through print() -- RMS per pass,
        outlier counts, validation verdicts. A double-clicked .exe has no
        terminal, so send it to the window too rather than editing several
        hundred print() calls.
        """
        import sys

        bridge_self = self

        class _Tee:
            # Checked by attribute, not isinstance: this class is redefined
            # on every call, so isinstance never matched and each call (one
            # per result panel) wrapped stdout again - every line doubled.
            bridge_tee = True

            def __init__(self, stream):
                self._stream = stream
                self._buf = ""

            def write(self, text):
                if self._stream is not None:          # None in a windowed .exe
                    try:
                        self._stream.write(text)
                    except Exception:
                        pass
                self._buf += text
                while "\n" in self._buf:
                    line, self._buf = self._buf.split("\n", 1)
                    if line.strip():
                        bridge_self.log(line)
                return len(text)

            def flush(self):
                if self._stream is not None:
                    try:
                        self._stream.flush()
                    except Exception:
                        pass

            def isatty(self):
                return False

        if not getattr(sys.stdout, "bridge_tee", False):
            sys.stdout = _Tee(sys.stdout)
        if not getattr(sys.stderr, "bridge_tee", False):
            sys.stderr = _Tee(sys.stderr)

    # =====================================================================
    # Forms  --  replacement for the tkinter config screens
    # =====================================================================

    def ask_form(self, spec: dict) -> dict | None:
        """
        Render a form in the window and block until submitted or cancelled.

        spec = {
          "title":    "Calibration Setup",
          "subtitle": "optional line under the title",
          "fields": [
            {"key":"device","label":"Camera","type":"text","default":"0"},
            {"key":"w","label":"Width","type":"int","default":1600,"min":1},
            {"key":"fmt","label":"Pixel Format","type":"choice",
             "options":["YUYV","MJPEG"],"default":"YUYV"},
            {"key":"yaml","label":"Calibration YAML","type":"file",
             "extensions":[".yaml",".yml"]},
            {"key":"folder","label":"Image Folder","type":"folder"},
            {"key":"grid","label":"Draw reference grid","type":"bool","default":True},
          ],
          "submit": "Start",            # optional button label
          "cancel": "Back",             # optional; omit to hide
        }

        Returns a dict of {key: value}, or None if cancelled.
        """
        v = self._ask({"type": "form", **spec})
        return v if isinstance(v, dict) else None

    def choose(self, title: str, subtitle: str, options: list[dict],
               cancel: str | None = None) -> str | None:
        """
        A big-button chooser -- the equivalent of create_tool_selection_screen().
        options = [{"key":"calibrate","label":"Camera Calibration Tool",
                    "description":"...","color":"#4CAF50"}, ...]

        `cancel` adds a back/dismiss button and makes the chooser return None
        when it is pressed. Without it a chooser is a dead end: ask_form() has
        always had a cancel, so a form screen could be backed out of while a
        chooser screen could not, which is why the streamer setup had a back
        button and the calibration mode picker did not.
        """
        payload = {"type": "choose", "title": title,
                   "subtitle": subtitle, "options": options}
        if cancel:
            payload["cancel"] = cancel
        v = self._ask(payload)
        return None if v is None else str(v)

    # =====================================================================

    def close(self) -> None:
        self._closed.set()
        self.push_control({"type": "session_end"})


# A module-level default, so `from ui_bridge import bridge` works everywhere.
bridge = UIBridge()
