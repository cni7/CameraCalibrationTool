#!/usr/bin/env python3
"""
calib_planner.py
================

Detection range in, every calibration setting out - including the board.

    from calib_planner import plan, report
    p = plan(z_work_mm=1500, hfov_deg=105, w=1600, h=1200, mount="fixed")
    print(report(p))

Run it directly to print a plan for the constants at the bottom of the file.

Why this can be solved backwards
--------------------------------
Everything in the config form traces back to three numbers - the focal length
in pixels, the distance the board will be held at, and the size of a square -
through one relation:

    square_px = square_mm * f / distance        f = (W/2) / tan(HFOV/2)

So a detection range plus a lens fixes the board, and the board fixes the rest.

The constraints, and where each comes from
------------------------------------------
BOARD AREA >= 4% of the frame
    The focus check refuses a smaller board ("TOO SMALL"), because a slant
    edge measured off a handful of pixels is not a measurement. 8% is the
    target; 4% is the floor a compromise is allowed to fall back to.

SQUARE >= MIN_SQUARE_PX at the far end
    Below roughly this the chessboard detector's saddle is undersampled and
    sub-pixel corner accuracy falls off, which lands straight in fx.

GRID CELL >= 2 squares at the NEAR end
    A cell counts only once >= 4 corners land in it (grid_min_corners, which
    is not exposed in the UI). An interval of length L holds at least
    floor(L / square_px) corners, so 2x2 corners are guaranteed only when the
    cell is two square-spacings across in both directions. This is what sets
    the grid, and it is the one constraint that gets HARDER as the board
    comes closer - everything else gets easier.

DISTANCE RATIO >= 2.0 (2.5 handheld)
    Focal length and board distance are coupled in a single view: a longer f
    with a farther board gives nearly the same image. Spreading the range is
    what separates them.

CORNER OBSERVATIONS >= TARGET_OBSERVATIONS
    cols * rows * views. A small board hands over few corners per view, so
    the view count rises to compensate.

BOARD <= MAX_BOARD_MM
    A0 by default. This is the constraint that actually bites at long range,
    and the reason this planner reports compromises rather than pretending.

What it does when the ideal is impossible
-----------------------------------------
A board big enough to fill 8% of the frame at 2x your detection range is
often larger than anything you can print. Rather than return nothing, the
search relaxes in a fixed order, and says which rung it stopped on:

    1. band centred on the detection range, 8% area      (ideal)
    2. band moved down so its FAR end is the range       (you calibrate
                                                          nearer than you
                                                          detect)
    3. area reduced 8% -> 6% -> 5% -> 4%                 (smaller board,
                                                          noisier corners)

The extrapolation factor - how far past the calibrated band your detections
sit - is reported either way, because that is the number that decides whether
the result is trustworthy, and no coverage bar will ever tell you about it.
"""

import math

# --- constraint constants, all justified in the module docstring ---------
TARGET_AREA = 0.08          # board as a fraction of frame, at the far end
AREA_RUNGS = (0.08, 0.06, 0.05, 0.04)
MIN_GATE_AREA = 0.04        # the focus check's own floor
MIN_SQUARE_PX = 25.0        # at the far end, for sub-pixel corners
TARGET_OBSERVATIONS = 1440  # cols * rows * views
MAX_BOARD_MM = (1189.0, 841.0)        # A0
GRID_MIN_CORNERS = 4        # hardcoded in calibration_tool, not in the UI
GRID_MAX = (6, 5)
GRID_MIN = (3, 3)

# Printable patterns, most corners last. More corners means fewer views;
# fewer corners means bigger squares for the same board.
PATTERNS = ((6, 4), (7, 5), (8, 5), (9, 6), (10, 7), (11, 8))

MOUNTS = {
    # The camera is bolted down and the board is carried to it, so every view
    # costs a walk: modest ratio, modest grid, fewer required views per cell.
    "fixed": dict(ratio=2.0, dist_bins=4, tilt_target=36.0, tilt_bins=4,
                  views_per_bin=3, grid_min_views=2),
    # The camera can be aimed and walked, so distance and grid are cheap.
    "handheld": dict(ratio=2.5, dist_bins=4, tilt_target=36.0, tilt_bins=4,
                     views_per_bin=3, grid_min_views=3),
}


def focal_px(hfov_deg, w):
    """Rectilinear focal length. Datasheet FOV figures are geometric."""
    return (w / 2.0) / math.tan(math.radians(hfov_deg / 2.0))


