"""
setup_forms.py
==============

The setup screens that replace CalibrationGUI / run_gui() in calibration_tool.py.

It describes each screen as a form spec, which the desktop window renders
(desktop_app.py, through ui_bridge), and returns the
*same config dict*, with the same keys, defaults and validation rules -- so
nothing downstream in calibration_tool.py has to know the UI changed.

    from setup_forms import run_gui      # instead of the tkinter run_gui()
    config = run_gui()

Screens
    tool selection  ->  calibrate | stream
    calibrate       ->  live | upload
    live            ->  camera settings + advanced settings
    upload          ->  folder + board + FOV
    stream          ->  device + YAML + resolution + model
"""

from __future__ import annotations

import math
import os

from ui_bridge import bridge
import targets


# =========================================================================
# Device helpers
# =========================================================================

def _list_video_devices(fallback: str = "0: Default camera") -> list[str]:
    """
    "N: name" for every capture device Windows reports, in DirectShow order.

    Rescanned on every form build, so a camera plugged in while the setup
    screen is open shows up after "Rescan devices". If none are found, the
    fallback is returned as the only option so the form never shows an empty
    dropdown.
    """
    try:
        from win_camera import list_devices
        devices = list_devices()
    except Exception:
        devices = []
    return devices if devices else [fallback]

# Imported lazily inside the functions that need them so this module can be
# read (and unit-tested) without a camera stack present.
# from calibration_tool import (load_camera_params, scale_intrinsics,
#                               find_calibration_yamls, DEFAULT_HFOV, DEFAULT_VFOV)


# =========================================================================
# Field tables -- lifted verbatim from create_config_screen() so the defaults
# and help text stay in one place and keep matching the tkinter build.
# =========================================================================

ADV_FIELDS = [
    ("max_passes",     "Max Passes",     "int",   20,     "Maximum number of iterative calibration passes."),
    ("converge_delta", "Converge Delta", "float", 0.0001, "Minimum RMS improvement to continue iterating."),
    ("ol_start",       "OL Start",       "float", 2.5,    "Initial outlier-rejection multiplier (x median error)."),
    ("ol_step",        "OL Step",        "float", 0.2,    "Amount to decrease the outlier multiplier each pass."),
    ("ol_min",         "OL Min",         "float", 1.2,    "Minimum allowed outlier-rejection multiplier."),
    ("min_inliers",    "Min Inliers",    "int",   10,     "Outlier rejection will never cut the set below this many images."),
]

COV_FIELDS = [
    ("tilt_target",    "Tilt Target °",  "float", 25.0, "Pitch/Yaw bars fill when the board has been tilted this far in BOTH directions."),
    ("dist_ratio",     "Distance Ratio", "float", 2.0,  "Dist bar fills when farthest / nearest board distance reaches this ratio."),
    ("grid_cols",      "Grid Cols",      "int",   4,    "Image is split into Cols x Rows cells; every cell must contain corners."),
    ("grid_rows",      "Grid Rows",      "int",   3,    ""),
    ("views_per_bin",  "Views / Bin",    "int",   3,    "Views needed in EVERY tilt and distance bin before those bars fill."),
    ("tilt_bins",      "Tilt Bins",      "int",   4,    "Pitch/Yaw range is split into this many bins across -Target..+Target."),
    ("dist_bins",      "Dist Bins",      "int",   3,    "Distance range is split into this many log-spaced bins."),
    ("grid_min_views", "Grid Min Views", "int",   2,    "Distinct views that must cover each image cell before it counts as covered."),
    ("edge_target",    "Edge Target px", "float", 40.0, "Edge bar: a border counts as reached once a corner lands within this many pixels of it. The distortion model extrapolates - badly - wherever no corner ever went."),
    # --- focus fields ---
    # --- focus gate fields ---
    ("focus_gate",     "Focus Check Required", "bool", True, "Capture will not start until a focus measurement passes. Everything a calibration reports comes from corner positions, and a soft lens moves them without the RMS ever looking wrong."),
    ("focus_gate_merit", "Focus Pass Merit", "float", 60.0, "Minimum focus merit to proceed. 60 is the ACCEPTABLE/SOFT boundary (sigma 1.16 px on the default scale); 85 demands SHARP (sigma 0.81 px). Raise it for a bench camera, lower it only if the lens genuinely cannot reach it."),
    ("focus_sharp",    "Focus Sharp \u03c3 px", "float", 0.60, "FOCUS button: LSF sigma that scores 100. A pixel aperture alone is 0.29 px, so nothing real goes below that; 0.5-0.8 px is a well-focused lens."),
    ("focus_soft",     "Focus Soft \u03c3 px",  "float", 2.00, "FOCUS button: LSF sigma that scores 0. Between the two the merit is linear."),
    ("novelty",        "Novelty Min",    "float", 0.35, "Min L1 distance in [x, y, size, pitch, yaw] from every stored view to capture a new one."),
    ("max_images",     "Max Images",     "int",   80,   "Past this count, only views that raise a coverage bar are captured."),
    ("max_motion",     "Max Motion px",  "float", 6.0,  "Frames are skipped while corners move more than this between detections."),
]

VAL_FIELDS = [
    ("tol_focal",  "FOV Tol %",     "float", 10.0, "Max % deviation between the FOV your calibration describes and the Lens FOV entered."),
    ("tol_center", "Center Tol px", "float", 90.0, "Max pixel deviation of calibrated cx/cy from image centre."),
    ("tol_angle",  "Angle Tol °",   "float", 5.0,  "Max deviation from 90° for undistorted checkerboard square corners."),
]

MODELS = ["fisheye", "pinhole", "pinhole_rational"]
FORMATS = ["YUYV (Flicker-Free)", "MJPEG"]


def _fields(table):
    return [{"key": k, "label": lbl, "type": t, "default": d, "hint": h or None}
            for k, lbl, t, d, h in table]


def _with_values(fields, values):
    """
    Re-seed a field list with what the operator last submitted.

    Without this, one bad value in a 33-field form would throw away everything
    else they typed -- the tkinter widgets kept their contents across a failed
    submit, and so should this.
    """
    if not values:
        return fields
    return [f if values.get(f["key"]) is None else {**f, "default": values[f["key"]]}
            for f in fields]


def _err(e) -> None:
    bridge.show_message("error", "Invalid Input", str(e))


def validate_focus_settings(sharp, soft, merit) -> None:
    """Raise ValueError naming the field if the focus scale or gate is unusable."""
    if not (0 < sharp < soft):
        raise ValueError("Focus Sharp \u03c3 must be above 0 and below Focus Soft \u03c3.")
    if not (1 <= merit <= 100):
        raise ValueError("Focus Pass Merit must be between 1 and 100.")



