"""
focus_estimator.py
==================

Slant-edge focus measurement on a checkerboard.

Every pair of adjacent inner corners on a checkerboard spans a black/white
boundary, so one detected board hands you a few hundred knife edges spread
across the field of view. For each one this module measures the Edge Spread
Function, fits a Gaussian Line Spread Function to it, and reports the
Gaussian's sigma in pixels. Small sigma = sharp.

Why fit the ESF instead of differentiating it
---------------------------------------------
The textbook route is ESF -> differentiate -> LSF -> fit a Gaussian. The
differentiation step amplifies sensor noise by the sampling frequency, and the
binning needed before it throws away sub-pixel information. If the LSF is a
Gaussian then the ESF is exactly

    ESF(x) = A + B * erf( (x - x0) / (sigma * sqrt(2)) )

so fitting that to the raw samples measures the same sigma with no
differentiation and no binning: every pixel contributes at its own true
sub-pixel distance from the edge. The binned LSF is still computed, but only
so a human can look at it (`pooled_lsf`), never to produce the number.

Why the edge has to be slanted
------------------------------
Sub-pixel resolution comes from the edge crossing the pixel grid at an angle:
each row of pixels samples the edge at a different sub-pixel phase, and
together they interleave into a finely sampled ESF. An edge exactly parallel
to a pixel axis samples the ESF only at 1 px intervals, which cannot resolve a
sigma below about half a pixel. `min_phase_bins` rejects those edges rather
than reporting a confident wrong answer.

What it reports
---------------
sigma_median      headline sharpness, in pixels
mtf50_median      the same thing as a frequency: for a Gaussian LSF,
                  MTF(f) = exp(-2 pi^2 sigma^2 f^2), so
                  MTF50 = sqrt(ln 2 / (2 pi^2)) / sigma = 0.18724 / sigma
                  in cycles/pixel. Nyquist is 0.5.
merit             0-100, linear in sigma between cfg.sigma_sharp and
                  cfg.sigma_soft. For the operator; engineers read sigma.
sigma_h / sigma_v blur across horizontal vs vertical edges. A gap means
                  astigmatism or motion blur, and motion blur has a direction.
sigma_centre /
sigma_outer       field curvature, or simply focused at the wrong distance.
tilt_grad         how fast sigma changes across the frame, px per 1000 px,
                  with a direction. Sensor or lens tilt - but see below.
depth_ratio       far/near square size, which is far/near DISTANCE. A board
                  that is not fronto-planar is itself at a range of
                  distances, so its blur varies for reasons that have
                  nothing to do with the lens. Above cfg.max_depth_ratio the
                  tilt and centre/outer numbers are flagged as unsafe.

Dependencies: numpy and cv2 only. erf and the Levenberg-Marquardt fit are
implemented here so the robot image does not need scipy.
"""

from __future__ import annotations

import math

import cv2
import numpy as np

# ---------------------------------------------------------------------------
# Gaussian LSF <-> MTF
#
# A Gaussian LSF of width sigma has MTF(f) = exp(-2 pi^2 sigma^2 f^2).
# Setting that to 0.5 and solving for f gives the constant below.
# ---------------------------------------------------------------------------
MTF50_K = math.sqrt(math.log(2.0) / (2.0 * math.pi ** 2))   # 0.187241...

# A box of one pixel has the same second moment as a Gaussian of this sigma,
# so no real sensor can measure below it however good the lens is. Useful as a
# sanity floor: a fit returning less than this is fitting noise.
PIXEL_APERTURE_SIGMA = 1.0 / math.sqrt(12.0)                # 0.288675...

# Board must fill this much of the frame for the focus gate to count.
MIN_GATE_COVER = 0.10


class FocusConfig:
    """Thresholds for the measurement. All lengths in pixels."""

    def __init__(self, **kw):
        # --- geometry of the sample window -------------------------------
        # Shortest square side worth measuring. Below this there is not enough
        # room either side of the edge to see the plateaus, and the board is
        # too far away for the result to mean much anyway.
        self.min_edge_px = 12.0
        # Skip this fraction of the segment at each end. Near a corner the
        # diagonally opposite square intrudes and the edge is not a straight
        # step any more.
        self.margin_frac = 0.22
        # How far either side of the edge to sample, as a fraction of the
        # square side. Must stay clear of the next parallel edge one square
        # away, hence well under 0.5.
        self.normal_frac = 0.35
        self.normal_max_px = 10.0

        # --- per-edge quality gates --------------------------------------
        # Minimum black-to-white step, in DN. Low contrast makes sigma noisy.
        self.min_contrast = 25.0
        # Clipping, as the fraction of samples in this window pinned to 0 or
        # 255. A truncated plateau flattens the shoulder of the erf and the
        # fit absorbs that as a narrower transition, so sigma reads LOW: an
        # overexposed soft lens reports as sharp, which is the one error this
        # tool must not make.
        #
        # Measured on synthetic edges, true sigma 1.528 px, by driving the
        # white square past full scale (clip_frac is the median over edges):
        #
        #     white level   clip_frac   sigma     error
        #       <= 250        0.000     1.530    +0.003    fine
        #          255        0.143     1.528    +0.001    fine
        #          265        0.369     1.432    -0.096    -6%
        #          280        0.402     1.322    -0.206    -13%
        #          320        0.442     1.146    -0.381    -25%
        #          600        0.521     0.794    -0.734    -48%
        #
        # A plateau that merely touches the rail is harmless; one that has
        # been truncated is not, and the gap between the two is wide. Hence
        # 0.25, in the middle of it. Note what does NOT work: gating on
        # brightness (a 95th percentile over 250) rejected every edge of a
        # perfectly good frame, because a well-exposed white square is
        # supposed to sit near the top of the range.
        self.max_clip_frac = 0.25
        self.rail_high = 254.5
        self.rail_low = 0.5
        # Sub-pixel phase coverage, out of 10 bins across one pixel.
        #
        # Effectively OFF, and deliberately. A slanted edge is required by the
        # CLASSICAL ISO 12233 method, which bins samples into sub-pixel bins
        # and needs phase diversity to populate them. This module does not
        # bin: it least-squares a five-parameter model onto every sample at
        # its own distance, which stays well conditioned on about twenty
        # distinct integer distances with about twenty samples each. Measured
        # on a board set exactly square to the pixel grid - one phase bin, the
        # worst case there is - sigma came back within 0.012 px of truth from
        # 0.29 px (the sensor floor) all the way to 3 px. A board clamped on a
        # stand is a perfectly good focus target.
        self.min_phase_bins = 1
        # Fit residual as a fraction of the edge step. With the edge tilt
        # fitted (see fit_erf_esf) a clean edge sits at about 1.1% whatever
        # the corner accuracy, so this is now free to mean one thing only: the
        # edge is not the shape a lens blur makes. Unsharp masking, measured:
        #
        #     misfit    sigma reads
        #      1.1%        correct
        #      1.7%        10% low
        #      2.3%        18% low
        #      3.8%        28% low
        #      5.6%        36% low
        #     13.5%        57% low
        #
        # Rejecting at 10% was throwing away edges whose sigma was still
        # within a few percent - all it really caught was corner error, which
        # is now fitted rather than punished. So the gate moves out to where
        # the model is genuinely meaningless, and anything above warn_misfit
        # is reported with the bias called out instead of silently discarded.
        self.max_misfit = 0.25
        self.warn_misfit = 0.02
        # Sigma outside this range is not a believable lens blur.
        self.sigma_min = 0.20
        self.sigma_max = 6.0

        # --- scoring ------------------------------------------------------
        self.sigma_sharp = 0.60     # merit 100
        self.sigma_soft = 2.00      # merit 0
        # Board obliquity above which the spatial diagnostics are unsafe,
        # expressed as the ratio of the largest to smallest square side -
        # which is the ratio of the farthest to nearest distance.
        self.max_depth_ratio = 1.25
        # Fraction of the field radius counted as "centre" and "outer".
        self.centre_frac = 0.40
        self.outer_frac = 0.75

        for k, v in kw.items():
            if not hasattr(self, k):
                raise TypeError(f"unknown FocusConfig option: {k!r}")
            setattr(self, k, int(v) if k == "min_phase_bins" else float(v))


