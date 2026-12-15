"""
Quick self-test, run by the GitHub build before anything is packaged.

  1. every module of the tool imports (no display needed)
  2. each board type is rendered, slightly blurred, warped into perspective,
     and must be found whole, with its points in the right order.

Run:  python tools/selftest.py      (exit code 0 = pass)
"""
import os
import sys

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import cv2
import numpy as np

import calibration_tool  # noqa: F401  (import check)
import calib_planner  # noqa: F401
import focus_estimator  # noqa: F401
import setup_forms  # noqa: F401
import targets as T

PX_PER_MM, MARGIN_MM = 4.0, 15.0
BOARDS = [
    T.Target(T.CHECKER, cols=9, rows=6, square_mm=30),
    T.Target(T.ARUCO, markers_x=5, markers_y=7, marker_mm=40, gap_mm=10, dictionary="DICT_6X6_250"),
    T.Target(T.CHARUCO, squares_x=7, squares_y=5, square_mm=40, marker_mm=30, dictionary="DICT_5X5_100"),
    T.Target(T.APRILTAG, markers_x=6, markers_y=8, marker_mm=30, gap_mm=8,
             dictionary="DICT_APRILTAG_36h11"),
]


def check(t):
    img = t.image(px_per_mm=PX_PER_MM, margin_mm=MARGIN_MM).astype(np.float32)
    img = 40 + img * (165 / 255)                       # camera-like contrast
    h, w = img.shape
    src = np.float32([[0, 0], [w, 0], [w, h], [0, h]])
    dst = np.float32([[180, 140], [1380, 100], [1440, 1080], [140, 1110]])
    H = cv2.getPerspectiveTransform(src, dst)
    frame = cv2.warpPerspective(img, H, (1600, 1200), borderValue=150)
    frame = np.clip(cv2.GaussianBlur(frame, (0, 0), 0.8), 0, 255).astype(np.uint8)

    if t.kind == T.CHECKER:
        ok, pts = cv2.findChessboardCornersSB(frame, t.grid)
        why = "" if ok else "checkerboard not found"
    else:
        ok, pts, why = t.detect(frame)
    if not ok:
        return False, why
    pts = pts.reshape(-1, 2)
    want = t.grid[0] * t.grid[1]
    if len(pts) != want:
        return False, f"{len(pts)} of {want} points"
    # checkerboard points start at the first inner corner, one square in from the edge
    origin = MARGIN_MM + (t.pitch if t.kind == T.CHECKER else 0.0)
    expect = cv2.perspectiveTransform(
        ((t.objp[:, :2] + origin) * PX_PER_MM).reshape(-1, 1, 2).astype(np.float32), H).reshape(-1, 2)
    err = np.linalg.norm(pts - expect, axis=1)
    if t.kind == T.CHECKER and err.max() > 3:          # the checker grid may be reported reversed
        err = np.linalg.norm(pts[::-1] - expect, axis=1)
    if err.max() > 3.0:
        return False, f"points out of place (max error {err.max():.1f} px)"
    return True, f"{len(pts)} points, max error {err.max():.2f} px"


failed = 0
for t in BOARDS:
    ok, msg = check(t)
    print(f"{'PASS' if ok else 'FAIL'}  {t.describe():70s} {msg}")
    failed += not ok
print("self-test:", "FAILED" if failed else "passed")
sys.exit(1 if failed else 0)
