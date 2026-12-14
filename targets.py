"""
targets.py - the calibration boards the tool can detect.

    Checkerboard     inner corners of a plain chessboard (cv2.findChessboardCorners*)
    ArUco board      a grid of ArUco markers (cv2.aruco.GridBoard)
    ChArUco board    a chessboard with ArUco markers in its white squares
    AprilTag board   a grid of AprilTags (a GridBoard with an AprilTag dictionary)

Every board is reduced to the same thing the rest of the pipeline already
works with: an ordered grid of points, `grid` = (cols, rows), row-major with x
running fastest, plus the matching object points in millimetres. A view only
counts when the WHOLE board is detected, so every view has the same points in
the same order, exactly like a checkerboard.

    Checkerboard     grid = inner corners (cols, rows)
    ChArUco          grid = inner chessboard corners (squares_x - 1, squares_y - 1)
    ArUco / AprilTag grid = marker corners (2 * markers_x, 2 * markers_y)

The checkerboard path itself stays in calibration_tool.detect_checkerboard;
this module only handles the marker boards and describes all four.
"""

from __future__ import annotations

import cv2
import numpy as np

CHECKER, ARUCO, CHARUCO, APRILTAG = "Checkerboard", "ArUco board", "ChArUco board", "AprilTag board"
BOARD_TYPES = [CHECKER, ARUCO, CHARUCO, APRILTAG]

ARUCO_DICTS = ["DICT_4X4_50", "DICT_4X4_100", "DICT_4X4_250", "DICT_4X4_1000",
               "DICT_5X5_50", "DICT_5X5_100", "DICT_5X5_250", "DICT_5X5_1000",
               "DICT_6X6_50", "DICT_6X6_100", "DICT_6X6_250", "DICT_6X6_1000",
               "DICT_7X7_50", "DICT_7X7_100", "DICT_7X7_250", "DICT_7X7_1000",
               "DICT_ARUCO_ORIGINAL"]
APRILTAG_DICTS = ["DICT_APRILTAG_36h11", "DICT_APRILTAG_36h10",
                  "DICT_APRILTAG_25h9", "DICT_APRILTAG_16h5"]


def _dictionary(name):
    if not hasattr(cv2.aruco, name):
        raise ValueError(f"Unknown marker dictionary {name}.")
    return cv2.aruco.getPredefinedDictionary(getattr(cv2.aruco, name))