def square_px(square_mm, f, distance_mm):
    return square_mm * f / float(distance_mm)


def area_frac(cols, rows, s_px, w, h):
    """Fraction of the frame the printed board covers, squares not corners."""
    return ((cols + 1) * s_px) * ((rows + 1) * s_px) / float(w * h)


def distortion_model(hfov_deg):
    if hfov_deg < 80.0:
        return "pinhole", "5 coefficients are enough below 80 deg."
    if hfov_deg < 120.0:
        return "pinhole_rational", (f"{hfov_deg:.0f} deg needs the 8-coefficient "
                                    f"model; plain pinhole fights it at the corners.")
    return "fisheye", f"{hfov_deg:.0f} deg is past what a rational model handles."


def _grid_for(s_px_near, w, h):
    """
    Largest grid whose cells still hold 4 corners at the NEAR end.

    floor(L / s) corners fit in a span of L, so a cell needs two square
    spacings in each direction to guarantee the 2x2 that makes it count.
    """
    gc = int(w / (2.0 * s_px_near))
    gr = int(h / (2.0 * s_px_near))
    gc = max(GRID_MIN[0], min(GRID_MAX[0], gc))
    gr = max(GRID_MIN[1], min(GRID_MAX[1], gr))
    return gc, gr


def _fits(cols, rows, s_mm, max_board):
    bw, bh = (cols + 1) * s_mm, (rows + 1) * s_mm
    # a board may be turned on its side
    return ((bw <= max_board[0] and bh <= max_board[1]) or
            (bw <= max_board[1] and bh <= max_board[0]))


def _size_board(z_far, f, area, max_board, w, h):
    """
    Best pattern whose board fits, or None.

    The physical board size is set by the area requirement and barely moves
    with the pattern - the pattern only decides whether that area is a few
    big squares or many small ones. So prefer the most corners (fewest views)
    whose squares are still large enough to localise at the far end.
    """
    best = None
    for cols, rows in PATTERNS:
        tiles = (cols + 1) * (rows + 1)
        # square size implied by the area requirement, never below the size a
        # corner needs to localise - that makes the board bigger than the area
        # alone would ask for, which is the right way round.
        s_px = max(math.sqrt(area * w * h / tiles), MIN_SQUARE_PX)
        s_mm = s_px * z_far / f
        if not _fits(cols, rows, s_mm, max_board):
            continue
        cand = dict(cols=cols, rows=rows, square_mm=s_mm, square_px_far=s_px,
                    corners=cols * rows,
                    board_mm=((cols + 1) * s_mm, (rows + 1) * s_mm))
        if best is None or cand["corners"] > best["corners"]:
            best = cand
    return best


