"""
win_camera.py
=============

Windows replacement for v4l2_camera.py. Same surface the pipeline uses:

    with Camera(device, width, height, pixelformat=...) as cam:
        cam.start()
        frame = cam.read_frame()      # BGR ndarray; TimeoutError / RuntimeError

Capture goes through OpenCV's DirectShow backend. DirectShow is the one that
honours a requested FOURCC (YUY2 vs MJPG) and resolution on most UVC cameras,
and its device order is the order list_devices() reports, so an index picked
in the setup form opens the camera whose name was shown next to it.

A device is identified by a string "N: Friendly name" (or just "N"); only the
leading index matters.
"""

import threading
import time

import cv2

# The constants keep their V4L2 names because they are part of the config
# dict contract (PIXEL_FORMAT) shared with the setup forms.
def _fourcc(a, b, c, d):
    return ord(a) | (ord(b) << 8) | (ord(c) << 16) | (ord(d) << 24)


V4L2_PIX_FMT_YUYV = _fourcc('Y', 'U', 'Y', 'V')
V4L2_PIX_FMT_MJPEG = _fourcc('M', 'J', 'P', 'G')

READ_TIMEOUT_SEC = 2.0   # same budget the V4L2 select() had
MAX_PROBE = 8            # indices probed when DirectShow names are unavailable

# Locked at open, as the V4L2 build did, so the image does not drift while the
# board is being moved. Each entry is (cv2 property, value, label). Exposure
# is left automatic: DirectShow exposure units differ per driver (log2 seconds
# on most UVC cameras), and a wrong fixed value gives a black image. Autofocus
# is the one that matters most for calibration - a lens that refocuses between
# views changes the intrinsics being measured.
CAMERA_CONTROLS = [
    (cv2.CAP_PROP_AUTOFOCUS, 0, "autofocus"),
    (cv2.CAP_PROP_AUTO_WB, 0, "auto white balance"),
    (cv2.CAP_PROP_WB_TEMPERATURE, 4600, "white balance temperature"),
]


def list_devices() -> list[str]:
    """
    "N: name" for every capture device, in DirectShow index order.

    pygrabber reads the names straight from DirectShow. Without it, indices
    are probed by opening them, which is slower and gives no names.
    """
    try:
        from pygrabber.dshow_graph import FilterGraph
        names = FilterGraph().get_input_devices()
        return [f"{i}: {n}" for i, n in enumerate(names)]
    except Exception:
        pass

    found = []
    for i in range(MAX_PROBE):
        cap = cv2.VideoCapture(i, cv2.CAP_DSHOW)
        try:
            if cap.isOpened():
                found.append(f"{i}: Camera {i}")
        finally:
            cap.release()
    return found


def device_index(device) -> int:
    """The leading integer of a device string ("1: USB Cam" -> 1)."""
    s = str(device).strip()
    head = s.split(":", 1)[0].strip()
    try:
        return int(head)
    except ValueError:
        raise ValueError(f"Not a camera index: {device!r} - pick one from the list.")


class Camera:
    def __init__(self, device_path, width, height, pixelformat=V4L2_PIX_FMT_MJPEG):
        self.device_path = device_path
        self.index = device_index(device_path)
        self.width = width
        self.height = height
        self.pixelformat = pixelformat
        self.cap = None

        # A reader thread keeps the newest frame, so read_frame() can time out
        # (VideoCapture.read() has no timeout of its own) and never returns a
        # frame that sat in the driver's queue while the pipeline was busy.
        self._lock = threading.Condition()
        self._frame = None
        self._seq = 0
        self._taken = 0
        self._error = None
        self._thread = None
        self._running = False

    def __enter__(self):
        self.open()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.close()

    def open(self):
        cap = cv2.VideoCapture(self.index, cv2.CAP_DSHOW)
        if not cap.isOpened():
            cap.release()
            raise RuntimeError(f"Could not open camera {self.device_path!r}.")

        # FOURCC before size: some drivers only list the large modes for MJPG.
        cc = "YUY2" if self.pixelformat == V4L2_PIX_FMT_YUYV else "MJPG"
        cap.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*cc))
        cap.set(cv2.CAP_PROP_FRAME_WIDTH, self.width)
        cap.set(cv2.CAP_PROP_FRAME_HEIGHT, self.height)
        cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)

        print(f"\n[\U0001f527] Configuring camera {self.device_path}...")
        for prop, value, label in CAMERA_CONTROLS:
            if not cap.set(prop, value):
                print(f"[!] Camera did not accept '{label}' = {value}; leaving it as is.")

        w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
        h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
        if (w, h) != (self.width, self.height):
            print(f"[!] Asked for {self.width}x{self.height}, the camera gave {w}x{h}.")
        self.width, self.height = w, h
        self.cap = cap
        print(f"✅ Opened {cc} capture ({self.width}x{self.height}).")
        return self

    def start(self):
        if self._running:
            return
        self._running = True
        self._thread = threading.Thread(target=self._reader, name="camera", daemon=True)
        self._thread.start()

    def _reader(self):
        misses = 0
        while self._running:
            ok, frame = self.cap.read()
            if not ok or frame is None:
                misses += 1
                if misses >= 50:
                    with self._lock:
                        self._error = "The camera stopped delivering frames."
                        self._lock.notify_all()
                time.sleep(0.02)
                continue
            misses = 0
            with self._lock:
                self._frame = frame
                self._seq += 1
                self._error = None
                self._lock.notify_all()

    def read_frame(self, timeout_sec=READ_TIMEOUT_SEC):
        deadline = time.monotonic() + timeout_sec
        with self._lock:
            while self._seq == self._taken:
                if self._error:
                    raise RuntimeError(self._error)
                left = deadline - time.monotonic()
                if left <= 0:
                    raise TimeoutError("Timed out waiting for a frame from the camera.")
                self._lock.wait(left)
            self._taken = self._seq
            return self._frame

    def stop(self):
        self._running = False
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None

    def close(self):
        self.stop()
        if self.cap is not None:
            self.cap.release()
            self.cap = None