# =========================================================================
# Coverage presets
# =========================================================================
# Each entry sets ONLY coverage constraints - what the operator must show the
# camera before CALIB unlocks. Solver settings and the pass/fail tolerances
# are never touched by a preset; relaxing those would weaken the check rather
# than improve the data.
#
# "views" is the floor on captured views; "points" is a floor on total corner
# observations, which is what actually constrains the intrinsics. A small
# board hands over far fewer corners per view - 24 from a 6x4 against 121
# from an 11x11 - so the view count rises to compensate.
PRESET_PROMPT = "Apply a preset\u2026"

PRESETS = {
    "Fixed camera (mounted, board carried to it)": {
        "tilt_target": 25.0, "tilt_bins": 4, "views_per_bin": 3,
        "dist_ratio": 2.0, "dist_bins": 3,
        "grid_cols": 4, "grid_rows": 3, "grid_min_views": 2,
        "edge_px": 60.0, "views": 26, "points": 900, "max_images": 120,
        "focus_gate_merit": 80.0,
        "note": "The camera is bolted down, so every view costs a walk with "
                "the board. Distance ratio and grid stay modest, and Edge "
                "Target is a looser 60 px because reaching the frame border "
                "is the hard part when the camera cannot be aimed.",
    },
    "Handheld camera (board fixed on a wall or stand)": {
        "tilt_target": 25.0, "tilt_bins": 5, "views_per_bin": 3,
        "dist_ratio": 2.5, "dist_bins": 4,
        "grid_cols": 5, "grid_rows": 4, "grid_min_views": 3,
        "edge_px": 40.0, "views": 33, "points": 900, "max_images": 150,
        "focus_gate_merit": 80.0,
        "note": "The camera can be aimed and walked, so edges, distance and "
                "grid are all cheap to cover. This is the tightest preset, "
                "and the one for the best intrinsics the lens can give.",
    },
    "Quick check (is this camera roughly right?)": {
        "tilt_target": 20.0, "tilt_bins": 3, "views_per_bin": 2,
        "dist_ratio": 1.6, "dist_bins": 2,
        "grid_cols": 3, "grid_rows": 3, "grid_min_views": 1,
        "edge_k": 1.4, "views": 13, "points": 450, "max_images": 60,
        "focus_gate_merit": 80.0,
        "note": "Deliberately weak. Enough to tell a broken camera from a "
                "working one; not enough to trust on a robot.",
    },
}
PRESET_NAMES = list(PRESETS)


def _edge_target_px(square_mm, hfov_deg, width_px, distance_mm, k):
    """
    Reachable Edge target for this board, lens and working distance.

    The metric measures INNER corners and a full square always lies outside
    them, so the floor is a fraction of the projected square size. Asking for
    less makes the Edge bar unfillable however well the board is presented.
    """
    hfov_deg = min(max(float(hfov_deg or 105.0), 1.0), 179.0)
    distance_mm = max(float(distance_mm or 600.0), 1.0)
    focal_px = (float(width_px or 1600) / 2.0) / math.tan(math.radians(hfov_deg / 2.0))
    square_px = float(square_mm or 25.0) * focal_px / distance_mm
    return int(min(max(round(k * square_px / 5.0) * 5.0, 15.0), 400.0)), square_px


PLAN_NAMES = ["Plan everything \u2014 mounted camera",
              "Plan everything \u2014 handheld camera"]
PLAN_MOUNT = {PLAN_NAMES[0]: "fixed", PLAN_NAMES[1]: "handheld"}


def _apply_plan(v):
    """
    Size a board and every coverage setting from the detection range.

    Unlike a preset this rewrites the board too, because at a given range and
    lens the board is not a free choice - it is what the range implies.
    """
    import calib_planner

    name = v.get("preset")
    mount = PLAN_MOUNT.get(name)
    if mount is None:
        raise ValueError("Pick one of the planning entries from the list.")

    rng = float(v.get("det_range") or 0.0)
    if rng <= 0.0:
        raise ValueError("Enter the Detection range (mm) first - it is the one "
                         "number the whole plan is derived from.")
    hfov = float(v.get("hfov") or 0.0)
    if hfov <= 0.0:
        raise ValueError("Enter the lens HFOV first; focal length comes from it.")
    w, h = int(v.get("res_w") or 1600), int(v.get("res_h") or 1200)

    board = None
    if v.get("keep_board"):
        board = (int(v.get("pat_c") or 0), int(v.get("pat_r") or 0),
                 float(v.get("sq_size") or 0.0))
        if min(board[0], board[1]) < 3 or board[2] <= 0.0:
            raise ValueError("Pattern cols/rows and Square Size must be filled in "
                             "to plan around your own board.")

    p = calib_planner.plan(rng, hfov, w, h, mount=mount, board=board, stated_model=(v.get("model") or None))
    if not p.get("feasible"):
        raise ValueError(p["reason"])

    s = p["settings"]
    out = dict(v)
    out["pat_c"], out["pat_r"] = s["pattern"]
    out["sq_size"] = s["square_mm"]
    out["model"] = v.get("model") or s["model"]
    out["work_dist"] = float(s["work_dist_mm"])
    out["min_img"] = int(s["min_images"])
    out["override_min"] = bool(s["override_min"])
    out["max_images"] = int(s["max_images"])
    out["tilt_target"] = float(s["tilt_target"])
    out["tilt_bins"] = int(s["tilt_bins"])
    out["views_per_bin"] = int(s["views_per_bin"])
    out["dist_ratio"] = float(s["dist_ratio"])
    out["dist_bins"] = int(s["dist_bins"])
    out["grid_cols"] = int(s["grid_cols"])
    out["grid_rows"] = int(s["grid_rows"])
    out["grid_min_views"] = int(s["grid_min_views"])
    out["edge_target"] = float(s["edge_target_px"])
    # Carried so the focus check can ask for the board at the distance this
    # plan actually wants, instead of enforcing a fraction nobody can see.
    out["band_near"] = float(p["z_near_mm"])
    out["band_far"] = float(p["z_far_mm"])
    out.pop("preset", None)
    out["__summary"] = calib_planner.report(p)
    return out