def plan(z_work_mm, hfov_deg, w=1600, h=1200, mount="fixed",
         board=None, max_board_mm=MAX_BOARD_MM, stated_model=None):
    """
    Settings for detecting at `z_work_mm` with this lens.

    board: (cols, rows, square_mm) to fit the plan to one you already own,
    or None to have one sized for you.
    """
    if mount not in MOUNTS:
        raise ValueError(f"mount must be one of {sorted(MOUNTS)}")
    m = dict(MOUNTS[mount])
    f = focal_px(hfov_deg, w)
    r = m["ratio"]
    notes, compromises = [], []

    if board is not None:
        cols, rows, s_mm = board
        # The band this board can actually support: push the far end out
        # until the board stops covering TARGET_AREA of the frame.
        s_px_target = math.sqrt(TARGET_AREA * w * h / ((cols + 1) * (rows + 1)))
        z_far = s_mm * f / s_px_target
        z_near = z_far / r
        chosen = dict(cols=cols, rows=rows, square_mm=s_mm,
                      square_px_far=s_px_target, corners=cols * rows,
                      board_mm=((cols + 1) * s_mm, (rows + 1) * s_mm))
        rung = "set by the board you have"
        area_used = TARGET_AREA
    else:
        chosen = rung = None
        area_used = TARGET_AREA
        # Relaxation order matters. Moving the band down so it ENDS at the
        # detection range costs a little extrapolation. Shrinking the board
        # costs square size at the far end, which lands directly in corner
        # localisation and therefore in fx - the quantity the whole exercise
        # exists to pin down. So give up the band position first, at every
        # area, before giving up area.
        SHIFTS = (("centred on your range", z_work_mm * math.sqrt(r)),
                  ("moved down to end at your range", float(z_work_mm)))
        for area in AREA_RUNGS:
            for shift, z_far_try in SHIFTS:
                cand = _size_board(z_far_try, f, area, max_board_mm, w, h)
                if cand:
                    chosen, z_far, area_used = cand, z_far_try, area
                    rung = shift
                    if shift != SHIFTS[0][0]:
                        compromises.append(
                            "No printable board fills the frame enough at twice "
                            "your detection range, so the band was moved down to "
                            "end at it instead of straddling it.")
                    if area < TARGET_AREA:
                        compromises.append(
                            f"Board area relaxed from {TARGET_AREA:.0%} to "
                            f"{area:.0%} of the frame to keep it printable; "
                            f"corner noise rises accordingly.")
                    break
            if chosen:
                break
        if not chosen:
            return dict(feasible=False, f_px=f, z_work_mm=z_work_mm,
                        reason=(f"Even at the {MIN_GATE_AREA:.0%} focus-check floor, "
                                f"no printable board reaches {z_work_mm / 1000:.2f} m "
                                f"with a {hfov_deg:.0f} deg lens. Move the camera "
                                f"closer, use a narrower lens, or accept a much "
                                f"larger extrapolation."))
        z_near = z_far / r

    s_px_near = square_px(chosen["square_mm"], f, z_near)
    s_px_far = square_px(chosen["square_mm"], f, z_far)
    gc, gr = _grid_for(s_px_near, w, h)

    # Edge target: far enough in to be reachable, close enough to the border
    # to be worth asking for. The detector finds a board whose outer squares
    # hang off the frame, so this is not bounded by a whole square.
    edge = max(0.025 * w, 0.3 * s_px_far)

    cells = gc * gr
    floors = {
        "tilt bins": m["tilt_bins"] * m["views_per_bin"],
        "distance bins": m["dist_bins"] * m["views_per_bin"],
        "grid cells": math.ceil(cells * m["grid_min_views"] / 3.0),
        "corner observations": math.ceil(TARGET_OBSERVATIONS / chosen["corners"]),
    }
    min_images = max(floors.values())
    model, model_why = distortion_model(hfov_deg)
    # A model the operator stated outranks one inferred from the
    # field of view: the lens angle is a hint, the setting is not.
    # Reassigning model rather than introducing a name means the
    # settings dict and the report both follow without being found.
    if stated_model and stated_model != model:
        model_why = ("Using '" + str(stated_model) + "' as chosen. From the lens angle "
                "alone this would have suggested '" + str(model) + "' - "
                "worth a thought, but a stated model wins over a guess.")
        model = stated_model

    extrapolation = z_work_mm / z_far
    if extrapolation > 1.05:
        notes.append(
            f"Your detections sit {extrapolation:.1f}x past the far end of the "
            f"calibrated band. The model has no distance in it, so this is not "
            f"fatal, but anything the distortion model could not absorb is "
            f"fitted where you sampled. Validate at {z_work_mm / 1000:.2f} m with "
            f"a tape-measured Zactual rather than trusting the RMS.")
    if area_frac(chosen["cols"], chosen["rows"], s_px_far, w, h) < MIN_GATE_AREA:
        notes.append("At the far end the board is below the focus check's 4% "
                     "floor - run the focus check nearer, around the middle of "
                     "the band.")
    slots = cells * m["grid_min_views"]
    if 1.0 / slots <= 0.02:
        notes.append(
            f"This grid is {gc}x{gr} at {m['grid_min_views']} views = {slots} "
            f"cell-slots, so one slot moves the Grid bar by {100.0 / slots:.2f}%, "
            f"under the 2% a view must earn to be captured. patch_grid_gate.py "
            f"is required or the bar will stick a cell short.")
    notes.append(
        f"Focus the lens for {z_work_mm / 1000:.2f} m and do not touch it again, "
        f"during calibration or after. Check the band ends with the FOCUS button: "
        f"if sigma at {z_near / 1000:.2f} m is much worse than mid-band, the depth "
        f"of field does not cover the band and the near end should come in.")

    return dict(
        feasible=True, rung=rung, compromises=compromises, notes=notes,
        f_px=f, hfov_deg=hfov_deg, resolution=(w, h), mount=mount,
        z_work_mm=z_work_mm, z_near_mm=z_near, z_far_mm=z_far,
        extrapolation=extrapolation, area_used=area_used,
        board=chosen, square_px_near=s_px_near, square_px_far=s_px_far,
        board_area_far=area_frac(chosen["cols"], chosen["rows"], s_px_far, w, h),
        board_area_near=area_frac(chosen["cols"], chosen["rows"], s_px_near, w, h),
        settings=dict(
            pattern=(chosen["cols"], chosen["rows"]),
            square_mm=round(chosen["square_mm"], 1),
            model=model, hfov=hfov_deg,
            work_dist_mm=round((z_near * z_far) ** 0.5),
            min_images=min_images, max_images=min_images * 3,
            override_min=False,
            tilt_target=m["tilt_target"], tilt_bins=m["tilt_bins"],
            views_per_bin=m["views_per_bin"],
            dist_ratio=m["ratio"], dist_bins=m["dist_bins"],
            grid_cols=gc, grid_rows=gr, grid_min_views=m["grid_min_views"],
            edge_target_px=round(edge),
        ),
        floors=floors, model_why=model_why)