# ---------------------------------------------------------------------------
# erf, vectorised, without scipy
# ---------------------------------------------------------------------------

def _erf(x):
    """
    Abramowitz & Stegun 7.1.26. Maximum absolute error 1.5e-7, which is four
    orders of magnitude below the noise on any real ESF sample.

    math.erf is exact but scalar-only, and np.vectorize over a few hundred
    thousand samples is far too slow to run on a button press.
    """
    x = np.asarray(x, dtype=np.float64)
    sign = np.sign(x)
    ax = np.abs(x)
    t = 1.0 / (1.0 + 0.3275911 * ax)
    y = 1.0 - (((((1.061405429 * t - 1.453152027) * t) + 1.421413741)
                * t - 0.284496736) * t + 0.254829592) * t * np.exp(-ax * ax)
    return sign * y


_TWO_OVER_SQRT_PI = 2.0 / math.sqrt(math.pi)
_SQRT2 = math.sqrt(2.0)


def _esf_model(p, x, s):
    """
    ESF(x, s) = A + B * erf((x - x0 - a*s) / (sigma * sqrt(2)))

    `x` is distance across the edge, `s` distance ALONG it, and `a` the edge's
    tilt relative to the straight chord drawn between the two detected
    corners. See fit_erf_esf for why that fifth parameter is not optional.
    """
    A, B, x0, sg, a = p
    return A + B * _erf((x - x0 - a * s) / (sg * _SQRT2))


def _esf_jac(p, x, s):
    """Analytic Jacobian. d/dx erf is a clean Gaussian, so this is exact."""
    A, B, x0, sg, a = p
    u = (x - x0 - a * s) / (sg * _SQRT2)
    g = _TWO_OVER_SQRT_PI * np.exp(-u * u)          # d erf(u) / du
    J = np.empty((x.size, 5), dtype=np.float64)
    J[:, 0] = 1.0                                    # dA
    J[:, 1] = _erf(u)                                # dB
    J[:, 2] = -B * g / (sg * _SQRT2)                 # dx0
    J[:, 3] = -B * g * u / sg                        # dsigma
    J[:, 4] = J[:, 2] * s                            # da
    return J


def fit_erf_esf(x, y, s=None, sigma0=1.0, max_iter=80):
    """
    Levenberg-Marquardt fit of the erf ESF to scattered samples.

    Returns (params, rms_residual, converged) with
    params = [A, B, x0, sigma, tilt]. sigma is returned positive; B carries the
    edge polarity (dark-to-light along the normal, or the other way round).

    Why the tilt parameter exists
    -----------------------------
    The sample window is laid out along the straight chord between two detected
    inner corners, but the real edge only follows that chord as accurately as
    the corners were located. Half a degree of disagreement moves the edge
    across the window from one end to the other, and with a single position
    parameter that drift has nowhere to go but the residual. Measured on
    synthetic boards at a true sigma of 1.04 px, perturbing the corners:

        corner error   misfit (single x0)   sigma error
            0.5 px           2.2%             +0.008
            1.0 px           3.7%             +0.015
            2.0 px           8.2%             +0.066
            4.0 px          12.2%             +0.136

    sigma stays usable throughout, but the misfit climbs past any sane
    rejection threshold and throws those edges away. Fitting the tilt absorbs
    the drift where it belongs, as geometry rather than noise.

    Hand-rolled rather than scipy.optimize.curve_fit so the robot image keeps
    its three dependencies.
    """
    x = np.asarray(x, dtype=np.float64).ravel()
    y = np.asarray(y, dtype=np.float64).ravel()
    s = (np.zeros_like(x) if s is None
         else np.asarray(s, dtype=np.float64).ravel())
    if x.size < 12:
        return None, float("inf"), False
    # Centre and scale the along-edge coordinate so `a` is a pure slope and the
    # two position columns of the Jacobian stay comparable in magnitude.
    s = s - s.mean()
    s_scale = max(float(np.abs(s).max()), 1e-9)
    s = s / s_scale

    lo, hi = float(np.percentile(y, 5)), float(np.percentile(y, 95))
    A0 = 0.5 * (hi + lo)
    B0 = 0.5 * (hi - lo)
    if B0 <= 1e-9:
        return None, float("inf"), False

    # Polarity from the sign of the correlation between distance and
    # intensity: a positive slope means it brightens along the normal.
    sx, sy = x.std(), y.std()
    if sx > 1e-9 and sy > 1e-9:
        if float(np.mean((x - x.mean()) * (y - y.mean())) / (sx * sy)) < 0.0:
            B0 = -B0

    p = np.array([A0, B0, 0.0, max(sigma0, 0.3), 0.0], dtype=np.float64)
    lam = 1e-3
    r = _esf_model(p, x, s) - y
    cost = float(r @ r)

    for _ in range(max_iter):
        J = _esf_jac(p, x, s)
        JTJ = J.T @ J
        g = J.T @ r
        improved = False
        for _ in range(12):                 # lambda search
            try:
                step = np.linalg.solve(JTJ + lam * np.diag(np.diag(JTJ) + 1e-12), -g)
            except np.linalg.LinAlgError:
                lam *= 10.0
                continue
            q = p + step
            q[3] = abs(q[3])                # sigma is a width, not a signed offset
            if not np.isfinite(q).all() or q[3] < 1e-3:
                lam *= 10.0
                continue
            rq = _esf_model(q, x, s) - y
            cq = float(rq @ rq)
            if cq < cost:
                p, r, cost = q, rq, cq
                lam = max(lam * 0.3, 1e-12)
                improved = True
                break
            lam *= 10.0
        if not improved:
            break
        if np.linalg.norm(step) < 1e-7:
            break

    rms = math.sqrt(cost / x.size)
    converged = bool(np.isfinite(p).all() and p[3] > 1e-3)
    p[3] = abs(p[3])
    p[4] = p[4] / s_scale            # back into px of drift per px along the edge
    return p, rms, converged