def _apply_preset(v, edge_floor=None):
    """
    Merge a preset's coverage numbers into whatever the operator has typed.

    A preset's Edge Target is its fixed `edge_px`, or else computed from the
    board and working distance with `edge_k`. Either way it never drops below
    `edge_floor`, the operator's own Edge Target (the form value when not given).
    """
    name = v.get("preset")
    p = PRESETS.get(name)
    if p is None:
        raise ValueError("Pick a preset from the list first.")

    cols, rows = int(v.get("pat_c") or 0), int(v.get("pat_r") or 0)
    per_view = max(1, cols * rows)
    board = f"Board {cols}x{rows} inner corners, {v.get('sq_size')} mm squares"
    if "edge_px" in p:
        preset_edge = float(p["edge_px"])
        source = f"{board}; this preset sets Edge Target to {preset_edge:g} px"
    else:
        preset_edge, square_px = _edge_target_px(
            v.get("sq_size"), v.get("hfov"), v.get("res_w"),
            v.get("work_dist"), p["edge_k"])
        preset_edge = float(preset_edge)
        source = (f"{board} at {int(float(v.get('work_dist') or 600))} mm "
                  f"projects {square_px:.0f} px per square, so Edge Target "
                  f"is {preset_edge:g} px")
    floor = float((v.get("edge_target") if edge_floor is None else edge_floor) or 0)
    edge = max(preset_edge, floor)
    edge_line = (f"{source}; kept at your {edge:g} px.\n" if edge > preset_edge
                 else f"{source}.\n")

    # A small board hands over fewer corners per view, so more views are
    # needed for the same evidence about the intrinsics.
    min_img = max(int(p["views"]), -(-int(p["points"]) // per_view))

    out = dict(v)
    for k in ("tilt_target", "tilt_bins", "views_per_bin", "dist_ratio",
              "dist_bins", "grid_cols", "grid_rows", "grid_min_views",
              "max_images", "focus_gate_merit"):
        out[k] = p[k]
    out["edge_target"] = edge
    out["min_img"] = int(min_img)
    out["override_min"] = True
    out.pop("preset", None)
    out["__summary"] = (
        f"{name}\n\n"
        f"{p['note']}\n\n"
        f"{edge_line}"
        f"{per_view} corners per view x {min_img} views = "
        f"{per_view * min_img} observations.\n"
        f"Focus Pass Merit is {p['focus_gate_merit']:g}.\n\n"
        f"Solver settings and the FOV/Center/Angle tolerances were left "
        f"exactly as you had them."
    )
    return out


# =========================================================================
# Screens
# =========================================================================

# --- presets patch applied v2 ---
def _tool_selection() -> str | None:
    return bridge.choose(
        "Camera Tools", "Choose what you want to do",
        [
            {"key": "calibrate", "label": "📐  Camera Calibration Tool", "color": "#4CAF50",
             "description": "Capture a checkerboard dataset, calibrate, validate, and write "
                            "camera_params.xml."},
            {"key": "stream", "label": "🎥  Camera Streamer Tool", "color": "#3F51B5",
             "description": "Live side-by-side view of the raw camera image and the same frame "
                            "undistorted with an existing calibration file."},
        ])


def _mode_selection() -> str | None:
    return bridge.choose(
        "Calibration Mode", "Capture a new dataset, or calibrate from images you already have",
        [
            {"key": "live", "label": "📷  Live Capture", "color": "#4CAF50",
             "description": "Stream the camera and capture checkerboard views automatically as "
                            "coverage improves."},
            {"key": "upload", "label": "📁  Calibrate From Folder", "color": "#FF9800",
             "description": "Run the same calibration over a folder of images captured earlier."},
        ],
        cancel="← Back to Camera Tools")


# Which group each field belongs to. Anything not named here falls into
# Calibration settings, so a field added later shows up rather than vanishing.
FIELD_GROUPS = (
    ("Camera settings", ("device", "res_w", "res_h", "fmt", "hfov", "vfov", "model")),
    ("Board settings", ("board_type", "__board_note", "board_setup")),
    ("ArUco / AprilTag board", ("mk_x", "mk_y", "mk_size", "mk_gap", "aruco_dict", "april_dict"), True),
    ("ChArUco board", ("ch_x", "ch_y", "ch_sq", "ch_mk", "ch_dict", "ch_legacy"), True),
)


def _section(title, collapsible=False):
    f = {"key": f"__sect_{title.replace(' ', '_').replace('/', '')}", "label": title,
         "type": "section"}
    if collapsible:
        f["collapsible"] = True
    return f


def _grouped(fields):
    """
    Reorder the advanced field list into sections.

    By key, at render time - the field definitions themselves do not move, so
    defaults, hints and the config block that reads them are untouched.
    """
    by = {f["key"]: f for f in fields}
    out, used = [], set()
    if "session" in by:                      # stays at the top, ungrouped
        out.append(by["session"])
        used.add("session")
    for title, keys, *fold in FIELD_GROUPS:
        chunk = [by[k] for k in keys if k in by]
        if not chunk:
            continue
        out.append(_section(title, bool(fold and fold[0])))
        out.extend(chunk)
        used.update(f["key"] for f in chunk)
    rest = [f for f in fields if f["key"] not in used]
    if rest:
        # After the folding board sections: a plain header ends them.
        out.append(_section("Calibration settings"))
        out.extend(rest)
    return out


# "Quick check" survives the presets' retirement: it answers a different
# question from the planner - is this camera roughly right at all - and
# answering it does not need a distance.
COVERAGE_QUICK = next((n for n in PRESET_NAMES if n.lower().startswith("quick")),
                      PRESET_NAMES[-1])


# Fields the board wizard owns. They leave the Advanced form, because a value
# with two owners and no precedence rule is how the five-entry menu went wrong
# in the first place.
# ----------------------------------------------------------- board types
# Checkerboard, ArUco, ChArUco and AprilTag boards. The checkerboard's numbers
# come from the board wizard; the marker boards have their own fields.
MARKER_KEYS = ("mk_x", "mk_y", "mk_size", "mk_gap", "aruco_dict", "april_dict")
CHARUCO_KEYS = ("ch_x", "ch_y", "ch_sq", "ch_mk", "ch_dict", "ch_legacy")


def _target_fields():
    return [
        {"key": "board_type", "label": "Board type", "type": "choice",
         "options": targets.BOARD_TYPES, "default": targets.CHECKER,
         "hint": "Checkerboard: its numbers are set in the board wizard. ArUco / "
                 "AprilTag / ChArUco: fill in the board's section below, then run "
                 "Set up board\u2026 so the distances are planned for it. A view "
                 "only counts when the whole board is detected."},
        {"key": "mk_x", "label": "Markers across", "type": "int", "default": 5, "min": 2},
        {"key": "mk_y", "label": "Markers down", "type": "int", "default": 7, "min": 2},
        {"key": "mk_size", "label": "Marker size (mm)", "type": "float", "default": 40.0,
         "hint": "Side of one marker, outer black border included."},
        {"key": "mk_gap", "label": "Gap between markers (mm)", "type": "float", "default": 10.0},
        {"key": "aruco_dict", "label": "ArUco dictionary", "type": "choice",
         "options": targets.ARUCO_DICTS, "default": "DICT_6X6_250",
         "hint": "Used when Board type is ArUco board."},
        {"key": "april_dict", "label": "AprilTag family", "type": "choice",
         "options": targets.APRILTAG_DICTS, "default": "DICT_APRILTAG_36h11",
         "hint": "Used when Board type is AprilTag board."},
        {"key": "ch_x", "label": "Squares across", "type": "int", "default": 7, "min": 3},
        {"key": "ch_y", "label": "Squares down", "type": "int", "default": 5, "min": 3},
        {"key": "ch_sq", "label": "Square size (mm)", "type": "float", "default": 40.0},
        {"key": "ch_mk", "label": "Marker size (mm)", "type": "float", "default": 30.0,
         "hint": "Side of the marker inside a white square; smaller than the square."},
        {"key": "ch_dict", "label": "ChArUco dictionary", "type": "choice",
         "options": targets.ARUCO_DICTS, "default": "DICT_5X5_100"},
        {"key": "ch_legacy", "label": "Legacy ChArUco layout", "type": "bool", "default": False,
         "hint": "Tick for boards made with OpenCV older than 4.6 that have an even "
                 "number of rows. Boards saved from this tool never need it."},
    ]


TARGET_DEFAULTS = {f["key"]: f["default"] for f in _target_fields()}


def _target_from(v):
    """The Target the form values describe (checkerboard from pat_c/pat_r/sq_size)."""
    v = {**TARGET_DEFAULTS, **BOARD_DEFAULTS, **(v or {})}
    kind = v.get("board_type") or targets.CHECKER
    if kind == targets.CHECKER:
        return targets.Target(kind, cols=int(v["pat_c"]), rows=int(v["pat_r"]),
                              square_mm=float(v["sq_size"]))
    if kind == targets.CHARUCO:
        return targets.Target(kind, squares_x=int(v["ch_x"]), squares_y=int(v["ch_y"]),
                              square_mm=float(v["ch_sq"]), marker_mm=float(v["ch_mk"]),
                              dictionary=v["ch_dict"], legacy=bool(v["ch_legacy"]))
    return targets.Target(kind, markers_x=int(v["mk_x"]), markers_y=int(v["mk_y"]),
                          marker_mm=float(v["mk_size"]), gap_mm=float(v["mk_gap"]),
                          dictionary=v["april_dict" if kind == targets.APRILTAG else "aruco_dict"])


def _target_cfg(v):
    """
    Config keys for the board. A marker board is handed to the pipeline as
    its point grid (PATTERN_SIZE) and an equivalent square (SQUARE_SIZE), so
    everything that sizes or plans from those keeps working; BOARD_TYPE and
    BOARD say what to actually detect.
    """
    t = _target_from(v)
    cfg = {"BOARD_TYPE": t.kind, "BOARD": dict(t.p) if t.kind != targets.CHECKER else {}}
    if t.kind != targets.CHECKER:
        cfg["PATTERN_SIZE"] = tuple(t.grid)
        cfg["SQUARE_SIZE"] = float(t.pitch)
    return cfg


def _save_board_image(v):
    """Write a printable PNG of the selected board beside the program."""
    from app_paths import data_dir
    t = _target_from(v)
    folder = os.path.join(data_dir(), "boards")
    os.makedirs(folder, exist_ok=True)
    name = "".join(ch if ch.isalnum() or ch in "-_." else "_" for ch in t.describe())[:120]
    path = os.path.join(folder, name + ".png")
    targets.save_png(path, t.image(px_per_mm=10.0, margin_mm=10.0), px_per_mm=10.0)
    w, h = t.size_mm()
    return path, (f"{t.describe()}\nSaved to {path}\n\nPrint it at 100% (actual size): the "
                  f"board is {w:.0f} x {h:.0f} mm plus a 10 mm white margin. Measure a "
                  f"printed square or marker and enter what you measure.")


BOARD_KEYS = ("pat_c", "pat_r", "sq_size", "det_range", "work_dist")
BOARD_DEFAULTS = {"pat_c": 11, "pat_r": 8, "sq_size": 80.0,
                  "det_range": 1500.0, "work_dist": 600.0}


def _board_note(v):
    """The one line that replaces the five fields."""
    v = v or {}
    if (v.get("board_type") or targets.CHECKER) != targets.CHECKER:
        try:
            desc = _target_from(v).describe()
        except Exception as e:
            desc = f"{v.get('board_type')}: {e}"
        dist = v.get("work_dist", BOARD_DEFAULTS["work_dist"])
        return f"{desc}  \u2022  hold at {int(float(dist))} mm"
    cols = v.get("pat_c", BOARD_DEFAULTS["pat_c"])
    rows = v.get("pat_r", BOARD_DEFAULTS["pat_r"])
    sq = v.get("sq_size", BOARD_DEFAULTS["sq_size"])
    dist = v.get("work_dist", BOARD_DEFAULTS["work_dist"])
    rng = v.get("det_range", BOARD_DEFAULTS["det_range"])
    # "hold at" rather than "held at": after a plan this is the band centre
    # the plan chose, not the number that was typed in - it is an
    # instruction, and reads wrongly as a record.
    return (f"{cols}x{rows} inner corners  \u2022  {float(sq):g} mm squares  "
            f"\u2022  hold at {int(float(dist))} mm  \u2022  detecting at "
            f"{int(float(rng))} mm")


def _board_refresh(fields, last):
    """
    Re-render the summary line from whatever the wizard last set.

    The field list is built once, before `last` exists; the note has to track
    it, so it is swapped at render time rather than baked in.
    """
    fresh = _board_fields(last)[0]
    return [fresh if f.get("key") == "__board_note" else f for f in fields]


def _board_fields(v):
    return [
        {"key": "__board_note", "type": "note", "label": _board_note(v)},
        {"key": "board_setup", "type": "action", "label": "Set up board\u2026",
         "hint": "Asks which board you are using, takes the numbers that answer "
                 "needs, and works out the distance band and every coverage "
                 "threshold from them."},
    ]


def _ask_board_numbers(v):
    """The board you already have: the four numbers that describe it."""
    got = bridge.ask_form({
        "title": "Your board",
        "subtitle": "Inner corners, not squares - a board of 7x5 printed "
                    "squares has 6x4 inner corners",
        "fields": [
            {"key": "pat_c", "label": "Inner corners across", "type": "int",
             "default": v.get("pat_c", BOARD_DEFAULTS["pat_c"]), "min": 3},
            {"key": "pat_r", "label": "Inner corners down", "type": "int",
             "default": v.get("pat_r", BOARD_DEFAULTS["pat_r"]), "min": 3},
            {"key": "sq_size", "label": "Square size (mm)", "type": "float",
             "default": v.get("sq_size", BOARD_DEFAULTS["sq_size"])},
            {"key": "work_dist", "label": "Typical board distance (mm)",
             "type": "float",
             "default": v.get("work_dist", BOARD_DEFAULTS["work_dist"]),
             "hint": "Roughly how far you will hold it from the camera. The "
                     "band is built around this."},
        ],
        "submit": "NEXT", "cancel": "\u2190 Back"})
    return got


def _ask_detection_range(v):
    """Sizing a board: the only number that decides it."""
    return bridge.ask_form({
        "title": "Detection range",
        "subtitle": "How far away the thing you will actually detect sits",
        "fields": [
            {"key": "det_range", "label": "Detection range (mm)", "type": "float",
             "default": v.get("det_range", BOARD_DEFAULTS["det_range"]),
             "hint": "Tags, pallets, whatever this camera is for - not where "
                     "you intend to hold the board. That is worked out from this."},
        ],
        "submit": "NEXT", "cancel": "\u2190 Back"})


def _coverage_wizard(v):
    """
    Two questions instead of one ambiguous menu.

    Returns merged form values, or None if the operator backed out. The first
    question is the old "Plan around the board I have" checkbox, asked at the
    moment it actually decides something rather than sitting in the form
    hoping to be read.
    """
    if (v.get("board_type") or targets.CHECKER) != targets.CHECKER:
        return _marker_board_wizard(v)
    board = bridge.choose(
        "Which board will you calibrate with?",
        "This is what decides whether your Pattern and Square Size are kept",
        [{"key": "mine", "label": "\U0001f4cb A board I already have",
          "description": "Pattern and Square Size stay exactly as they are. The "
                         "plan works out the distance band that board can "
                         "honestly cover, and tells you if your detection range "
                         "sits past it."},
         {"key": "size", "label": "\U0001f4d0 Size a board for my detection range",
          "description": "Pattern and Square Size are overwritten with a board "
                         "chosen for the range - which may well be one you have "
                         "to print."}],
        cancel="\u2190 Cancel")
    if board is None:
        return None

    # Step 2: only the numbers that answer needs.
    got = _ask_board_numbers(v) if board == "mine" else _ask_detection_range(v)
    if got is None:
        return None
    v = {**v, **{k: val for k, val in got.items() if not k.startswith("__")}}
    if board == "mine":
        # The board is held where they said it is, so that distance IS the
        # range the plan should centre on. Asking for a detection range too
        # would be asking the same question twice.
        v["det_range"] = float(v.get("work_dist") or BOARD_DEFAULTS["work_dist"])

    how_opts = [
        {"key": "fixed", "label": "\U0001f4cc Mounted camera",
         "description": "The camera is bolted down and the board is carried to "
                        "it, so every view costs a walk. Modest distance range "
                        "and grid."},
        {"key": "handheld", "label": "\U0001f590 Handheld camera",
         "description": "The camera can be aimed and walked, so distance, edges "
                        "and grid are all cheap to cover. The tighter of the two."},
    ]
    if board == "mine":
        # Only offered for a board you own: sizing a board and then refusing
        # to plan for it would be a contradiction, not a choice.
        how_opts.append(
            {"key": "quick", "label": "\u26a1 Quick check only",
             "description": "No plan. Deliberately weak coverage - enough to tell "
                            "a broken camera from a working one, not enough to "
                            "trust on a robot."})

    how = bridge.choose(
        "How is this camera used?",
        "Sets the distance spread, tilt and grid the session will ask for",
        how_opts, cancel="\u2190 Back")
    if how is None:
        return None

    out = dict(v)
    if how == "quick":
        out["preset"] = COVERAGE_QUICK
        return _apply_preset(out)

    out["keep_board"] = (board == "mine")
    out["preset"] = PLAN_NAMES[0] if how == "fixed" else PLAN_NAMES[1]
    return _apply_plan(out)


def _marker_board_wizard(v):
    """
    The board wizard for an ArUco / ChArUco / AprilTag board: the board is the
    one in its own fields, so only the distance and the camera's use are asked.
    """
    t = _target_from(v)
    got = bridge.ask_form({
        "title": "Your board",
        "subtitle": t.describe(),
        "fields": [{"key": "work_dist", "label": "Typical board distance (mm)", "type": "float",
                    "default": v.get("work_dist", BOARD_DEFAULTS["work_dist"]),
                    "hint": "Roughly how far you will hold it from the camera. The band "
                            "is built around this."}],
        "submit": "NEXT", "cancel": "\u2190 Back"})
    if got is None:
        return None
    out = {**v, "work_dist": got["work_dist"], "det_range": float(got["work_dist"]),
           "pat_c": t.grid[0], "pat_r": t.grid[1], "sq_size": float(t.pitch)}
    how = bridge.choose(
        "How is this camera used?",
        "Sets the distance spread, tilt and grid the session will ask for",
        [{"key": "fixed", "label": "\U0001f4cc Mounted camera",
          "description": "The camera is bolted down and the board is carried to it."},
         {"key": "handheld", "label": "\U0001f590 Handheld camera",
          "description": "The camera can be aimed and walked. The tighter of the two."},
         {"key": "quick", "label": "\u26a1 Quick check only",
          "description": "Deliberately weak coverage - enough to tell a broken camera "
                         "from a working one."}],
        cancel="\u2190 Back")
    if how is None:
        return None
    if how == "quick":
        out["preset"] = COVERAGE_QUICK
        merged = _apply_preset(out)
    else:
        out["keep_board"] = True
        out["preset"] = PLAN_NAMES[0] if how == "fixed" else PLAN_NAMES[1]
        merged = _apply_plan(out)
    # The planner works on the equivalent grid; the board itself is unchanged.
    for k in ("board_type",) + MARKER_KEYS + CHARUCO_KEYS:
        if k in v:
            merged[k] = v[k]
    # ...and its summary should describe the real board, not that grid.
    if merged.get("__summary"):
        import re
        w, h = t.size_mm()
        text = re.sub(r"BOARD   .*\n\s+print it [^\n]*",
                      f"BOARD   {t.describe()}\n        print it {w:.0f} x {h:.0f} mm "
                      f"({t.n_points} corners per view)", merged["__summary"], count=1)
        text = re.sub(r"\n\s*Pattern cols / rows[^\n]*\n\s*Square Size \(mm\)[^\n]*", "", text, count=1)
        merged["__summary"] = text.replace("a square is", "a grid step is")
    return merged


def _extra_row():
    """Action row under the setup form."""
    return [{"key": "rescan", "label": "Rescan devices"},
            {"key": "board_image", "label": "Save board image"}]


def _live_config() -> dict | None:
    from calibration_tool import (V4L2_PIX_FMT_YUYV, V4L2_PIX_FMT_MJPEG,
                                  DEFAULT_HFOV, DEFAULT_VFOV, CalibrationGUI)

    def build_fields():
        """
        Rebuilt on every Rescan, so a camera plugged in while this screen is
        open shows up. The scan only ran once per visit before, and the form
        re-renders from the same list, so a hot-plugged device stayed invisible
        until you backed out to the Camera Tools screen and came in again.
        """
        _devices = _list_video_devices()
        _device_default = _devices[0]
        return [
        {"key": "device", "label": "Camera", "type": "choice",
         "options": _devices, "default": _device_default,
         "hint": f"{len(_devices)} camera(s) found."},
        {"key": "res_w", "label": "Resolution width (px)", "type": "int", "default": 1600, "min": 16},
        {"key": "res_h", "label": "Resolution height (px)", "type": "int", "default": 1200, "min": 16},
        {"key": "pat_c", "label": "Pattern cols", "type": "int", "default": 11, "min": 3},
        {"key": "pat_r", "label": "Pattern rows", "type": "int", "default": 11, "min": 3},
        {"key": "sq_size", "label": "Square Size (mm)", "type": "float", "default": 80.0},
        {"key": "det_range", "label": "Detection range (mm)", "type": "float",
         "default": 1500.0,
         "hint": "How far away the thing you will actually detect sits - tags, "
                 "pallets, whatever this camera is for. Not where you intend to "
                 "hold the board; the planner works that out."},
        {"key": "keep_board", "label": "Plan around the board I have", "type": "bool",
         "default": False,
         "hint": "On, the plan is built around the Pattern and Square Size "
                 "above and tells you what band that board can honestly cover. "
                 "Off, a board is sized for your detection range and those two "
                 "fields are overwritten."},
        {"key": "work_dist", "label": "Typical board distance (mm)", "type": "float",
         "default": 600.0,
         "hint": "Roughly how far the board sits from the camera in normal use. "
                 "Used to size Edge Target for the Quick check preset, since a "
                 "square's size in pixels sets how close a corner can "
                 "physically get to the frame border."},
        {"key": "min_img", "label": "Min Images", "type": "int", "default": 30, "min": 1},
        {"key": "hfov", "label": "Lens HFOV (deg)", "type": "float", "default": DEFAULT_HFOV,
         "hint": "From the lens datasheet, at the resolution above. Seeds the solver and sets "
                 "the expected focal length used by validation."},
        {"key": "vfov", "label": "Lens VFOV (deg)", "type": "float", "default": DEFAULT_VFOV},
        {"key": "model", "label": "Distortion Model", "type": "choice",
         "options": MODELS, "default": "fisheye"},
        {"key": "fmt", "label": "Pixel Format", "type": "choice",
         "options": FORMATS, "default": FORMATS[0]},
        {"key": "visualize", "label": "Visualize Validation Orthogonality", "type": "bool", "default": True},
        {"key": "override_min", "label": "Override Min Images if bars filled", "type": "bool", "default": False},
        ] + _target_fields() + _fields(ADV_FIELDS) + _fields(COV_FIELDS) + _fields(VAL_FIELDS)

    fields = build_fields()

    # The board wizard owns these; the form shows one line instead, so there
    # is only ever one place that last set them.
    drop = set(BOARD_KEYS) | {"keep_board"}
    fields = _grouped(
        [f for f in fields if f["key"] not in drop]
        + _board_fields(None))

    last: dict | None = None
    # A preset writes its Edge Target into the form, so the operator's own
    # value is remembered here; a second preset must not floor at the first's.
    edge_floor = None
    preset_edge = None
    while True:
        v = bridge.ask_form({
            "title": "Configuration Setup",
            "subtitle": ("Camera settings first; the advanced solver and coverage thresholds "
                         "follow and can be left at their defaults."),
            "fields": _with_values(_board_refresh(fields, last), last),
            "submit": "LAUNCH CALIBRATION", "cancel": "← Back",
            "extra": _extra_row(),
        })
        if v is None:
            return None
        # merge, not replace: the board keys are not on the form any more,
        # so a plain assignment would drop whatever the wizard set.
        last = {**(last or {}), **v}
        if v.get("__action") == "board_setup":
            v = {**BOARD_DEFAULTS, **(last or {}), **v}
        if v.get("__action") in ("coverage", "board_setup"):
            try:
                merged = _coverage_wizard(v)
            except Exception as e:
                _err(e)
                continue
            if merged is None:
                continue                      # backed out of a question
            summary = merged.pop("__summary", "")
            merged["plan_text"] = summary      # filed either way
            if bridge.ask_yes_no("Apply this?", summary):
                last = merged
            continue
        if v.get("__action") == "preset" and v.get("preset") in PLAN_MOUNT:
            try:
                merged = _apply_plan(v)
            except Exception as e:
                _err(e)
                continue
            summary = merged.pop("__summary", "")
            # A preset's summary goes out as a toast, which is right for three
            # lines and wrong for a derivation: toasts are 380 px wide and
            # remove themselves after seven seconds. This also REWRITES Pattern
            # and Square Size, which no preset does, so it asks before
            # overwriting a board the operator may already own.
            if bridge.ask_yes_no("Apply this calibration plan?", summary):
                last = merged
            continue
        if v.get("__action") == "preset":
            try:
                typed = float(v.get("edge_target") or 0)
                if preset_edge is None or typed != preset_edge:
                    edge_floor = typed
                merged = _apply_preset(v, edge_floor)
                preset_edge = merged["edge_target"]
            except Exception as e:
                _err(e)
                continue
            summary = merged.pop("__summary", "")
            last = merged
            bridge.show_message("info", "Preset applied", summary)
            continue
        if v.get("__action") == "board_image":
            try:
                _path, msg = _save_board_image({**BOARD_DEFAULTS, **(last or {}), **v})
                bridge.show_message("info", "Board image saved", msg)
            except Exception as e:
                _err(e)
            continue
        if v.get("__action") == "rescan":
            # Re-enumerate the cameras, keep everything already typed.
            fields = build_fields()
            n = len(next(f for f in fields if f["key"] == "device")["options"])
            bridge.show_message("info", "Devices rescanned",
                                f"{n} camera(s) found.")
            continue
        try:
            v = {**BOARD_DEFAULTS, **(last or {}), **v}
            cfg = {
                "APP_MODE": "calibrate",
                "CAPTURE_MODE": "live",
                "USER_LEVEL": "advanced",
                "PLAN_TEXT": v.get("plan_text", ""),
                "BAND_NEAR_MM": v.get("band_near") or 0.0,
                "BAND_FAR_MM": v.get("band_far") or 0.0,
                # Session folders are named by their timestamp only.
                "SESSION_NAME": "",
                "DEVICE_PATH": v["device"].strip(),
                "IMAGE_RESOLUTION": (v["res_w"], v["res_h"]),
                "PATTERN_SIZE": (v["pat_c"], v["pat_r"]),
                "SQUARE_SIZE": v["sq_size"],
                "USER_MIN_IMAGES": v["min_img"],
                "DISTORTION_MODEL": v["model"],
                "PIXEL_FORMAT": V4L2_PIX_FMT_YUYV if "YUYV" in v["fmt"] else V4L2_PIX_FMT_MJPEG,
                "VISUALIZE_VALIDATION": bool(v["visualize"]),
                "OVERRIDE_MIN_IMAGES": bool(v["override_min"]),
                "MAX_PASSES": v["max_passes"],
                "CONVERGE_DELTA": v["converge_delta"],
                "OL_START": v["ol_start"],
                "OL_STEP": v["ol_step"],
                "OL_MIN": v["ol_min"],
                "TILT_TARGET_DEG": v["tilt_target"],
                "DIST_RATIO_TARGET": v["dist_ratio"],
                "GRID_COLS": v["grid_cols"],
                "GRID_ROWS": v["grid_rows"],
                "NOVELTY_MIN": v["novelty"],
                "MAX_MOTION_PX": v["max_motion"],
                "MAX_IMAGES": v["max_images"],
                "VIEWS_PER_BIN": v["views_per_bin"],
                "TILT_BINS": v["tilt_bins"],
                "DIST_BINS": v["dist_bins"],
                "GRID_MIN_VIEWS": v["grid_min_views"],
                "EDGE_TARGET_PX": v["edge_target"],
                "FOCUS_GATE": bool(v["focus_gate"]),
                "FOCUS_GATE_MERIT": v["focus_gate_merit"],
                "FOCUS_SIGMA_SHARP": v["focus_sharp"],
                "FOCUS_SIGMA_SOFT": v["focus_soft"],
                "MIN_INLIERS": v["min_inliers"],
                "HFOV": v["hfov"],
                "VFOV": v["vfov"],
                **_target_cfg(v),
                "TOL_FOCAL_PERCENT": v["tol_focal"],
                "TOL_CENTER_PIXELS": v["tol_center"],
                "TOL_ANGLE_DEG": v["tol_angle"],
            }

            # --- the same validation the tkinter submit_config() ran ------
            if cfg["MAX_PASSES"] < 1:
                raise ValueError("Max Passes must be at least 1.")
            if cfg["CONVERGE_DELTA"] <= 0:
                raise ValueError("Converge Delta must be greater than 0.")
            if cfg["OL_START"] <= 0:
                raise ValueError("OL Start must be greater than 0.")
            if cfg["OL_STEP"] < 0:
                raise ValueError("OL Step must be non-negative.")
            if cfg["OL_MIN"] <= 0:
                raise ValueError("OL Min must be greater than 0.")
            if cfg["OL_MIN"] > cfg["OL_START"]:
                raise ValueError("OL Min must be <= OL Start.")
            if not (0 < cfg["TILT_TARGET_DEG"] < 80):
                raise ValueError("Tilt Target must be between 0 and 80 degrees.")
            if cfg["DIST_RATIO_TARGET"] <= 1.0:
                raise ValueError("Distance Ratio must be greater than 1.")
            if cfg["GRID_COLS"] < 1 or cfg["GRID_ROWS"] < 1:
                raise ValueError("Grid Cols/Rows must be at least 1.")
            if cfg["NOVELTY_MIN"] < 0:
                raise ValueError("Novelty Min must be non-negative.")
            if cfg["VIEWS_PER_BIN"] < 1:
                raise ValueError("Views / Bin must be at least 1.")
            if cfg["EDGE_TARGET_PX"] <= 0:
                raise ValueError("Edge Target px must be greater than 0.")
            validate_focus_settings(cfg["FOCUS_SIGMA_SHARP"], cfg["FOCUS_SIGMA_SOFT"],
                                    cfg["FOCUS_GATE_MERIT"])
            if cfg["TOL_FOCAL_PERCENT"] <= 0:
                raise ValueError("FOV Tol % must be greater than 0.")
            if cfg["TOL_CENTER_PIXELS"] <= 0:
                raise ValueError("Center Tol px must be greater than 0.")
            if cfg["TOL_ANGLE_DEG"] <= 0:
                raise ValueError("Angle Tol ° must be greater than 0.")
            if cfg["USER_MIN_IMAGES"] < 1:
                raise ValueError("Min images must be at least 1.")
            if cfg["PATTERN_SIZE"][0] < 3 or cfg["PATTERN_SIZE"][1] < 3:
                raise ValueError("Pattern dimensions must be at least 3.")
            if cfg["SQUARE_SIZE"] <= 0:
                raise ValueError("Square size must be greater than 0.")
            if not cfg["DEVICE_PATH"]:
                raise ValueError("Pick a camera.")

            CalibrationGUI._warn_fov(cfg["IMAGE_RESOLUTION"],
                                     cfg["DISTORTION_MODEL"].lower(), v["hfov"], v["vfov"])
            return cfg
        except Exception as e:
            _err(f"Please enter valid parameters.\nError: {e}")
            # fall through and re-show the form with what they typed


def _upload_config() -> dict | None:
    from calibration_tool import DEFAULT_HFOV, DEFAULT_VFOV

    fields = [
        {"key": "folder", "label": "Image Folder", "type": "folder", "default": ""},
        _target_fields()[0],
        {"key": "pat_c", "label": "Pattern cols (checkerboard inner corners)", "type": "int",
         "default": 11, "min": 3},
        {"key": "pat_r", "label": "Pattern rows (checkerboard inner corners)", "type": "int",
         "default": 11, "min": 3},
        {"key": "sq_size", "label": "Square Size (mm) (checkerboard)", "type": "float", "default": 80.0},
        {"key": "hfov", "label": "Lens HFOV (deg)", "type": "float", "default": DEFAULT_HFOV,
         "hint": "Must match the lens and resolution these images were captured at."},
        {"key": "vfov", "label": "Lens VFOV (deg)", "type": "float", "default": DEFAULT_VFOV},
        {"key": "model", "label": "Distortion Model", "type": "choice",
         "options": MODELS, "default": "fisheye"},
        {"key": "visualize", "label": "Visualize Validation Orthogonality", "type": "bool", "default": True},
    ]
    # The marker boards' own fields, each in its folding section.
    by = {f["key"]: f for f in _target_fields()}
    fields += [_section("ArUco / AprilTag board", True)] + [by[k] for k in MARKER_KEYS]
    fields += [_section("ChArUco board", True)] + [by[k] for k in CHARUCO_KEYS]

    last: dict | None = None
    while True:
        v = bridge.ask_form({
            "title": "Upload Configuration",
            "subtitle": "Calibrate from a folder of images captured earlier.",
            "fields": _with_values(fields, last),
            "submit": "CALIBRATE FROM IMAGES", "cancel": "← Back",
        })
        if v is None:
            return None
        last = v
        try:
            folder = (v["folder"] or "").strip()
            if not folder or not os.path.isdir(folder):
                raise ValueError("Please select a valid image folder.")
            cfg = {
                "APP_MODE": "calibrate",
                "CAPTURE_MODE": "upload",
                "SESSION_NAME": "",
                "IMAGE_FOLDER": folder,
                "PATTERN_SIZE": (v["pat_c"], v["pat_r"]),
                "SQUARE_SIZE": v["sq_size"],
                "DISTORTION_MODEL": v["model"],
                "VISUALIZE_VALIDATION": bool(v["visualize"]),
                "HFOV": v["hfov"],
                "VFOV": v["vfov"],
                **_target_cfg(v),
                "USER_MIN_IMAGES": 4,
                "OVERRIDE_MIN_IMAGES": False,
            }
            if cfg["PATTERN_SIZE"][0] < 3 or cfg["PATTERN_SIZE"][1] < 3:
                raise ValueError("Pattern dimensions must be at least 3.")
            if cfg["SQUARE_SIZE"] <= 0:
                raise ValueError("Square size must be greater than 0.")
            if not (1.0 < cfg["HFOV"] < 180.0):
                raise ValueError("HFOV must be between 1 and 180 degrees.")
            if not (1.0 < cfg["VFOV"] < 180.0):
                raise ValueError("VFOV must be between 1 and 180 degrees.")
            return cfg
        except Exception as e:
            _err(f"Please enter valid parameters.\nError: {e}")


def _stream_config() -> dict | None:
    from calibration_tool import (V4L2_PIX_FMT_YUYV, V4L2_PIX_FMT_MJPEG,
                                  load_camera_params, scale_intrinsics,
                                  find_calibration_yamls)

    # Same convenience as the tkinter screen: pre-fill with the newest
    # calibration file the tool can find, so the usual case needs no browsing.
    prefill, note = "", ""
    try:
        found = find_calibration_yamls()        # list of paths, newest first
        if found:
            prefill = found[0]
            note = f"Pre-filled with the newest of {len(found)} calibration file(s) found."
    except Exception:
        pass

    defaults = {"device": "", "yaml": prefill, "w": 1600, "h": 1200,
                "model": "pinhole_rational", "fmt": FORMATS[0]}

    # If the pre-filled YAML parses, take the resolution and model from it.
    if prefill:
        try:
            p = load_camera_params(prefill)
            if p.get("size"):
                defaults["w"], defaults["h"] = int(p["size"][0]), int(p["size"][1])
            if p.get("model"):
                defaults["model"] = p["model"]
            if p.get("rms") is not None:
                note += f"  Saved RMS {p['rms']:.4f} px."
        except Exception:
            pass

    def build_stream_fields():
        """Rebuilt on Rescan, so a hot-plugged camera appears here too."""
        _devices = _list_video_devices()
        _device_default = (defaults["device"] if defaults["device"] in _devices
                           else _devices[0])
        return [
                {"key": "device", "label": "Camera", "type": "choice",
                 "options": _devices, "default": _device_default,
                 "hint": f"{len(_devices)} camera(s) found."},
                {"key": "yaml", "label": "Calibration file", "type": "file",
                 "default": defaults["yaml"], "extensions": [".xml", ".yaml", ".yml"],
                 "hint": "This tool's camera_params.xml, or a YAML calibration from elsewhere. "
                         "Other formats are normalised automatically."},
                {"key": "w", "label": "Resolution width (px)", "type": "int", "default": defaults["w"], "min": 16},
                {"key": "h", "label": "Resolution height (px)", "type": "int", "default": defaults["h"], "min": 16},
                {"key": "model", "label": "Distortion Model", "type": "choice",
                 "options": MODELS, "default": defaults["model"],
                 "hint": "Auto-filled from the file. Only change it if you know why."},
                {"key": "fmt", "label": "Pixel Format", "type": "choice",
                 "options": FORMATS, "default": defaults["fmt"]},
        ]

    stream_fields = build_stream_fields()

    last: dict | None = None
    while True:
        v = bridge.ask_form({
            "title": "Camera Streamer",
            "subtitle": note or "Raw camera image beside the same frame undistorted with a "
                                "saved calibration.",
            "fields": _with_values(stream_fields, last),
            "submit": "START STREAM", "cancel": "← Back",
            "extra": [{"key": "rescan", "label": "Rescan devices"}],
        })
        if v is None:
            return None
        last = v
        if v.get("__action") == "rescan":
            stream_fields = build_stream_fields()
            n = len(next(f for f in stream_fields if f["key"] == "device")["options"])
            bridge.show_message("info", "Devices rescanned",
                                f"{n} camera(s) found.")
            continue
        try:
            path = (v["yaml"] or "").strip()
            if not path:
                raise ValueError("Select a calibration YAML file.")
            params = load_camera_params(path)

            w, h = v["w"], v["h"]
            if w < 16 or h < 16:
                raise ValueError("Resolution must be at least 16x16.")
            if not v["device"].strip():
                raise ValueError("Pick a camera.")

            cfg = {
                "APP_MODE": "stream",
                "DEVICE_PATH": v["device"].strip(),
                "IMAGE_RESOLUTION": (w, h),
                "DISTORTION_MODEL": v["model"],
                "PIXEL_FORMAT": V4L2_PIX_FMT_YUYV if "YUYV" in v["fmt"] else V4L2_PIX_FMT_MJPEG,
                "CAMERA_PARAMS": params,
            }
            if params.get("size") and tuple(params["size"]) != (w, h):
                _K, warn = scale_intrinsics(params["K"], params["size"], (w, h))
                bridge.show_message("warning", "Resolution mismatch", warn)
            return cfg
        except Exception as e:
            _err(f"Could not start the stream.\nError: {e}")


# =========================================================================

def run_gui() -> dict | None:
    """Drop-in replacement for calibration_tool.run_gui()."""
    while True:
        tool = _tool_selection()
        if tool is None:
            return None

        if tool == "stream":
            cfg = _stream_config()
            if cfg:
                return cfg
            continue

        # Stay on this inner loop so that "← Back" on a config screen returns
        # to the mode picker -- one step, as the label promises -- instead of
        # dropping the user all the way out to Camera Tools.
        while True:
            mode = _mode_selection()
            if mode is None:
                break                                    # -> Camera Tools
            cfg = _live_config() if mode == "live" else _upload_config()
            if cfg:
                return cfg
            # cancelled -> back to the mode picker

# --- range planner patch applied ---

# --- user levels patch applied ---

# --- coverage wizard patch applied ---

# --- board panel patch applied ---

# --- plan file patch applied ---

# --- model respect patch applied ---