def report(p):
    if not p.get("feasible"):
        return f"NOT ACHIEVABLE\n\n  {p['reason']}"
    s, b = p["settings"], p["board"]
    L = []
    L.append(f"Detect at {p['z_work_mm'] / 1000:.2f} m   "
             f"{p['hfov_deg']:.0f} deg lens, {p['resolution'][0]}x{p['resolution'][1]}"
             f"   f = {p['f_px']:.0f} px   {p['mount']} camera")
    L.append("\u2500" * 52)
    L.append("")
    L.append(f"BOARD   {b['cols']}x{b['rows']} inner corners, "
             f"{b['square_mm']:.0f} mm squares")
    L.append(f"        print it {b['board_mm'][0]:.0f} x {b['board_mm'][1]:.0f} mm "
             f"({b['corners']} corners per view)")
    L.append("")
    L.append(f"HOLD IT {p['z_near_mm'] / 1000:.2f} m to {p['z_far_mm'] / 1000:.2f} m   "
             f"(ratio {s['dist_ratio']}, band {p['rung']})")
    L.append(f"        board fills {p['board_area_near'] * 100:.0f}% of the frame near, "
             f"{p['board_area_far'] * 100:.0f}% far")
    L.append(f"        a square is {p['square_px_near']:.0f} px near, "
             f"{p['square_px_far']:.0f} px far")
    L.append("")
    L.append("SETTINGS")
    for k, v in (("Pattern cols / rows", f"{s['pattern'][0]} / {s['pattern'][1]}"),
                 ("Square Size (mm)", s["square_mm"]),
                 ("Distortion Model", s["model"]),
                 ("Typical board distance (mm)", s["work_dist_mm"]),
                 ("Min Images", s["min_images"]),
                 ("Override Min Images", "off"),
                 ("Max Images", s["max_images"]),
                 ("Tilt Target deg", s["tilt_target"]),
                 ("Tilt Bins", s["tilt_bins"]),
                 ("Views / Bin", s["views_per_bin"]),
                 ("Distance Ratio", s["dist_ratio"]),
                 ("Dist Bins", s["dist_bins"]),
                 ("Grid Cols / Rows", f"{s['grid_cols']} / {s['grid_rows']}"),
                 ("Grid Min Views", s["grid_min_views"]),
                 ("Edge Target px", s["edge_target_px"])):
        L.append(f"   {k:<30}{v}")
    L.append("")
    L.append(f"   Min Images comes from the binding floor: "
             + ", ".join(f"{k} {v}" for k, v in sorted(
                 p["floors"].items(), key=lambda kv: -kv[1])))
    L.append(f"   {p['model_why']}")
    if p["compromises"]:
        L.append("")
        L.append("COMPROMISES")
        for c in dict.fromkeys(p["compromises"]):
            L.append("   - " + c)
    L.append("")
    L.append("NOTES")
    for n in p["notes"]:
        L.append("   - " + n)
    return "\n".join(L)


# --- edit these and run the file -----------------------------------------
DETECTION_RANGE_MM = 1500
HFOV_DEG = 105.0
RESOLUTION = (1600, 1200)
MOUNT = "fixed"                 # "fixed" or "handheld"
MY_BOARD = None                 # or (cols, rows, square_mm), e.g. (6, 4, 54.9)

if __name__ == "__main__":
    print(report(plan(DETECTION_RANGE_MM, HFOV_DEG, *RESOLUTION,
                      mount=MOUNT, board=MY_BOARD)))

# --- model respect patch applied ---