# ---------------------------------------------------------------------------
# One edge
# ---------------------------------------------------------------------------

class EdgeFit:
    """One checkerboard edge, measured or rejected with a reason."""

    __slots__ = ("p0", "p1", "mid", "length", "orient", "sigma", "mtf50",
                 "contrast", "misfit", "phase_bins", "n", "ok", "reason",
                 "dist", "val", "A", "B", "x0", "clip_frac", "tilt", "max_frac")

    def __init__(self, p0, p1, orient):
        self.p0 = np.asarray(p0, dtype=np.float64)
        self.p1 = np.asarray(p1, dtype=np.float64)
        self.mid = 0.5 * (self.p0 + self.p1)
        self.length = float(np.linalg.norm(self.p1 - self.p0))
        self.orient = orient            # "h" = edge runs horizontally
        self.max_frac = None            # cap on the sampling width (fraction of length)
        self.sigma = float("nan")
        self.mtf50 = float("nan")
        self.contrast = 0.0
        self.misfit = float("inf")
        self.clip_frac = 0.0
        self.phase_bins = 0
        self.n = 0
        self.ok = False
        self.reason = ""
        self.dist = None                # sub-pixel distances, for the plot
        self.val = None                 # matching intensities
        self.A = self.B = self.x0 = self.tilt = float("nan")


def _measure_edge(gray, edge, cfg):
    """
    Sample one edge and fit it. Mutates and returns `edge`.

    Samples are real pixels at their own sub-pixel distance from the edge
    line - no interpolation anywhere, because bilinear interpolation is itself
    a blur (a triangular filter, sigma ~ 0.41 px) and would inflate every
    reading.
    """
    L = edge.length
    if L < cfg.min_edge_px:
        edge.reason = "square too small"
        return edge

    t = (edge.p1 - edge.p0) / L                 # along the edge
    n = np.array([-t[1], t[0]])                 # across it
    half_len = 0.5 * L * (1.0 - 2.0 * cfg.margin_frac)
    half_wid = min(cfg.normal_frac * L, cfg.normal_max_px)
    if edge.max_frac:
        half_wid = min(half_wid, edge.max_frac * L)
    if half_wid < 2.0 or half_len < 2.0:
        edge.reason = "no room to sample"
        return edge

    # Integer bounding box of the sample window, clipped to the image.
    H, W = gray.shape[:2]
    corners = np.array([edge.mid + a * half_len * t + b * half_wid * n
                        for a in (-1.0, 1.0) for b in (-1.0, 1.0)])
    x_lo = max(0, int(math.floor(corners[:, 0].min())) - 1)
    x_hi = min(W - 1, int(math.ceil(corners[:, 0].max())) + 1)
    y_lo = max(0, int(math.floor(corners[:, 1].min())) - 1)
    y_hi = min(H - 1, int(math.ceil(corners[:, 1].max())) + 1)
    if x_hi - x_lo < 3 or y_hi - y_lo < 3:
        edge.reason = "window off image"
        return edge

    ys, xs = np.mgrid[y_lo:y_hi + 1, x_lo:x_hi + 1]
    dx = xs - edge.mid[0]
    dy = ys - edge.mid[1]
    along = dx * t[0] + dy * t[1]
    across = dx * n[0] + dy * n[1]

    keep = (np.abs(along) <= half_len) & (np.abs(across) <= half_wid)
    if keep.sum() < 24:
        edge.reason = "too few samples"
        return edge

    d = across[keep].astype(np.float64)
    a_s = along[keep].astype(np.float64)
    v = gray[ys[keep], xs[keep]].astype(np.float64)
    edge.n = int(d.size)

    # Sub-pixel phase coverage. An axis-aligned edge lands every sample on the
    # same handful of distances and cannot resolve a sharp sigma, whatever the
    # fit reports.
    phase = np.mod(d, 1.0)
    edge.phase_bins = int(np.unique(np.clip((phase * 10).astype(int), 0, 9)).size)
    if edge.phase_bins < cfg.min_phase_bins:
        edge.reason = f"edge too axis-aligned ({edge.phase_bins}/10 phases)"
        return edge

    lo, hi = float(np.percentile(v, 5)), float(np.percentile(v, 95))
    edge.contrast = hi - lo
    if edge.contrast < cfg.min_contrast:
        edge.reason = f"low contrast ({edge.contrast:.0f} DN)"
        return edge

    # Clipping: how much of this window is pinned at a rail. See the note on
    # max_clip_frac - a plateau that merely touches the rail is fine, one that
    # has been truncated eats into the transition and biases sigma low.
    edge.clip_frac = float(np.mean((v >= cfg.rail_high) | (v <= cfg.rail_low)))
    if edge.clip_frac > cfg.max_clip_frac:
        side = "highlight" if np.mean(v >= cfg.rail_high) > np.mean(v <= cfg.rail_low) else "shadow"
        edge.reason = (f"{side} clipped ({100 * edge.clip_frac:.0f}% of window "
                       "pinned - sigma would read falsely sharp)")
        return edge

    p, rms, converged = fit_erf_esf(d, v, a_s, sigma0=1.0)
    if not converged or p is None:
        edge.reason = "fit did not converge"
        return edge

    A, B, x0, sg, tilt = p
    edge.A, edge.B, edge.x0 = float(A), float(B), float(x0)
    edge.tilt = float(tilt)
    edge.misfit = float(rms / max(abs(B), 1e-9))
    if edge.misfit > cfg.max_misfit:
        edge.reason = f"poor fit (residual {100 * edge.misfit:.0f}% of step)"
        return edge
    if not (cfg.sigma_min <= sg <= cfg.sigma_max):
        edge.reason = f"sigma out of range ({sg:.2f} px)"
        return edge
    # x0 is the fitted edge position relative to the corner-to-corner line. A
    # large offset means the lattice and the real edge disagree, so this is
    # probably not the edge we think it is.
    if abs(x0) > 0.5 * half_wid:
        edge.reason = f"edge off-centre by {x0:.1f} px"
        return edge

    edge.sigma = float(sg)
    edge.mtf50 = MTF50_K / float(sg)
    # Recentred on the FITTED edge line, tilt included, so pooled samples
    # from a slightly mis-aimed chord still stack on top of each other.
    edge.dist = d - x0 - edge.tilt * (a_s - a_s.mean())
    edge.val = v
    edge.ok = True
    edge.reason = "ok"
    return edge