class Target:
    """One board, described in millimetres."""

    def __init__(self, kind=CHECKER, **p):
        self.kind = kind
        self.p = p
        self.board = None
        self.detector = None
        if kind == CHECKER:
            self.grid = (int(p["cols"]), int(p["rows"]))
            sq = float(p["square_mm"])
            self.objp = _mgrid(self.grid, sq)
            self.pitch = sq
        elif kind in (ARUCO, APRILTAG):
            mx, my = int(p["markers_x"]), int(p["markers_y"])
            L, S = float(p["marker_mm"]), float(p["gap_mm"])
            if mx < 1 or my < 1 or mx * my < 2:
                raise ValueError("A marker board needs at least 2 markers.")
            if L <= 0 or S <= 0:
                raise ValueError("Marker size and gap must be greater than 0.")
            d = _dictionary(p["dictionary"])
            if mx * my > len(d.bytesList):
                raise ValueError(f"{p['dictionary']} has only {len(d.bytesList)} markers; "
                                 f"the board needs {mx * my}.")
            self.board = cv2.aruco.GridBoard((mx, my), L, S, d)
            # Two detectors. The live preview runs every frame, so it uses plain
            # sub-pixel refinement (~9 ms at 1600x1200). Views that are kept
            # are measured again with AprilTag-style edge refinement (~0.5 s):
            # on simulated views it halved the reprojection error and kept
            # twice as many views through outlier rejection.
            fast = cv2.aruco.DetectorParameters()
            fast.cornerRefinementMethod = cv2.aruco.CORNER_REFINE_SUBPIX
            precise = cv2.aruco.DetectorParameters()
            precise.cornerRefinementMethod = cv2.aruco.CORNER_REFINE_APRILTAG
            self.detector = cv2.aruco.ArucoDetector(d, precise)
            self.fast_detector = cv2.aruco.ArucoDetector(d, fast)
            self.grid = (2 * mx, 2 * my)
            # Marker k sits at column k % mx, row k // mx; its corners (TL, TR,
            # BR, BL) land on these grid cells.
            self._cells = {}
            for k in range(mx * my):
                cx, cy = 2 * (k % mx), 2 * (k // mx)
                self._cells[k] = [(cx, cy), (cx + 1, cy), (cx + 1, cy + 1), (cx, cy + 1)]
            self.objp = np.zeros((self.grid[0] * self.grid[1], 3), np.float32)
            for k, obj in zip(self.board.getIds().ravel(), self.board.getObjPoints()):
                for (gx, gy), xyz in zip(self._cells[int(k)], np.asarray(obj).reshape(4, 3)):
                    self.objp[gy * self.grid[0] + gx] = (xyz[0], xyz[1], 0.0)
            # One "square" for the planner: the spacing that makes
            # (cols - 1) x pitch the board's real width.
            self.pitch = (mx * L + (mx - 1) * S) / (2 * mx - 1)
            self.marker_bits = int(d.markerSize)
        elif kind == CHARUCO:
            sx, sy = int(p["squares_x"]), int(p["squares_y"])
            sq, mk = float(p["square_mm"]), float(p["marker_mm"])
            if sx < 3 or sy < 3:
                raise ValueError("A ChArUco board needs at least 3 x 3 squares.")
            if not 0 < mk < sq:
                raise ValueError("The marker must be smaller than the square.")
            d = _dictionary(p["dictionary"])
            self.board = cv2.aruco.CharucoBoard((sx, sy), sq, mk, d)
            self.board.setLegacyPattern(bool(p.get("legacy", False)))
            self.detector = cv2.aruco.CharucoDetector(self.board)
            self.grid = (sx - 1, sy - 1)
            self.objp = np.asarray(self.board.getChessboardCorners(), np.float32).reshape(-1, 3)
            self.pitch = sq
        else:
            raise ValueError(f"Unknown board type {kind!r}.")

    # ------------------------------------------------------------- detection
    @property
    def n_points(self):
        return self.grid[0] * self.grid[1]

    def detect(self, gray, precise=True):
        """
        Find the whole board. Returns (ok, corners, reason): corners (N,1,2)
        float32 in grid order, or None with the reason it was not accepted.
        precise=False is the fast live-preview pass (marker boards only).
        """
        if self.kind in (ARUCO, APRILTAG):
            det = self.detector if precise else self.fast_detector
            corners, ids, _rej = det.detectMarkers(gray)
            if ids is None:
                return False, None, "no markers found"
            ids = ids.ravel()
            want = len(self._cells)
            found = {int(i): c for i, c in zip(ids, corners) if 0 <= int(i) < want}
            if len(found) < want:
                return False, None, f"{len(found)} of {want} markers found"
            pts = np.zeros((self.n_points, 1, 2), np.float32)
            for k, c in found.items():
                for (gx, gy), xy in zip(self._cells[k], np.asarray(c).reshape(4, 2)):
                    pts[gy * self.grid[0] + gx, 0] = xy
            return True, pts, self.kind
        if self.kind == CHARUCO:
            ch_corners, ch_ids, _mc, _mi = self.detector.detectBoard(gray)
            if ch_ids is None or len(ch_ids) == 0:
                return False, None, "no ChArUco corners found"
            if len(ch_ids) < self.n_points:
                return False, None, f"{len(ch_ids)} of {self.n_points} corners found"
            order = np.argsort(ch_ids.ravel())
            pts = np.asarray(ch_corners, np.float32).reshape(-1, 1, 2)[order]
            return True, pts, self.kind
        raise RuntimeError("detect() is for marker boards; checkerboards use detect_checkerboard().")

    # ----------------------------------------------------------------- focus
    def focus_edges(self):
        """
        Pairs of grid indices that are real black/white edges, and how far
        across each edge the focus measurement may sample (fraction of its
        length) before it runs into the next feature. None = the checkerboard
        default (every neighbouring pair, the estimator's own width).
        """
        cols = self.grid[0]
        if self.kind in (ARUCO, APRILTAG):
            L, S = float(self.p["marker_mm"]), float(self.p["gap_mm"])
            # Inside: the marker's black border cell; outside: half the gap.
            frac = 0.9 * min(1.0 / (self.marker_bits + 2), 0.5 * S / L)
            edges = []
            for cells in self._cells.values():
                idx = [gy * cols + gx for gx, gy in cells]
                edges += [(idx[0], idx[1], "h"), (idx[1], idx[2], "v"),
                          (idx[3], idx[2], "h"), (idx[0], idx[3], "v")]
            return edges, frac
        if self.kind == CHARUCO:
            sq, mk = float(self.p["square_mm"]), float(self.p["marker_mm"])
            # The marker sits in the white square with a margin of (sq-mk)/2.
            return None, 0.9 * 0.5 * (sq - mk) / sq
        return None, None

    # ------------------------------------------------------------- printing
    def describe(self):
        if self.kind == CHECKER:
            c, r = self.grid
            return f"Checkerboard {c}x{r} inner corners, {self.pitch:g} mm squares"
        if self.kind == CHARUCO:
            p = self.p
            return (f"ChArUco {p['squares_x']}x{p['squares_y']} squares, {float(p['square_mm']):g} mm "
                    f"squares, {float(p['marker_mm']):g} mm markers, {p['dictionary']}")
        p = self.p
        return (f"{self.kind} {p['markers_x']}x{p['markers_y']} markers, {float(p['marker_mm']):g} mm "
                f"markers, {float(p['gap_mm']):g} mm gaps, {p['dictionary']}")

    def size_mm(self):
        """Printed size of the board (without any extra white margin)."""
        if self.kind == CHECKER:
            return (self.grid[0] + 1) * self.pitch, (self.grid[1] + 1) * self.pitch
        if self.kind == CHARUCO:
            return int(self.p["squares_x"]) * float(self.p["square_mm"]), \
                int(self.p["squares_y"]) * float(self.p["square_mm"])
        mx, my = int(self.p["markers_x"]), int(self.p["markers_y"])
        L, S = float(self.p["marker_mm"]), float(self.p["gap_mm"])
        return mx * L + (mx - 1) * S, my * L + (my - 1) * S

    def image(self, px_per_mm=10.0, margin_mm=10.0):
        """A printable picture of the board, at px_per_mm, with a white margin."""
        w_mm, h_mm = self.size_mm()
        m = int(round(margin_mm * px_per_mm))
        w, h = int(round(w_mm * px_per_mm)), int(round(h_mm * px_per_mm))
        if self.kind == CHECKER:
            c, r = self.grid[0] + 1, self.grid[1] + 1
            sq = self.pitch * px_per_mm
            img = np.full((h, w), 255, np.uint8)
            for y in range(r):
                for x in range(c):
                    if (x + y) % 2 == 0:
                        img[int(round(y * sq)):int(round((y + 1) * sq)),
                            int(round(x * sq)):int(round((x + 1) * sq))] = 0
        else:
            img = self.board.generateImage((w, h), marginSize=0, borderBits=1)
        return cv2.copyMakeBorder(img, m, m, m, m, cv2.BORDER_CONSTANT, value=255)


def _mgrid(grid, sq):
    objp = np.zeros((grid[0] * grid[1], 3), np.float32)
    objp[:, :2] = np.mgrid[0:grid[0], 0:grid[1]].T.reshape(-1, 2) * sq
    return objp


def from_config(config):
    """The Target a config describes (BOARD_TYPE plus its board's keys)."""
    kind = config.get("BOARD_TYPE") or CHECKER
    if kind == CHECKER:
        c, r = config["PATTERN_SIZE"]
        return Target(CHECKER, cols=c, rows=r, square_mm=config["SQUARE_SIZE"])
    return Target(kind, **(config.get("BOARD") or {}))


# The board of the session that is running. calibration_tool's detectors and
# object points read it; main() sets it from the config at session start.
_ACTIVE = None


def set_active(target):
    global _ACTIVE
    _ACTIVE = target


def active():
    return _ACTIVE


def marker_board_active():
    return _ACTIVE is not None and _ACTIVE.kind != CHECKER


def save_png(path, img, px_per_mm=10.0):
    """
    Write a PNG that carries its print resolution (pHYs chunk), so printing it
    at 100% / actual size gives the board its real millimetre size.
    """
    import struct
    import zlib
    ok, buf = cv2.imencode(".png", img)
    if not ok:
        raise OSError("could not encode the board image")
    data = buf.tobytes()
    ppm = int(round(px_per_mm * 1000))                       # pixels per metre
    body = b"pHYs" + struct.pack(">IIB", ppm, ppm, 1)
    chunk = struct.pack(">I", 9) + body + struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF)
    end_ihdr = 8 + 4 + 4 + 13 + 4                            # signature + IHDR chunk
    with open(path, "wb") as f:
        f.write(data[:end_ihdr] + chunk + data[end_ihdr:])