# ---------------------------------------------------------------------------
# Whole board
# ---------------------------------------------------------------------------

class FocusResult:
    """Everything the estimator found. `ok` False means no usable edges."""

    def __init__(self):
        self.ok = False
        self.edges = []
        self.n_total = 0
        self.n_used = 0
        self.image_size = (0, 0)
        self.sigma_median = float("nan")
        self.sigma_p10 = float("nan")
        self.sigma_p90 = float("nan")
        self.mtf50_median = float("nan")
        self.merit = 0.0
        self.verdict = "no measurement"
        self.sigma_h = float("nan")
        self.sigma_v = float("nan")
        self.sigma_centre = float("nan")
        self.sigma_outer = float("nan")
        self.tilt_grad = float("nan")       # px of sigma per 1000 px
        self.tilt_dir = float("nan")        # degrees, 0 = +x, 90 = +y (down)
        self.depth_ratio = float("nan")
        self.board_cover = float("nan")     # board bbox area / image area
        self.spatial_ok = False
        self.warnings = []
        self.rejects = {}                   # reason -> count
        self.pooled_lsf = None              # (centres, lsf, sigma) for plotting


# Below this gradient the plane fit is fitting noise, and its direction is
# meaningless: an operator told the blur "drifts toward -52 degrees" will go
# looking for a tilt that is not there. Reported as a direction only above it.
MIN_MEANINGFUL_TILT = 0.05      # px of sigma per 1000 px


def _has_tilt_dir(res):
    return (math.isfinite(res.tilt_grad) and res.tilt_grad >= MIN_MEANINGFUL_TILT
            and math.isfinite(res.tilt_dir))


def _advice(res):
    """
    What to actually do about it, chosen by the commonest rejection reason.

    Generic advice is worse than none: telling an operator to move the board
    closer when the real problem is that the board is square to the pixel grid
    sends them in a circle.
    """
    if not res.rejects:
        return "no edges were found on the board at all"
    reason = max(res.rejects.items(), key=lambda kv: kv[1])[0]
    return {
        "square too small":
            "the squares are too small in the image - move the board closer, "
            "or use a board with larger squares",
        "edge too axis-aligned":
            "the board is square to the pixel grid - rotate it a few degrees "
            "in its own plane and press FOCUS again",
        "low contrast":
            "not enough black-to-white step - raise the light on the board, "
            "or increase exposure",
        "highlight clipped":
            "the board is overexposed and the clipped highlights would make "
            "the lens look sharper than it is - reduce exposure or gain until "
            "the white squares sit below 250 DN",
        "shadow clipped":
            "the board is underexposed and the crushed blacks would make the "
            "lens look sharper than it is - raise exposure or add light",
        "poor fit":
            "the edges are nowhere near the shape a lens blur makes - turn "
            "off in-camera sharpening, and if the stream is MJPEG try YUYV, "
            "since JPEG ringing around an edge looks the same way",
        "fit did not converge":
            "the edge profiles could not be fitted - check the board is flat "
            "and in one piece",
        "sigma out of range":
            "the measured blur is outside the believable range - check the "
            "board is flat and the frame is not smeared by motion",
        "edge off-centre":
            "the detected corners do not line up with the real edges - "
            "re-check the board size setting (inner corners, not squares)",
        "window off image":
            "the board runs off the frame - bring it fully inside",
        "no room to sample":
            "the squares are too small to sample either side of an edge",
        "too few samples":
            "the squares are too small to sample either side of an edge",
    }.get(reason, f"most edges were rejected because: {reason}")


def _merit(sigma, cfg):
    if not math.isfinite(sigma):
        return 0.0
    t = (sigma - cfg.sigma_sharp) / max(cfg.sigma_soft - cfg.sigma_sharp, 1e-9)
    return float(100.0 * min(max(1.0 - t, 0.0), 1.0))


def _verdict(merit):
    if merit >= 85.0:
        return "SHARP"
    if merit >= 60.0:
        return "ACCEPTABLE"
    if merit >= 35.0:
        return "SOFT - refocus"
    return "BADLY OUT OF FOCUS"


def _pool_lsf(edges, bin_w=0.25, span=5.0):
    """
    Pooled empirical LSF, for display only.

    Every usable edge's samples are normalised to a unit step and stacked on a
    common axis, binned, and differenced. The number in the report comes from
    the per-edge erf fits; this exists so a human can see that the fits
    describe the data, and how much the field of view disagrees with itself.
    """
    ds, vs = [], []
    for e in edges:
        if not e.ok or e.dist is None or abs(e.B) < 1e-9:
            continue
        ds.append(e.dist)
        vs.append(np.sign(e.B) * (e.val - e.A) / abs(e.B))   # -> about -1..+1
    if not ds:
        return None
    d = np.concatenate(ds)
    v = np.concatenate(vs)
    keep = np.abs(d) <= span
    d, v = d[keep], v[keep]
    if d.size < 50:
        return None

    nb = int(2 * span / bin_w)
    idx = np.clip(((d + span) / bin_w).astype(int), 0, nb - 1)
    tot = np.bincount(idx, weights=v, minlength=nb)
    cnt = np.bincount(idx, minlength=nb).astype(np.float64)
    good = cnt >= 3
    if good.sum() < 8:
        return None
    centres = (np.arange(nb) + 0.5) * bin_w - span
    esf = np.full(nb, np.nan)
    esf[good] = tot[good] / cnt[good]

    # Difference only across neighbouring populated bins.
    lsf = np.full(nb, np.nan)
    ok = np.where(good)[0]
    for i in ok[1:-1]:
        if good[i - 1] and good[i + 1]:
            lsf[i] = (esf[i + 1] - esf[i - 1]) / (2 * bin_w)
    return centres, lsf


def estimate_focus(gray, corners, board_size, cfg=None, edges=None, across_frac=None):
    """
    Measure focus from one detected checkerboard.

    gray        full-resolution single-channel frame. Must be the raw frame:
                anything drawn on it, and any resize, changes the answer.
    corners     (N,1,2) or (N,2) sub-pixel inner corners in OpenCV's order,
                exactly as findChessboardCorners* returns them.
    board_size  (cols, rows) inner corners, the same tuple passed to the
                detector.
    edges       optional [(i, j, "h"|"v"), ...] point-index pairs that are real
                black/white edges (marker boards). Default: every neighbouring
                pair, as on a checkerboard.
    across_frac optional cap on how far across an edge to sample, as a
                fraction of its length - so a marker's inner bits, or a
                ChArUco marker in the white square, stay out of the window.
    """
    cfg = cfg or FocusConfig()
    res = FocusResult()

    if gray is None or gray.ndim != 2:
        res.warnings.append("need a single-channel frame")
        return res
    H, W = gray.shape[:2]
    res.image_size = (W, H)

    cols, rows = int(board_size[0]), int(board_size[1])
    pts = np.asarray(corners, dtype=np.float64).reshape(-1, 2)
    if pts.shape[0] != cols * rows:
        res.warnings.append(f"expected {cols * rows} corners, got {pts.shape[0]}")
        return res
    lat = pts.reshape(rows, cols, 2)

    # Every adjacent pair of inner corners spans a black/white boundary:
    # squares sharing an edge always have opposite colours.
    spec = edges
    edges = []
    if spec is not None:
        for i, j, orient in spec:
            edges.append(EdgeFit(pts[i], pts[j], orient))
    else:
        for r in range(rows):
            for c in range(cols - 1):
                edges.append(EdgeFit(lat[r, c], lat[r, c + 1], "h"))
        for c in range(cols):
            for r in range(rows - 1):
                edges.append(EdgeFit(lat[r, c], lat[r + 1, c], "v"))
    if across_frac:
        for e in edges:
            e.max_frac = float(across_frac)
    res.n_total = len(edges)

    for e in edges:
        _measure_edge(gray, e, cfg)
    res.edges = edges

    used = [e for e in edges if e.ok]
    res.n_used = len(used)
    for e in edges:
        if not e.ok:
            key = e.reason.split("(")[0].strip() or "rejected"
            res.rejects[key] = res.rejects.get(key, 0) + 1

    # How much of the frame the board covers, and how oblique it is. Square
    # side is inversely proportional to distance, so the spread of side
    # lengths IS the spread of distances across the board.
    lens = np.array([e.length for e in edges if e.length > 1.0])
    if lens.size:
        res.depth_ratio = float(np.percentile(lens, 95) / max(np.percentile(lens, 5), 1e-9))
    bb_w = float(pts[:, 0].max() - pts[:, 0].min())
    bb_h = float(pts[:, 1].max() - pts[:, 1].min())
    res.board_cover = float((bb_w * bb_h) / max(W * H, 1))

    if res.n_used < 6:
        res.warnings.append(
            f"only {res.n_used} of {res.n_total} edges were usable")
        res.warnings.append(_advice(res))
        return res

    sig = np.array([e.sigma for e in used])
    res.sigma_median = float(np.median(sig))
    res.sigma_p10 = float(np.percentile(sig, 10))
    res.sigma_p90 = float(np.percentile(sig, 90))
    res.mtf50_median = MTF50_K / res.sigma_median
    res.merit = _merit(res.sigma_median, cfg)
    res.verdict = _verdict(res.merit)
    res.ok = True

    # Horizontal edges are blurred by the VERTICAL component of the PSF and
    # vice versa, so a gap between these two is astigmatism or motion blur.
    sh = [e.sigma for e in used if e.orient == "h"]
    sv = [e.sigma for e in used if e.orient == "v"]
    if len(sh) >= 3:
        res.sigma_h = float(np.median(sh))
    if len(sv) >= 3:
        res.sigma_v = float(np.median(sv))

    # Spatial diagnostics only mean something on a fronto-planar board: a
    # tilted board is itself at a range of distances, and that alone would
    # produce a sigma gradient with a perfectly good lens.
    res.spatial_ok = bool(math.isfinite(res.depth_ratio)
                          and res.depth_ratio <= cfg.max_depth_ratio)

    cx, cy = W / 2.0, H / 2.0
    rmax = math.hypot(cx, cy)
    rad = np.array([math.hypot(e.mid[0] - cx, e.mid[1] - cy) / rmax for e in used])
    inner = sig[rad <= cfg.centre_frac]
    outer = sig[rad >= cfg.outer_frac]
    if inner.size >= 3:
        res.sigma_centre = float(np.median(inner))
    if outer.size >= 3:
        res.sigma_outer = float(np.median(outer))

    # Plane fit sigma = a + b*x + c*y. The gradient is a tilt indicator.
    if res.n_used >= 12:
        X = np.column_stack([np.ones(len(used)),
                             np.array([e.mid[0] for e in used]) - cx,
                             np.array([e.mid[1] for e in used]) - cy])
        try:
            coef, *_ = np.linalg.lstsq(X, sig, rcond=None)
            gx, gy = float(coef[1]), float(coef[2])
            res.tilt_grad = 1000.0 * math.hypot(gx, gy)
            res.tilt_dir = math.degrees(math.atan2(gy, gx))
        except np.linalg.LinAlgError:
            pass

    res.pooled_lsf = _pool_lsf(used)

    # --- warnings ------------------------------------------------------
    if res.board_cover < 0.10:
        res.warnings.append(
            f"board covers only {100 * res.board_cover:.0f}% of the frame - "
            "this measures the centre, not the field")
    if not res.spatial_ok:
        res.warnings.append(
            f"board is not fronto-planar (far/near distance about "
            f"{res.depth_ratio:.2f}x) - the tilt and centre/corner numbers "
            "below are board tilt as much as lens tilt")
    if math.isfinite(res.sigma_h) and math.isfinite(res.sigma_v):
        a, b = res.sigma_h, res.sigma_v
        if max(a, b) / max(min(a, b), 1e-9) >= 1.35:
            softer = "horizontal" if a > b else "vertical"
            res.warnings.append(
                f"{softer} edges are {max(a, b) / min(a, b):.2f}x softer than "
                "the others - astigmatism, or motion blur during the grab")
    if res.spatial_ok and math.isfinite(res.sigma_centre) and math.isfinite(res.sigma_outer):
        if res.sigma_outer / max(res.sigma_centre, 1e-9) >= 1.5:
            res.warnings.append(
                "corners are much softer than the centre - field curvature, "
                "or stopped down too far open")
        elif res.sigma_centre / max(res.sigma_outer, 1e-9) >= 1.5:
            res.warnings.append(
                "centre is softer than the corners - focused past the board")
    if res.spatial_ok and _has_tilt_dir(res) and res.tilt_grad >= 0.35:
        res.warnings.append(
            f"sigma drifts {res.tilt_grad:.2f} px per 1000 px toward "
            f"{res.tilt_dir:+.0f}deg - check for sensor or lens tilt")
    mis = np.median([e.misfit for e in used]) if used else float("nan")
    if math.isfinite(mis) and mis > cfg.warn_misfit:
        res.warnings.append(
            f"edge profiles are {100 * mis:.1f}% off the shape a lens blur "
            "makes, so sigma is probably reading LOW - suspect sharpening or "
            "a tone curve in the ISP, or JPEG ringing. On synthetic edges 2% "
            "corresponds to about 15% low and 5% to about 35% low. Turn "
            "in-camera sharpening off and measure again")
    if res.sigma_median <= PIXEL_APERTURE_SIGMA * 1.05:
        res.warnings.append(
            f"sigma {res.sigma_median:.2f} px is at the one-pixel-aperture "
            f"floor ({PIXEL_APERTURE_SIGMA:.2f} px) - the lens out-resolves "
            "the sensor, or the image has been sharpened in the ISP")
    if res.n_used < 0.3 * res.n_total:
        res.warnings.append(
            f"only {res.n_used} of {res.n_total} edges were usable - "
            + _advice(res))
    return res


def gate_check(res, need, cfg=None, min_cover=None):
    """
    The focus gate's decision, as (passed, why): the board must cover enough
    of the frame and the merit must reach `need`.

    `min_cover` overrides MIN_GATE_COVER. The caller passes the coverage the
    board has at the far end of its planned band, so that holding it where
    the plan said to hold it is never refused - the fixed constant used to
    sit above that far end and reject exactly that.
    """
    need = float(need)
    if not res.ok:
        return False, (res.warnings[-1][:84] if res.warnings
                       else "No usable edges on the board.")
    floor = MIN_GATE_COVER if min_cover is None else float(min_cover)
    if res.board_cover < floor:
        return False, (f"Board fills only {100 * res.board_cover:.0f}% of the frame "
                       f"({100 * floor:.0f}% needed) - bring it closer so this "
                       f"measures the lens, not a corner of it.")
    if res.merit < need:
        return False, (f"sigma {res.sigma_median:.2f} px. Adjust the focus ring and "
                       "measure again; keep the setting with the smallest sigma.")
    return True, ""


# ---------------------------------------------------------------------------
# Report text
# ---------------------------------------------------------------------------

def report_lines(res, cfg=None):
    """The printed report. Goes to stdout and into the browser results panel."""
    cfg = cfg or FocusConfig()
    L = []
    L.append("=" * 62)
    L.append("  FOCUS ESTIMATE  (slant-edge LSF on the checkerboard)")
    L.append("=" * 62)
    if not res.ok:
        L.append("")
        L.append("  No usable measurement.")
        for w in res.warnings:
            L.append(f"  [!] {w}")
        if res.rejects:
            L.append("")
            L.append("  Edges rejected:")
            for k, v in sorted(res.rejects.items(), key=lambda kv: -kv[1]):
                L.append(f"    {v:4d}  {k}")
        return L

    L.append("")
    L.append(f"  Focus merit     {res.merit:5.1f} / 100     {res.verdict}")
    L.append(f"  LSF sigma       {res.sigma_median:5.2f} px   "
             f"(10-90%: {res.sigma_p10:.2f} - {res.sigma_p90:.2f})")
    L.append(f"  MTF50           {res.mtf50_median:5.3f} cyc/px  "
             f"({100 * res.mtf50_median / 0.5:.0f}% of Nyquist)")
    L.append(f"  Edges used      {res.n_used} of {res.n_total}")
    L.append("")
    L.append(f"  Scale: sigma {cfg.sigma_sharp:.2f} px = 100, "
             f"{cfg.sigma_soft:.2f} px = 0.  Sensor floor "
             f"{PIXEL_APERTURE_SIGMA:.2f} px (1 px aperture).")
    L.append("")
    L.append("  Breakdown")
    L.append("  ---------")
    if math.isfinite(res.sigma_h) and math.isfinite(res.sigma_v):
        L.append(f"    horizontal edges   {res.sigma_h:5.2f} px   "
                 "(vertical blur)")
        L.append(f"    vertical edges     {res.sigma_v:5.2f} px   "
                 "(horizontal blur)")
    if math.isfinite(res.sigma_centre):
        L.append(f"    centre {100 * (cfg.centre_frac):.0f}% radius   "
                 f"{res.sigma_centre:5.2f} px")
    if math.isfinite(res.sigma_outer):
        L.append(f"    outer  {100 * (cfg.outer_frac):.0f}%+ radius  "
                 f"{res.sigma_outer:5.2f} px")
    if math.isfinite(res.tilt_grad):
        L.append(f"    across the frame   {res.tilt_grad:5.2f} px / 1000 px"
                 + (f" toward {res.tilt_dir:+.0f}deg" if _has_tilt_dir(res)
                    else "  (flat - no direction)"))
    L.append(f"    board coverage     {100 * res.board_cover:5.1f}% of frame")
    L.append(f"    board obliquity    {res.depth_ratio:5.2f}x far/near "
             + ("(fronto-planar enough)" if res.spatial_ok else "(TOO OBLIQUE)"))

    if res.warnings:
        L.append("")
        L.append("  Notes")
        L.append("  -----")
        for w in res.warnings:
            L.append(f"    [!] {w}")

    if res.rejects:
        L.append("")
        L.append("  Edges rejected")
        L.append("  --------------")
        for k, v in sorted(res.rejects.items(), key=lambda kv: -kv[1]):
            L.append(f"    {v:4d}  {k}")

    L.append("")
    L.append("  How to use this: step the focus ring, press FOCUS again, and")
    L.append("  keep the setting with the smallest sigma. One reading on its")
    L.append("  own only tells you whether it is obviously soft.")
    return L


# ---------------------------------------------------------------------------
# Overlay
# ---------------------------------------------------------------------------

def _sigma_colour(sigma, cfg):
    """Green (sharp) through yellow to red (soft), in BGR."""
    t = (sigma - cfg.sigma_sharp) / max(cfg.sigma_soft - cfg.sigma_sharp, 1e-9)
    t = min(max(t, 0.0), 1.0)
    return (60, int(255 * min(1.0, 2.0 * (1.0 - t))), int(255 * min(1.0, 2.0 * t)))


def _panel(img, x0, y0, x1, y1, alpha=0.72):
    x0, y0 = max(0, x0), max(0, y0)
    x1, y1 = min(img.shape[1], x1), min(img.shape[0], y1)
    if x1 <= x0 or y1 <= y0:
        return
    roi = img[y0:y1, x0:x1]
    img[y0:y1, x0:x1] = cv2.addWeighted(roi, 1.0 - alpha,
                                        np.zeros_like(roi), alpha, 0)


def _draw_lsf_plot(img, res, cfg, x0, y0, w, h):
    """
    The pooled LSF with the fitted Gaussian on top, drawn with cv2 primitives.

    Worth the space: it is the difference between trusting a number and seeing
    that the model actually describes the data. A pooled LSF wider than the
    Gaussian means the field of view disagrees with itself; a lumpy or skewed
    one means the erf model is the wrong shape here, which usually means the
    camera is applying a tone curve or sharpening.
    """
    if res.pooled_lsf is None:
        return
    centres, lsf = res.pooled_lsf
    good = np.isfinite(lsf)
    if good.sum() < 6:
        return

    _panel(img, x0, y0, x0 + w, y0 + h, alpha=0.78)
    cv2.rectangle(img, (x0, y0), (x0 + w, y0 + h), (90, 90, 90), 1)

    span = float(np.abs(centres[good]).max())
    peak = float(np.nanmax(lsf[good]))
    if peak <= 1e-9:
        return
    pad = 18

    def px(u, val):
        return (int(x0 + pad + (u + span) / (2 * span) * (w - 2 * pad)),
                int(y0 + h - pad - (val / peak) * (h - 2 * pad - 14)))

    cv2.line(img, px(-span, 0), px(span, 0), (110, 110, 110), 1)
    cv2.line(img, px(0, 0), px(0, 1.05), (110, 110, 110), 1)

    # fitted Gaussian at the median sigma
    sg = res.sigma_median
    gx = np.linspace(-span, span, 120)
    gy = np.exp(-0.5 * (gx / sg) ** 2)
    gpts = np.array([px(a, b) for a, b in zip(gx, gy)], dtype=np.int32)
    cv2.polylines(img, [gpts], False, (90, 200, 255), 2, cv2.LINE_AA)

    # measured, pooled
    mpts = np.array([px(c, v) for c, v in zip(centres[good], lsf[good] / peak * 1.0)],
                    dtype=np.int32)
    cv2.polylines(img, [mpts], False, (120, 255, 120), 1, cv2.LINE_AA)
    for p in mpts:
        cv2.circle(img, tuple(p), 2, (120, 255, 120), -1, cv2.LINE_AA)

    f = cv2.FONT_HERSHEY_SIMPLEX
    cv2.putText(img, "pooled LSF", (x0 + pad, y0 + 16), f, 0.42,
                (120, 255, 120), 1, cv2.LINE_AA)
    cv2.putText(img, f"gauss s={sg:.2f}", (x0 + pad + 92, y0 + 16), f, 0.42,
                (90, 200, 255), 1, cv2.LINE_AA)
    cv2.putText(img, f"-{span:.0f}px", (x0 + pad - 8, y0 + h - 5), f, 0.38,
                (170, 170, 170), 1, cv2.LINE_AA)
    cv2.putText(img, f"+{span:.0f}px", (x0 + w - pad - 26, y0 + h - 5), f, 0.38,
                (170, 170, 170), 1, cv2.LINE_AA)


def draw_focus_overlay(bgr, res, cfg=None):
    """
    Annotate a copy of the frame: one coloured stroke per measured edge, a
    summary panel, and the pooled LSF plot. Returns the new image.
    """
    cfg = cfg or FocusConfig()
    img = bgr.copy() if bgr.ndim == 3 else cv2.cvtColor(bgr, cv2.COLOR_GRAY2BGR)
    H, W = img.shape[:2]
    s = max(0.6, min(1.8, W / 1280.0))
    f = cv2.FONT_HERSHEY_SIMPLEX

    # Each measured edge, drawn along its own direction and coloured by sigma.
    for e in res.edges:
        if e.ok:
            cv2.line(img, tuple(np.round(e.p0).astype(int)),
                     tuple(np.round(e.p1).astype(int)),
                     _sigma_colour(e.sigma, cfg), max(1, int(2 * s)), cv2.LINE_AA)
        elif e.length >= cfg.min_edge_px:
            cv2.line(img, tuple(np.round(e.p0).astype(int)),
                     tuple(np.round(e.p1).astype(int)),
                     (70, 70, 70), 1, cv2.LINE_AA)

    # Per-edge sigma, thinned out so the numbers stay readable.
    used = [e for e in res.edges if e.ok]
    if used:
        step = max(1, len(used) // 14)
        for e in used[::step]:
            cv2.putText(img, f"{e.sigma:.2f}",
                        (int(e.mid[0]) + 4, int(e.mid[1]) - 4), f, 0.38 * s,
                        _sigma_colour(e.sigma, cfg), max(1, int(1 * s)), cv2.LINE_AA)

    m = int(16 * s)
    pw, ph = int(430 * s), int(176 * s)
    _panel(img, m, m, m + pw, m + ph)
    cv2.rectangle(img, (m, m), (m + pw, m + ph), (110, 110, 110), 1)

    if not res.ok:
        cv2.putText(img, "FOCUS: no measurement", (m + int(14 * s), m + int(34 * s)),
                    f, 0.74 * s, (80, 80, 255), max(2, int(2 * s)), cv2.LINE_AA)
        y = m + int(66 * s)
        for w_ in (res.warnings or ["board not detected"])[:3]:
            for chunk in _wrap(w_, 52):
                cv2.putText(img, chunk, (m + int(14 * s), y), f, 0.44 * s,
                            (200, 200, 200), 1, cv2.LINE_AA)
                y += int(20 * s)
        return img

    col = _sigma_colour(res.sigma_median, cfg)
    cv2.putText(img, f"FOCUS  {res.merit:.0f}/100  {res.verdict}",
                (m + int(14 * s), m + int(34 * s)), f, 0.72 * s, col,
                max(2, int(2 * s)), cv2.LINE_AA)
    cv2.putText(img, f"sigma {res.sigma_median:.2f} px   "
                     f"MTF50 {res.mtf50_median:.3f} cyc/px",
                (m + int(14 * s), m + int(66 * s)), f, 0.56 * s,
                (235, 235, 235), max(1, int(1 * s)), cv2.LINE_AA)
    cv2.putText(img, f"spread {res.sigma_p10:.2f}-{res.sigma_p90:.2f} px over "
                     f"{res.n_used} edges",
                (m + int(14 * s), m + int(92 * s)), f, 0.48 * s,
                (190, 190, 190), 1, cv2.LINE_AA)

    bits = []
    if math.isfinite(res.sigma_h) and math.isfinite(res.sigma_v):
        bits.append(f"H-edge {res.sigma_h:.2f}  V-edge {res.sigma_v:.2f}")
    if math.isfinite(res.sigma_centre) and math.isfinite(res.sigma_outer):
        bits.append(f"centre {res.sigma_centre:.2f}  outer {res.sigma_outer:.2f}")
    y = m + int(118 * s)
    for b in bits:
        cv2.putText(img, b, (m + int(14 * s), y), f, 0.48 * s,
                    (190, 190, 190), 1, cv2.LINE_AA)
        y += int(24 * s)

    # colour key
    kx, ky, kw2, kh2 = m + int(14 * s), m + ph - int(22 * s), int(190 * s), int(10 * s)
    for i in range(kw2):
        t = i / max(kw2 - 1, 1)
        sg = cfg.sigma_sharp + t * (cfg.sigma_soft - cfg.sigma_sharp)
        cv2.line(img, (kx + i, ky), (kx + i, ky + kh2), _sigma_colour(sg, cfg), 1)
    cv2.putText(img, f"{cfg.sigma_sharp:.1f}", (kx - int(2 * s), ky - int(4 * s)),
                f, 0.38 * s, (190, 190, 190), 1, cv2.LINE_AA)
    cv2.putText(img, f"{cfg.sigma_soft:.1f} px", (kx + kw2 - int(22 * s), ky - int(4 * s)),
                f, 0.38 * s, (190, 190, 190), 1, cv2.LINE_AA)

    if res.warnings:
        wy = m + ph + int(12 * s)
        for w_ in res.warnings[:3]:
            for chunk in _wrap("[!] " + w_, 64):
                _panel(img, m, wy - int(14 * s), m + int(560 * s), wy + int(6 * s), 0.6)
                cv2.putText(img, chunk, (m + int(6 * s), wy), f, 0.44 * s,
                            (120, 220, 255), 1, cv2.LINE_AA)
                wy += int(21 * s)

    pw2, ph2 = int(300 * s), int(180 * s)
    _draw_lsf_plot(img, res, cfg, W - pw2 - m, m, pw2, ph2)
    return img


def payload(res, lines, cfg=None, image_path=None):
    """
    JSON-safe summary for the browser results panel.

    Deliberately not routed through the collector's result_payload(): that one
    is shaped around a calibration (K, D, RMS, inlier counts), none of which a
    focus estimate has. Reusing it would render an almost empty calibration
    card titled "Calibration result".
    """
    cfg = cfg or FocusConfig()

    def f(x):
        try:
            x = float(x)
        except (TypeError, ValueError):
            return None
        return x if math.isfinite(x) else None

    status = "ok" if (res.ok and res.merit >= 60.0) else ("warn" if res.ok else "fail")
    return {
        "kind": "focus",
        "status": status,
        "headline": (f"{res.verdict} - sigma {res.sigma_median:.2f} px, "
                     f"MTF50 {res.mtf50_median:.3f} cyc/px" if res.ok
                     else "No usable focus measurement"),
        "verdict": res.verdict,
        "merit": f(res.merit),
        "sigma": f(res.sigma_median),
        "sigma_p10": f(res.sigma_p10),
        "sigma_p90": f(res.sigma_p90),
        "mtf50": f(res.mtf50_median),
        "nyquist_pct": f(100.0 * res.mtf50_median / 0.5) if res.ok else None,
        "n_used": int(res.n_used),
        "n_total": int(res.n_total),
        "sigma_h": f(res.sigma_h),
        "sigma_v": f(res.sigma_v),
        "sigma_centre": f(res.sigma_centre),
        "sigma_outer": f(res.sigma_outer),
        "tilt_grad": f(res.tilt_grad),
        "tilt_dir": f(res.tilt_dir) if _has_tilt_dir(res) else None,
        "depth_ratio": f(res.depth_ratio),
        "board_cover": f(100.0 * res.board_cover),
        "spatial_ok": bool(res.spatial_ok),
        "sigma_sharp": f(cfg.sigma_sharp),
        "sigma_soft": f(cfg.sigma_soft),
        "pixel_floor": f(PIXEL_APERTURE_SIGMA),
        "warnings": list(res.warnings),
        "rejects": [{"reason": k, "count": int(v)}
                    for k, v in sorted(res.rejects.items(), key=lambda kv: -kv[1])],
        "size": list(res.image_size),
        "image": image_path,
        "report": list(lines or []),
    }


def _wrap(text, width):
    out, line = [], ""
    for word in text.split():
        if len(line) + len(word) + 1 > width:
            out.append(line)
            line = word
        else:
            line = f"{line} {word}".strip()
    if line:
        out.append(line)
    return out or [""]
