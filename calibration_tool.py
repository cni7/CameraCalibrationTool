import cv2
import numpy as np
import time
import os
import shutil
import math
import queue
from collections import Counter
import threading
import yaml
# tkinter is not required -- the UI is the Qt desktop window (desktop_app.py).
# The import is kept optional so the legacy CalibrationGUI class (now unused)
# still resolves; the .exe build excludes tkinter entirely.
try:
    import tkinter as tk
    from tkinter import ttk, messagebox, simpledialog, filedialog
except ImportError:                                   # headless / web-only
    tk = ttk = messagebox = simpledialog = filedialog = None
import webbrowser

# DirectShow capture (Windows). Same interface the V4L2 module had.
from win_camera import Camera, V4L2_PIX_FMT_YUYV, V4L2_PIX_FMT_MJPEG
from app_paths import data_dir

# ── UI bridge (replaces HighGUI + tkinter dialogs; drawn by desktop_app) ────
from ui_bridge import bridge
import targets


# ==========================================
# NON-UI CONFIGURATION (Kept hardcoded)
# ==========================================
CAPTURE_DELAY = 1                     # Delay between captures in seconds
DEFAULT_HFOV = 105.0                  # Horizontal Field of View in degrees (GUI default)
DEFAULT_VFOV = 89.0                   # Vertical Field of View in degrees (GUI default)
TOLERANCE_FOCAL_PERCENT = 10.0        # Max % deviation for fx, fy
TOLERANCE_CENTER_PIXELS = 90.0        # Max pixel deviation for cx, cy
TOLERANCE_ANGLE_DEG = 5.0             # Max degree deviation from 90.0 degrees for squares
PNG_COMPRESSION_LEVEL = 0             # Low compression = fast writes during live capture

# A coverage bar must improve by more than this for a view to be stored on
# coverage grounds alone. Edge is a mean over four borders, so the LAST border
# can only ever move it by a quarter of its own deficit - see _is_informative.
COVERAGE_STEP = 0.02
# Smallest reduction in a border gap worth storing a view for, in pixels.
EDGE_GAIN_PX = 2.0
TERM_CRIT_TIGHT = (cv2.TERM_CRITERIA_EPS + cv2.TERM_CRITERIA_MAX_ITER, 200, 1e-8)  # first + final fit
TERM_CRIT_WARM  = (cv2.TERM_CRITERIA_EPS + cv2.TERM_CRITERIA_MAX_ITER, 50, 1e-6)   # outlier passes 2..N

# Expected distortion-coefficient count per model. Used to validate that
# calibration and validation are always operating on the same model.
EXPECTED_DIST_COEFFS = {
    "fisheye": 4,
    "pinhole": 5,
    "pinhole_rational": 8,
}

# ==========================================
# TKINTER CONFIGURATION GUI
# ==========================================
class CalibrationGUI:
    def __init__(self, root):
        self.root = root
        self.root.title("Calibration Tool")
        try:
            sw, sh = self.root.winfo_screenwidth(), self.root.winfo_screenheight()
            self.root.geometry(f"{min(1100, int(sw * 0.9))}x{min(1050, int(sh * 0.9))}")
        except Exception:
            self.root.geometry("1000x900")
        self.root.resizable(True, True)
        self.config = None

        self.create_tool_selection_screen()

    def create_tool_selection_screen(self):
        """First screen: pick which of the two tools to run."""
        self.clear_window()

        tk.Label(self.root, text="Camera Tools", font=("Helvetica", 22, "bold")).pack(pady=(40, 6))
        tk.Label(self.root, text="Choose what you want to do", font=("Helvetica", 11),
                 fg="gray").pack(pady=(0, 30))

        btn_frame = tk.Frame(self.root)
        btn_frame.pack(pady=10)

        tk.Button(btn_frame, text="\U0001F4D0  Camera Calibration Tool", font=("Helvetica", 14),
                  bg="#4CAF50", fg="white", width=28, height=3,
                  command=self.create_welcome_screen).pack(pady=(10, 4))
        tk.Label(btn_frame, text="Capture a checkerboard dataset, calibrate, validate, and write "
                                 "camera_params.yaml.",
                 font=("Helvetica", 10), fg="gray", wraplength=520,
                 justify="center").pack(pady=(0, 24))

        tk.Button(btn_frame, text="\U0001F3A5  Camera Streamer Tool", font=("Helvetica", 14),
                  bg="#3F51B5", fg="white", width=28, height=3,
                  command=self.create_streamer_config_screen).pack(pady=(10, 4))
        tk.Label(btn_frame, text="Live side-by-side view of the raw camera image and the same "
                                 "frame undistorted with an existing calibration file.",
                 font=("Helvetica", 10), fg="gray", wraplength=520,
                 justify="center").pack(pady=(0, 10))

    # ------------------------------------------------------------------
    # Streamer configuration
    # ------------------------------------------------------------------
    def create_streamer_config_screen(self):
        self.clear_window()
        found = find_calibration_yamls()

        tk.Label(self.root, text="Camera Streamer", font=("Helvetica", 18, "bold")).pack(pady=(20, 4))
        tk.Label(self.root, text="Streams the camera twice: raw on the left, undistorted on the right.",
                 font=("Helvetica", 10), fg="gray").pack(pady=(0, 16))

        nav = tk.Frame(self.root)
        nav.pack(side="bottom", fill="x", pady=(6, 12))
        tk.Button(nav, text="← Back to Camera Tools", font=("Helvetica", 10),
                  command=self.create_tool_selection_screen).pack(pady=(6, 0))
        tk.Button(nav, text="START STREAM", font=("Helvetica", 12, "bold"),
                  bg="#3F51B5", fg="white", width=20,
                  command=self.submit_streamer_config).pack()

        outer = tk.Frame(self.root)
        outer.pack(padx=24, fill="both", expand=True)
        frame = self.make_scrollable(outer)
        frame.columnconfigure(1, weight=1)

        r = 0
        tk.Label(frame, text="Device Path:").grid(row=r, column=0, sticky="w", pady=6, padx=5)
        self.stream_device_var = tk.StringVar(value="/dev/video2")
        tk.Entry(frame, textvariable=self.stream_device_var).grid(row=r, column=1, sticky="ew", pady=6, padx=5)
        r += 1

        tk.Label(frame, text="Resolution (W x H):").grid(row=r, column=0, sticky="w", pady=6, padx=5)
        res_frame = tk.Frame(frame)
        res_frame.grid(row=r, column=1, sticky="ew", padx=5)
        self.stream_w_var = tk.IntVar(value=1600)
        self.stream_h_var = tk.IntVar(value=1200)
        tk.Entry(res_frame, textvariable=self.stream_w_var, width=8).pack(side="left")
        tk.Label(res_frame, text=" x ").pack(side="left")
        tk.Entry(res_frame, textvariable=self.stream_h_var, width=8).pack(side="left")
        r += 1

        tk.Label(frame, text="Calibration YAML:").grid(row=r, column=0, sticky="w", pady=6, padx=5)
        yaml_frame = tk.Frame(frame)
        yaml_frame.grid(row=r, column=1, sticky="ew", padx=5)
        self.stream_yaml_var = tk.StringVar(value="")
        tk.Entry(yaml_frame, textvariable=self.stream_yaml_var, width=40).pack(
            side="left", fill="x", expand=True)
        tk.Button(yaml_frame, text="Browse\u2026", command=self._browse_yaml).pack(side="left", padx=5)
        r += 1


        self.stream_info_var = tk.StringVar(value="")
        tk.Label(frame, textvariable=self.stream_info_var, fg="#1565C0",
                 font=("Helvetica", 9), wraplength=620, justify="left").grid(
            row=r, column=0, columnspan=2, sticky="w", padx=5, pady=(0, 8))
        r += 1

        tk.Label(frame, text="Distortion Model:").grid(row=r, column=0, sticky="w", pady=6, padx=5)
        self.stream_model_var = tk.StringVar(value="fisheye")
        ttk.Combobox(frame, textvariable=self.stream_model_var,
                     values=["fisheye", "pinhole", "pinhole_rational"], state="readonly").grid(
            row=r, column=1, sticky="ew", pady=6, padx=5)
        r += 1

        tk.Label(frame, text="V4L2 Format:").grid(row=r, column=0, sticky="w", pady=6, padx=5)
        self.stream_format_var = tk.StringVar(value="YUYV (Flicker-Free)")
        ttk.Combobox(frame, textvariable=self.stream_format_var,
                     values=["YUYV (Flicker-Free)", "MJPEG"], state="readonly").grid(
            row=r, column=1, sticky="ew", pady=6, padx=5)
        r += 1

        if found:
            # Pre-fill with the newest calibration, so Browse is usually unnecessary.
            self._apply_yaml(found[0], extra=f"{len(found)} calibration file(s) found; "
                                            f"using the newest.")
        else:
            dirs = calibration_search_dirs()
            self.stream_info_var.set(
                "No calibration YAML found. Searched: " + "  ".join(dirs) + ".  "
                "Type a full path above, or Browse. Running in Docker? Only files COPYed "
                "into the image or bind-mounted are visible here - a .dockerignore rule "
                "excluding *.yaml is the usual reason a file you can see on the host is "
                "missing inside the container. Putting it in the mounted output/ folder "
                "is the quickest fix.")

        tk.Label(frame, text="In the stream window:  [q] quit   [s] save snapshot pair   "
                             "[g] reference grid   [-] / [+] zoom   [0] reset zoom.  "
                             "Undistortion uses K_new = K, so both panes are at the same "
                             "scale and the only difference you see is the undistortion "
                             "itself; zoom scales fx and fy.",
                 fg="gray", font=("Helvetica", 9), wraplength=620, justify="left").grid(
            row=r, column=0, columnspan=2, sticky="w", padx=5, pady=(10, 0))



    def _browse_yaml(self):
        # Start where a YAML was actually found, else the first existing
        # candidate directory. Patterns are passed as a TUPLE and include
        # upper-case forms: Tk's own dialog matches case-sensitively and does
        # not reliably split a single space-separated pattern string, which
        # is how a folder full of .yaml files can come up empty.
        found = find_calibration_yamls()
        dirs = calibration_search_dirs()
        init_dir = os.path.dirname(found[0]) if found else (dirs[0] if dirs else os.getcwd())
        path = bridge.ask_open_file(
            title="Select camera_params.yaml", initialdir=init_dir,
            filetypes=[("Calibration YAML", ("*.yaml", "*.yml", "*.YAML", "*.YML")),
                       ("All files", "*")])
        if not path:
            return
        self._apply_yaml(path)

    def _apply_yaml(self, path, extra=""):
        """
        Point the form at `path` and copy its resolution and distortion model
        into the fields, so the stream matches the calibration by default
        instead of silently running with mismatched settings.
        """
        self.stream_yaml_var.set(path)
        try:
            params = load_camera_params(path)
        except ValueError as e:
            self.stream_info_var.set(f"Could not read that file: {e}")
            return
        self.stream_model_var.set(params["model"])
        note = f"{extra}  Loaded {os.path.basename(path)}: model '{params['model']}'".strip()
        if params.get("format") != "plain" or not str(path).endswith(("_normalized.yaml",)):
            # Leave the user's file alone; write a canonical copy beside it so
            # there is always a version every YAML parser can read.
            try:
                norm = normalize_camera_params_file(path)
                if os.path.abspath(norm) != os.path.abspath(path):
                    note += f". Canonical copy written to {os.path.basename(norm)}"
            except Exception as e:
                print(f"[!] Could not write a normalized copy: {e}")
        if params["size"]:
            self.stream_w_var.set(params["size"][0])
            self.stream_h_var.set(params["size"][1])
            note += f", calibrated at {params['size'][0]}x{params['size'][1]}"
        else:
            note += ", no resolution recorded in the file - set it to match the calibration"
        if params.get("rms") is not None:
            note += f", RMS {params['rms']:.3f} px"
        self.stream_info_var.set(note + ".")

    def submit_streamer_config(self):
        try:
            path = self.stream_yaml_var.get().strip()
            if not path:
                raise ValueError("Select a calibration YAML file.")
            params = load_camera_params(path)

            w, h = self.stream_w_var.get(), self.stream_h_var.get()
            if w < 16 or h < 16:
                raise ValueError("Resolution must be at least 16x16.")
            if not self.stream_device_var.get().strip():
                raise ValueError("Device path must not be empty (e.g. /dev/video2).")

            self.config = {
                "APP_MODE": "stream",
                "DEVICE_PATH": self.stream_device_var.get().strip(),
                "IMAGE_RESOLUTION": (w, h),
                "DISTORTION_MODEL": self.stream_model_var.get(),
                "PIXEL_FORMAT": (V4L2_PIX_FMT_YUYV if "YUYV" in self.stream_format_var.get()
                                 else V4L2_PIX_FMT_MJPEG),
                "CAMERA_PARAMS": params,
            }

            if params["size"] and tuple(params["size"]) != (w, h):
                _K, warn = scale_intrinsics(params["K"], params["size"], (w, h))
                try:
                    bridge.show_message("warning", "Resolution mismatch", warn)
                except Exception:
                    print("[!] " + warn)

            self.root.destroy()
        except Exception as e:
            bridge.show_message("error", "Invalid Input", f"Could not start the stream.\nError: {e}")

    def create_welcome_screen(self):
        self.clear_window()

        title = tk.Label(self.root, text="Calibration Tool", font=("Helvetica", 20, "bold"))
        title.pack(pady=(30, 20))

        # Navigation is packed FIRST with side="bottom". tkinter's pack hands out
        # space in the order packed, so anything packed AFTER an expand=True
        # frame is the first thing squeezed off-screen when the content grows.
        # Reserving the buttons up front makes them unconditionally visible.
        nav = tk.Frame(self.root)
        nav.pack(side="bottom", fill="x", pady=(6, 18))
        tk.Button(nav, text="← Back to Camera Tools", font=("Helvetica", 10),
                  command=self.create_tool_selection_screen).pack(pady=(6, 0))
        tk.Button(nav, text="START", font=("Helvetica", 14, "bold"),
                  bg="#4CAF50", fg="white", width=15, height=2,
                  command=self.create_mode_selection_screen).pack()

        guide_outer = tk.Frame(self.root)
        guide_outer.pack(padx=30, fill="both", expand=True)
        guide_frame = self.make_scrollable(guide_outer)

        tk.Label(guide_frame, text="How to fill the progress bars:", font=("Helvetica", 12, "bold", "underline")).pack(anchor="w", pady=(0, 10))

        instructions = [
            ("Grid:", "Cover every region of the image, especially the corners."),
            ("Edge:", "Get the board's outer corners right up against each of the four "
                      "borders. The WHOLE pattern has to stay visible for detection, so "
                      "step back until the board fills about a third of the frame, then "
                      "work it into each edge and each corner in turn. The readout shows "
                      "the live gap in pixels (L/R/T/B) - drive the worst one down."),
            ("Dist:", "Hold the board both near and far from the camera."),
            ("Pitch:", "Tilt the top of the board toward AND away from the camera."),
            ("Yaw:", "Turn the board left AND right."),
            ("Tip:", "Hold the board still for a moment; frames are only captured when steady."),
            ("Output:", "Every capture is kept in  output/raw/ . The images calibration actually "
                        "used land in  output/inliers/ , which is emptied and rewritten on each "
                        "CALIB run. Both folders are cleared when the tool starts."),
            ("Demo:", "https://www.youtube.com/watch?v=qbhApb4114o"),
        ]

        for name, desc in instructions:
            tk.Label(guide_frame, text=name, font=("Helvetica", 11, "bold")).pack(anchor="w")

            if name == "Output:":
                tk.Label(guide_frame, text=desc, font=("Helvetica", 10), fg="#444",
                         wraplength=640, justify="left").pack(anchor="w", pady=(0, 10))
            elif desc.startswith("http"):
                link_lbl = tk.Label(guide_frame, text=desc, font=("Helvetica", 10, "underline"), fg="blue", cursor="hand2")
                link_lbl.pack(anchor="w", pady=(0, 10))
                link_lbl.bind("<Button-1>", lambda e, url=desc: webbrowser.open_new(url))
            else:
                # wraplength matters: the Edge text is 320 characters, which on a
                # single line is ~2000 px and tears the window layout apart.
                tk.Label(guide_frame, text=desc, font=("Helvetica", 10),
                         wraplength=640, justify="left").pack(anchor="w", pady=(0, 10))

    def create_mode_selection_screen(self):
        """Choose between uploading pre-captured images or live camera capture."""
        self.clear_window()

        tk.Label(self.root, text="Select Capture Mode", font=("Helvetica", 18, "bold")).pack(pady=(40, 30))

        btn_frame = tk.Frame(self.root)
        btn_frame.pack(pady=20)

        live_btn = tk.Button(btn_frame, text="📷  Live Capture", font=("Helvetica", 14),
                             bg="#008CBA", fg="white", width=20, height=3,
                             command=self.create_config_screen)
        live_btn.pack(pady=10)
        tk.Label(btn_frame, text="Use a connected camera to capture calibration images in real-time.",
                 font=("Helvetica", 10), fg="gray").pack(pady=(0, 20))

        upload_btn = tk.Button(btn_frame, text="📁  Upload Images", font=("Helvetica", 14),
                               bg="#FF9800", fg="white", width=20, height=3,
                               command=self.create_upload_config_screen)
        upload_btn.pack(pady=10)
        tk.Label(btn_frame, text="Provide a folder of pre-captured checkerboard images for offline calibration.",
                 font=("Helvetica", 10), fg="gray").pack(pady=(0, 20))

        nav = tk.Frame(self.root)
        nav.pack(side="bottom", fill="x", pady=(6, 14))
        tk.Button(nav, text="← Back to Camera Tools", font=("Helvetica", 10),
                  command=self.create_tool_selection_screen).pack(pady=(6, 0))
        tk.Button(nav, text="← Back", font=("Helvetica", 10),
                  command=self.create_welcome_screen).pack()

    def create_config_screen(self):
        self.clear_window()

        tk.Label(self.root, text="Configuration Setup", font=("Helvetica", 16, "bold")).pack(pady=15)

        nav = tk.Frame(self.root)
        nav.pack(side="bottom", fill="x", pady=(6, 12))
        tk.Button(nav, text="← Back to Camera Tools", font=("Helvetica", 10),
                  command=self.create_tool_selection_screen).pack(pady=(6, 0))
        tk.Button(nav, text="← Back", font=("Helvetica", 10),
                  command=self.create_mode_selection_screen).pack()
        tk.Button(nav, text="LAUNCH CALIBRATION", font=("Helvetica", 12, "bold"),
                  bg="#008CBA", fg="white", width=20, command=self.submit_config).pack()

        # ── Tabbed notebook ────────────────────────────────────────────
        notebook = ttk.Notebook(self.root)

        notebook.pack(padx=20, pady=5, fill="both", expand=True)

        # ── Tab 1 : Camera Settings ────────────────────────────────────
        cam_outer = tk.Frame(notebook)
        notebook.add(cam_outer, text="  Camera Settings  ")
        cam_tab = self.make_scrollable(cam_outer)

        frame = cam_tab  # keep original variable name so existing code below stays intact
        frame.columnconfigure(1, weight=1)

        tk.Label(frame, text="Device Path:").grid(row=0, column=0, sticky="w", pady=5, padx=5)
        self.device_path_var = tk.StringVar(value="/dev/video2")
        tk.Entry(frame, textvariable=self.device_path_var).grid(row=0, column=1, sticky="ew", pady=5, padx=5)

        tk.Label(frame, text="Resolution (W x H):").grid(row=1, column=0, sticky="w", pady=5, padx=5)
        res_frame = tk.Frame(frame)
        res_frame.grid(row=1, column=1, sticky="ew", padx=5)
        self.res_w_var = tk.IntVar(value=1600)
        self.res_h_var = tk.IntVar(value=1200)
        tk.Entry(res_frame, textvariable=self.res_w_var, width=8).pack(side="left")
        tk.Label(res_frame, text=" x ").pack(side="left")
        tk.Entry(res_frame, textvariable=self.res_h_var, width=8).pack(side="left")

        tk.Label(frame, text="Pattern Size (Cols-1 x Rows-1):").grid(row=2, column=0, sticky="w", pady=5, padx=5)
        pat_frame = tk.Frame(frame)
        pat_frame.grid(row=2, column=1, sticky="ew", padx=5)
        self.pat_c_var = tk.IntVar(value=11)
        self.pat_r_var = tk.IntVar(value=11)
        tk.Entry(pat_frame, textvariable=self.pat_c_var, width=8).pack(side="left")
        tk.Label(pat_frame, text=" x ").pack(side="left")
        tk.Entry(pat_frame, textvariable=self.pat_r_var, width=8).pack(side="left")

        tk.Label(frame, text="Square Size (mm):").grid(row=3, column=0, sticky="w", pady=5, padx=5)
        self.sq_size_var = tk.DoubleVar(value=80.0)
        tk.Entry(frame, textvariable=self.sq_size_var).grid(row=3, column=1, sticky="ew", pady=5, padx=5)

        tk.Label(frame, text="Min Images:").grid(row=4, column=0, sticky="w", pady=5, padx=5)
        self.min_img_var = tk.IntVar(value=30)
        tk.Entry(frame, textvariable=self.min_img_var).grid(row=4, column=1, sticky="ew", pady=5, padx=5)

        tk.Label(frame, text="Lens FOV (H x V, deg):").grid(row=5, column=0, sticky="w", pady=5, padx=5)
        fov_frame = tk.Frame(frame)
        fov_frame.grid(row=5, column=1, sticky="ew", padx=5)
        self.hfov_var = tk.DoubleVar(value=DEFAULT_HFOV)
        self.vfov_var = tk.DoubleVar(value=DEFAULT_VFOV)
        tk.Entry(fov_frame, textvariable=self.hfov_var, width=8).pack(side="left")
        tk.Label(fov_frame, text=" x ").pack(side="left")
        tk.Entry(fov_frame, textvariable=self.vfov_var, width=8).pack(side="left")
        tk.Label(frame, text="From the lens datasheet, at the resolution above. Seeds the solver and "
                            "sets the expected focal length used by validation.",
                 fg="gray", font=("Helvetica", 8), wraplength=560, justify="left").grid(
            row=6, column=0, columnspan=2, sticky="w", padx=5)

        tk.Label(frame, text="Distortion Model:").grid(row=7, column=0, sticky="w", pady=5, padx=5)
        self.dist_model_var = tk.StringVar(value="fisheye")
        combo = ttk.Combobox(
            frame, textvariable=self.dist_model_var,
            values=["fisheye", "pinhole", "pinhole_rational"], state="readonly"
        )
        combo.grid(row=7, column=1, sticky="ew", pady=5, padx=5)

        tk.Label(frame, text="V4L2 Format:").grid(row=8, column=0, sticky="w", pady=5, padx=5)
        self.pixel_format_var = tk.StringVar(value="YUYV (Flicker-Free)")
        fmt_combo = ttk.Combobox(frame, textvariable=self.pixel_format_var,
                                  values=["YUYV (Flicker-Free)", "MJPEG"], state="readonly")
        fmt_combo.grid(row=8, column=1, sticky="ew", pady=5, padx=5)

        self.visualize_var = tk.BooleanVar(value=True)
        tk.Checkbutton(frame, text="Visualize Validation Orthogonality",
                       variable=self.visualize_var).grid(row=9, column=0, columnspan=2, pady=5, padx=5)

        self.override_min_images_var = tk.BooleanVar(value=False)
        tk.Checkbutton(frame, text="Override Min Images if bars filled",
                       variable=self.override_min_images_var).grid(row=10, column=0, columnspan=2, pady=5, padx=5)

        # ── Tab 2 : Advanced Settings ──────────────────────────────────
        adv_outer = tk.Frame(notebook)
        notebook.add(adv_outer, text="  Advanced Settings  ")
        adv_tab = self.make_scrollable(adv_outer)
        adv_tab.columnconfigure(2, weight=1)

        tk.Label(adv_tab, text="── Iterative Calibration ──",
                 font=("Helvetica", 11, "bold"), fg="#1565C0").grid(
            row=0, column=0, columnspan=3, sticky="w", pady=(8, 4), padx=8)

        adv_fields = [
            ("Max Passes:",      "max_passes_var",      tk.IntVar,    20,     "Maximum number of iterative calibration passes."),
            ("Converge Delta:",  "converge_delta_var",  tk.DoubleVar, 0.0001, "Minimum RMS improvement to continue iterating."),
            ("OL Start:",        "ol_start_var",        tk.DoubleVar, 2.5,    "Initial outlier-rejection multiplier (× median error)."),
            ("OL Step:",         "ol_step_var",         tk.DoubleVar, 0.2,    "Amount to decrease the outlier multiplier each pass."),
            ("OL Min:",          "ol_min_var",          tk.DoubleVar, 1.2,    "Minimum allowed outlier-rejection multiplier."),
            ("Min Inliers:",     "min_inliers_var",     tk.IntVar,    10,     "Outlier rejection will never cut the set below this many images."),
        ]

        # Coverage-progress tolerances (section header + 4 fields)
        cov_fields = [
            ("Tilt Target °:",   "tilt_target_var",  tk.DoubleVar, 25.0, "Pitch/Yaw bars fill when the board has been tilted this far in BOTH directions."),
            ("Distance Ratio:",  "dist_ratio_var",   tk.DoubleVar, 2.0,  "Dist bar fills when farthest / nearest board distance reaches this ratio."),
            ("Grid Cols:",       "grid_cols_var",    tk.IntVar,    4,    "Image is split into Cols x Rows cells; every cell must contain corners."),
            ("Grid Rows:",       "grid_rows_var",    tk.IntVar,    3,    ""),
            ("Views / Bin:",     "views_per_bin_var",  tk.IntVar,    3,    "Views needed in EVERY tilt and distance bin before those bars fill. The main knob for demanding a bigger, better-spread dataset."),
            ("Tilt Bins:",       "tilt_bins_var",      tk.IntVar,    4,    "Pitch/Yaw range is split into this many bins across -Target..+Target; each needs Views/Bin views."),
            ("Dist Bins:",       "dist_bins_var",      tk.IntVar,    3,    "Distance range is split into this many log-spaced bins; each needs Views/Bin views."),
            ("Grid Min Views:",  "grid_min_views_var", tk.IntVar,    2,    "Distinct views that must cover each image cell before it counts as fully covered."),
            ("Edge Target px:",  "edge_target_var",  tk.DoubleVar, 40.0, "Edge bar: a border counts as reached once a corner lands within this many pixels of it. The distortion model is unconstrained - and extrapolates badly - wherever no corner ever went."),
            ("Novelty Min:",     "novelty_var",      tk.DoubleVar, 0.35, "Min L1 distance in [x, y, size, pitch, yaw] from every stored view to capture a new one."),
            ("Max Images:",      "max_images_var",   tk.IntVar,    80,   "Past this count, only views that raise a coverage bar are captured."),
            ("Max Motion px:",   "max_motion_var",   tk.DoubleVar, 6.0,  "Frames are skipped while corners move more than this between detections (motion blur)."),
        ]

        # Validation-tolerance fields
        val_fields = [
            ("FOV Tol %:",     "tol_focal_var",  tk.DoubleVar, 10.0, "Max % deviation between the field of view your calibration describes and the Lens FOV you entered."),
            ("Center Tol px:", "tol_center_var", tk.DoubleVar, 90.0, "Max pixel deviation of calibrated cx/cy from image centre."),
            ("Angle Tol °:",   "tol_angle_var",  tk.DoubleVar, 5.0,  "Max deviation from 90° for undistorted checkerboard square corners."),
        ]

        row_idx = 1
        for label, attr, var_type, default, tooltip in adv_fields:
            var = var_type(value=default)
            setattr(self, attr, var)
            tk.Label(adv_tab, text=label, anchor="w").grid(
                row=row_idx, column=0, sticky="w", pady=6, padx=8)
            tk.Entry(adv_tab, textvariable=var, width=14).grid(
                row=row_idx, column=1, sticky="w", pady=6, padx=5)
            tk.Label(adv_tab, text=tooltip, fg="gray", font=("Helvetica", 9), anchor="w",
                     wraplength=320, justify="left").grid(
                row=row_idx, column=2, sticky="w", padx=8)
            row_idx += 1

        # ── Coverage-progress section header ───────────────────────────
        tk.Label(adv_tab, text="── Coverage Progress Thresholds ──",
                 font=("Helvetica", 11, "bold"), fg="#1565C0").grid(
            row=row_idx, column=0, columnspan=3, sticky="w", pady=(16, 4), padx=8)
        row_idx += 1

        for label, attr, var_type, default, tooltip in cov_fields:
            var = var_type(value=default)
            setattr(self, attr, var)
            tk.Label(adv_tab, text=label, anchor="w").grid(
                row=row_idx, column=0, sticky="w", pady=6, padx=8)
            tk.Entry(adv_tab, textvariable=var, width=14).grid(
                row=row_idx, column=1, sticky="w", pady=6, padx=5)
            tk.Label(adv_tab, text=tooltip, fg="gray", font=("Helvetica", 9), anchor="w",
                     wraplength=320, justify="left").grid(
                row=row_idx, column=2, sticky="w", padx=8)
            row_idx += 1

        # ── Validation tolerance section header ────────────────────────
        tk.Label(adv_tab, text="── Validation Tolerances ──",
                 font=("Helvetica", 11, "bold"), fg="#1565C0").grid(
            row=row_idx, column=0, columnspan=3, sticky="w", pady=(16, 4), padx=8)
        row_idx += 1

        for label, attr, var_type, default, tooltip in val_fields:
            var = var_type(value=default)
            setattr(self, attr, var)
            tk.Label(adv_tab, text=label, anchor="w").grid(
                row=row_idx, column=0, sticky="w", pady=6, padx=8)
            tk.Entry(adv_tab, textvariable=var, width=14).grid(
                row=row_idx, column=1, sticky="w", pady=6, padx=5)
            tk.Label(adv_tab, text=tooltip, fg="gray", font=("Helvetica", 9), anchor="w",
                     wraplength=320, justify="left").grid(
                row=row_idx, column=2, sticky="w", padx=8)
            row_idx += 1

        # ── Buttons below the notebook ─────────────────────────────────


    def submit_config(self):
        try:
            chosen_fmt = V4L2_PIX_FMT_YUYV if "YUYV" in self.pixel_format_var.get() else V4L2_PIX_FMT_MJPEG

            # ── Advanced calibration settings ──────────────────────────
            max_passes     = self.max_passes_var.get()
            converge_delta = self.converge_delta_var.get()
            ol_start       = self.ol_start_var.get()
            ol_step        = self.ol_step_var.get()
            ol_min         = self.ol_min_var.get()

            # ── Coverage-progress tolerances ────────────────────────────
            tilt_target = self.tilt_target_var.get()
            dist_ratio  = self.dist_ratio_var.get()
            grid_cols   = self.grid_cols_var.get()
            grid_rows   = self.grid_rows_var.get()
            novelty     = self.novelty_var.get()
            max_motion  = self.max_motion_var.get()
            max_images  = self.max_images_var.get()
            views_per_bin = self.views_per_bin_var.get()
            tilt_bins     = self.tilt_bins_var.get()
            dist_bins     = self.dist_bins_var.get()
            grid_min_views = self.grid_min_views_var.get()
            edge_target    = self.edge_target_var.get()
            min_inliers   = self.min_inliers_var.get()
            hfov        = self.hfov_var.get()
            vfov        = self.vfov_var.get()

            # ── Validation tolerances ───────────────────────────────────
            tol_focal  = self.tol_focal_var.get()
            tol_center = self.tol_center_var.get()
            tol_angle  = self.tol_angle_var.get()

            if max_passes < 1:
                raise ValueError("Max Passes must be at least 1.")
            if converge_delta <= 0:
                raise ValueError("Converge Delta must be greater than 0.")
            if ol_start <= 0:
                raise ValueError("OL Start must be greater than 0.")
            if ol_step < 0:
                raise ValueError("OL Step must be non-negative.")
            if ol_min <= 0:
                raise ValueError("OL Min must be greater than 0.")
            if ol_min > ol_start:
                raise ValueError("OL Min must be ≤ OL Start.")
            if not (0 < tilt_target < 80):
                raise ValueError("Tilt Target must be between 0 and 80 degrees.")
            if dist_ratio <= 1.0:
                raise ValueError("Distance Ratio must be greater than 1.")
            if grid_cols < 1 or grid_rows < 1:
                raise ValueError("Grid Cols/Rows must be at least 1.")
            if novelty < 0:
                raise ValueError("Novelty Min must be non-negative.")
            if views_per_bin < 1:
                raise ValueError("Views / Bin must be at least 1.")
            if tilt_bins < 2:
                raise ValueError("Tilt Bins must be at least 2.")
            if dist_bins < 2:
                raise ValueError("Dist Bins must be at least 2.")
            if grid_min_views < 1:
                raise ValueError("Grid Min Views must be at least 1.")
            if edge_target <= 0:
                raise ValueError("Edge Target px must be greater than 0.")
            if min_inliers < 4:
                raise ValueError("Min Inliers must be at least 4.")
            if not (1.0 < hfov < 180.0):
                raise ValueError("HFOV must be between 1 and 180 degrees.")
            if not (1.0 < vfov < 180.0):
                raise ValueError("VFOV must be between 1 and 180 degrees.")
            if max_images < self.min_img_var.get():
                raise ValueError("Max Images must be >= Min Images.")
            if max_motion <= 0:
                raise ValueError("Max Motion must be greater than 0.")
            if tol_focal <= 0:
                raise ValueError("Focal Tol % must be greater than 0.")
            if tol_center <= 0:
                raise ValueError("Center Tol px must be greater than 0.")
            if tol_angle <= 0:
                raise ValueError("Angle Tol ° must be greater than 0.")

            self.config = {
                "APP_MODE": "calibrate",
                "CAPTURE_MODE": "live",
                "DEVICE_PATH": self.device_path_var.get(),
                "IMAGE_RESOLUTION": (self.res_w_var.get(), self.res_h_var.get()),
                "PATTERN_SIZE": (self.pat_c_var.get(), self.pat_r_var.get()),
                "SQUARE_SIZE": self.sq_size_var.get(),
                "USER_MIN_IMAGES": self.min_img_var.get(),
                "DISTORTION_MODEL": self.dist_model_var.get(),
                "PIXEL_FORMAT": chosen_fmt,
                "VISUALIZE_VALIDATION": self.visualize_var.get(),
                "OVERRIDE_MIN_IMAGES": self.override_min_images_var.get(),
                # Advanced calibration parameters
                "MAX_PASSES":     max_passes,
                "CONVERGE_DELTA": converge_delta,
                "OL_START":       ol_start,
                "OL_STEP":        ol_step,
                "OL_MIN":         ol_min,
                # Coverage-progress tolerances
                "TILT_TARGET_DEG":   tilt_target,
                "DIST_RATIO_TARGET": dist_ratio,
                "GRID_COLS":         grid_cols,
                "GRID_ROWS":         grid_rows,
                "NOVELTY_MIN":       novelty,
                "MAX_MOTION_PX":     max_motion,
                "MAX_IMAGES":        max_images,
                "VIEWS_PER_BIN":     views_per_bin,
                "TILT_BINS":         tilt_bins,
                "DIST_BINS":         dist_bins,
                "GRID_MIN_VIEWS":    grid_min_views,
                "EDGE_TARGET_PX":    edge_target,
                "MIN_INLIERS":       min_inliers,
                "HFOV":              hfov,
                "VFOV":              vfov,
                # Validation tolerances
                "TOL_FOCAL_PERCENT": tol_focal,
                "TOL_CENTER_PIXELS": tol_center,
                "TOL_ANGLE_DEG":     tol_angle,
            }
            if self.config["USER_MIN_IMAGES"] < 1:
                raise ValueError("Min images must be at least 1.")
            if self.config["PATTERN_SIZE"][0] < 3 or self.config["PATTERN_SIZE"][1] < 3:
                raise ValueError("Pattern dimensions must be at least 3.")
            if self.config["SQUARE_SIZE"] <= 0:
                raise ValueError("Square size must be greater than 0.")
            if not self.config["DEVICE_PATH"].strip():
                raise ValueError("Device path must not be empty (e.g. /dev/video2).")

            self._warn_fov(self.config["IMAGE_RESOLUTION"],
                           self.config["DISTORTION_MODEL"].lower(), hfov, vfov)
            self.root.destroy()
        except Exception as e:
            bridge.show_message("error", "Invalid Input", f"Please enter valid parameters.\nError: {e}")

    # ------------------------------------------------------------------
    # Upload-mode config screen
    # ------------------------------------------------------------------
    def create_upload_config_screen(self):
        self.clear_window()

        tk.Label(self.root, text="Upload Configuration", font=("Helvetica", 16, "bold")).pack(pady=15)

        nav = tk.Frame(self.root)
        nav.pack(side="bottom", fill="x", pady=(6, 12))
        tk.Button(nav, text="← Back to Camera Tools", font=("Helvetica", 10),
                  command=self.create_tool_selection_screen).pack(pady=(6, 0))
        tk.Button(nav, text="← Back", font=("Helvetica", 10),
                  command=self.create_mode_selection_screen).pack()
        tk.Button(nav, text="CALIBRATE FROM IMAGES", font=("Helvetica", 12, "bold"),
                  bg="#FF9800", fg="white", width=25,
                  command=self.submit_upload_config).pack()

        frame = tk.Frame(self.root)
        frame.pack(padx=20, fill="both", expand=True)

        tk.Label(frame, text="Image Folder:").grid(row=0, column=0, sticky="w", pady=5)
        folder_frame = tk.Frame(frame)
        folder_frame.grid(row=0, column=1, sticky="ew", pady=5)
        self.upload_folder_var = tk.StringVar(value="")
        tk.Entry(folder_frame, textvariable=self.upload_folder_var, width=40).pack(side="left", fill="x", expand=True)
        tk.Button(folder_frame, text="Browse…", command=self._browse_folder).pack(side="left", padx=5)

        tk.Label(frame, text="Pattern Size (Cols x Rows):").grid(row=1, column=0, sticky="w", pady=5)
        pat_frame = tk.Frame(frame)
        pat_frame.grid(row=1, column=1, sticky="ew")
        self.upload_pat_c_var = tk.IntVar(value=11)
        self.upload_pat_r_var = tk.IntVar(value=11)
        tk.Entry(pat_frame, textvariable=self.upload_pat_c_var, width=8).pack(side="left")
        tk.Label(pat_frame, text=" x ").pack(side="left")
        tk.Entry(pat_frame, textvariable=self.upload_pat_r_var, width=8).pack(side="left")

        tk.Label(frame, text="Square Size (mm):").grid(row=2, column=0, sticky="w", pady=5)
        self.upload_sq_size_var = tk.DoubleVar(value=80.0)
        tk.Entry(frame, textvariable=self.upload_sq_size_var).grid(row=2, column=1, sticky="ew", pady=5)

        tk.Label(frame, text="Lens FOV (H x V, deg):").grid(row=3, column=0, sticky="w", pady=5)
        ufov_frame = tk.Frame(frame)
        ufov_frame.grid(row=3, column=1, sticky="ew")
        self.upload_hfov_var = tk.DoubleVar(value=DEFAULT_HFOV)
        self.upload_vfov_var = tk.DoubleVar(value=DEFAULT_VFOV)
        tk.Entry(ufov_frame, textvariable=self.upload_hfov_var, width=8).pack(side="left")
        tk.Label(ufov_frame, text=" x ").pack(side="left")
        tk.Entry(ufov_frame, textvariable=self.upload_vfov_var, width=8).pack(side="left")
        tk.Label(frame, text="Must match the lens and resolution these images were captured at.",
                 fg="gray", font=("Helvetica", 8), wraplength=520, justify="left").grid(
            row=4, column=0, columnspan=2, sticky="w")

        tk.Label(frame, text="Distortion Model:").grid(row=5, column=0, sticky="w", pady=5)
        self.upload_dist_model_var = tk.StringVar(value="fisheye")
        combo = ttk.Combobox(
            frame, textvariable=self.upload_dist_model_var,
            values=["fisheye", "pinhole", "pinhole_rational"], state="readonly"
        )
        combo.grid(row=5, column=1, sticky="ew", pady=5)

        self.upload_visualize_var = tk.BooleanVar(value=True)
        tk.Checkbutton(frame, text="Visualize Validation Orthogonality",
                       variable=self.upload_visualize_var).grid(row=6, column=0, columnspan=2, pady=5)



    def _browse_folder(self):
        current_val = self.upload_folder_var.get().strip()
        if current_val and os.path.isdir(current_val):
            init_dir = current_val
        elif os.path.isdir("images"):
            init_dir = os.path.abspath("images")
        elif os.path.isdir("output"):
            init_dir = os.path.abspath("output")
        elif os.path.exists(os.path.expanduser("~")):
            init_dir = os.path.expanduser("~")
        else:
            init_dir = os.getcwd()

        folder = bridge.ask_directory(
            title="Select folder containing calibration images",
            initialdir=init_dir
        )
        if folder:
            self.upload_folder_var.set(folder)

    def submit_upload_config(self):
        try:
            folder = self.upload_folder_var.get().strip()
            if not folder or not os.path.isdir(folder):
                raise ValueError("Please select a valid image folder.")
            self.config = {
                "APP_MODE": "calibrate",
                "CAPTURE_MODE": "upload",
                "IMAGE_FOLDER": folder,
                "PATTERN_SIZE": (self.upload_pat_c_var.get(), self.upload_pat_r_var.get()),
                "SQUARE_SIZE": self.upload_sq_size_var.get(),
                "DISTORTION_MODEL": self.upload_dist_model_var.get(),
                "VISUALIZE_VALIDATION": self.upload_visualize_var.get(),
                "HFOV": self.upload_hfov_var.get(),
                "VFOV": self.upload_vfov_var.get(),
                "USER_MIN_IMAGES": 4,  # minimal; all uploaded images are used
                "OVERRIDE_MIN_IMAGES": False,
            }
            if self.config["PATTERN_SIZE"][0] < 3 or self.config["PATTERN_SIZE"][1] < 3:
                raise ValueError("Pattern dimensions must be at least 3.")
            if self.config["SQUARE_SIZE"] <= 0:
                raise ValueError("Square size must be greater than 0.")
            if not (1.0 < self.config["HFOV"] < 180.0):
                raise ValueError("HFOV must be between 1 and 180 degrees.")
            if not (1.0 < self.config["VFOV"] < 180.0):
                raise ValueError("VFOV must be between 1 and 180 degrees.")
            self.root.destroy()
        except Exception as e:
            bridge.show_message("error", "Invalid Input", f"Please enter valid parameters.\nError: {e}")

    @staticmethod
    def _warn_fov(img_size, model_key, hfov, vfov):
        """
        Advisory only. A warning must never stop the user launching, so any
        failure here (including a dialog backend that cannot show warnings)
        falls back to printing and carries on.
        """
        try:
            ok, msg, _ = fov_consistency(img_size, model_key, hfov, vfov)
            if ok:
                return
            try:
                bridge.show_message("warning", "Check the Lens FOV", msg)
            except Exception:
                print("[!] " + msg.replace("\n\n", "\n"))
        except Exception as e:
            print(f"[!] Could not check FOV consistency: {e}")

    @staticmethod
    def make_scrollable(parent):
        """
        Wrap `parent` in a vertically scrollable canvas and return the frame
        to put widgets in. The Advanced tab is taller than the window on many
        screens, so without this the lower settings (and sometimes the LAUNCH
        button) are simply unreachable.
        """
        canvas = tk.Canvas(parent, highlightthickness=0, borderwidth=0)
        vbar = ttk.Scrollbar(parent, orient="vertical", command=canvas.yview)
        inner = tk.Frame(canvas)

        window_id = canvas.create_window((0, 0), window=inner, anchor="nw")
        inner.bind("<Configure>",
                   lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.bind("<Configure>",
                    lambda e: canvas.itemconfigure(window_id, width=e.width))
        canvas.configure(yscrollcommand=vbar.set)
        canvas.pack(side="left", fill="both", expand=True)
        vbar.pack(side="right", fill="y")

        def _on_wheel(event):
            if getattr(event, "num", None) == 4:
                delta = -1
            elif getattr(event, "num", None) == 5:
                delta = 1
            else:
                delta = -1 if event.delta > 0 else 1
            canvas.yview_scroll(delta, "units")

        # Bind only while the pointer is over this canvas, so the wheel does
        # not hijack scrolling elsewhere in the app.
        def _bind(_=None):
            for seq in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
                canvas.bind_all(seq, _on_wheel)

        def _unbind(_=None):
            for seq in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
                canvas.unbind_all(seq)

        canvas.bind("<Enter>", _bind)
        canvas.bind("<Leave>", _unbind)
        inner.bind("<Enter>", _bind)
        return inner

    def clear_window(self):
        for widget in self.root.winfo_children():
            widget.destroy()


def run_gui():
    root = tk.Tk()
    app = CalibrationGUI(root)
    root.mainloop()
    return app.config


# ==========================================
# HELPERS
# ==========================================
def calibration_search_dirs():
    """
    Directories a calibration YAML plausibly lives in, most likely first.

    Anchored on the SCRIPT's location rather than the process working
    directory: under Docker the app is launched from wherever the entrypoint
    happens to sit, so a relative "output" can resolve to nothing even though
    /app/output is right there.
    """
    here = data_dir()
    cands = [
        os.path.join(here, "output"),
        here,
        os.path.join(os.getcwd(), "output"),
        os.getcwd(),
        os.path.expanduser("~"),
    ]
    seen, out = set(), []
    for d in cands:
        try:
            real = os.path.realpath(d)
        except Exception:
            continue
        if real not in seen and os.path.isdir(real):
            seen.add(real)
            out.append(real)
    return out


def find_calibration_yamls(limit=40):
    """
    Every readable calibration file (XML or YAML) in the search directories,
    newest first.

    Only files that actually parse as camera parameters are returned, so a
    random YAML sitting in the folder is not offered as a calibration.
    """
    found = []
    for d in calibration_search_dirs():
        try:
            names = os.listdir(d)
        except OSError:
            continue
        for name in names:
            if not name.lower().endswith((".xml", ".yaml", ".yml")):
                continue
            full = os.path.join(d, name)
            if not os.path.isfile(full):
                continue
            try:
                load_camera_params(full)
            except Exception:
                continue          # not a calibration file - skip it silently
            try:
                found.append((os.path.getmtime(full), full))
            except OSError:
                found.append((0.0, full))
        if len(found) >= limit:
            break
    found.sort(key=lambda t: -t[0])
    return [f for _, f in found[:limit]]


# Distortion-model names seen in the wild, mapped to the three this tool uses.
# ROS camera_info files in particular use their own vocabulary.
MODEL_ALIASES = {
    "fisheye": "fisheye", "equidistant": "fisheye", "kannala_brandt": "fisheye",
    "kannalabrandt": "fisheye", "fov": "fisheye",
    "pinhole": "pinhole", "plumb_bob": "pinhole", "plumbbob": "pinhole",
    "radtan": "pinhole", "rad_tan": "pinhole", "brown_conrady": "pinhole",
    "pinhole_rational": "pinhole_rational", "rational": "pinhole_rational",
    "rational_polynomial": "pinhole_rational", "rational_model": "pinhole_rational",
}


def _yaml_matrix(node, name):
    """
    Coerce a YAML value into a flat float array.

    Accepts an OpenCV-style {rows, cols, data} block, a nested list of rows,
    or a plain flat list - all three turn up in calibration files written by
    different tools.
    """
    if node is None:
        return None
    if isinstance(node, dict):
        data = node.get("data")
        if data is None:
            raise ValueError(f"'{name}' has no 'data' entry.")
        arr = np.asarray(data, dtype=np.float64).ravel()
        rows, cols = node.get("rows"), node.get("cols")
        if rows and cols and int(rows) * int(cols) != arr.size:
            raise ValueError(f"'{name}' declares {rows}x{cols} = {int(rows) * int(cols)} "
                             f"values but carries {arr.size}.")
        return arr
    try:
        return np.asarray(node, dtype=np.float64).ravel()
    except (TypeError, ValueError):
        raise ValueError(f"'{name}' is not numeric data.") from None


def _load_yaml_plain(path):
    """
    Read a plain YAML calibration file with PyYAML.

    Handles files that OpenCV's FileStorage refuses: no '%YAML:1.0' header,
    no '!!opencv-matrix' tags, keys in any order. Unknown tags are ignored
    rather than raising, so a FileStorage-flavoured file still parses here if
    it ever reaches this path.
    """
    class _Loose(yaml.SafeLoader):
        pass

    _Loose.add_multi_constructor(
        "", lambda loader, suffix, node: loader.construct_mapping(node, deep=True)
        if isinstance(node, yaml.MappingNode) else loader.construct_sequence(node, deep=True))

    text = open(path, "r", encoding="utf-8", errors="replace").read()
    # '%YAML:1.0' (OpenCV's spelling, no space) is not a valid YAML directive.
    if text.lstrip().startswith("%YAML"):
        text = text.split("\n", 1)[1] if "\n" in text else ""
    try:
        doc = yaml.load(text, Loader=_Loose)
    except yaml.YAMLError as e:
        raise ValueError(f"Not valid YAML: {str(e).splitlines()[0]}") from None
    if not isinstance(doc, dict):
        raise ValueError("YAML does not contain a mapping of calibration fields.")
    return doc


def _first_key(doc, *names):
    for n in names:
        if n in doc:
            return doc[n]
    return None


def load_camera_params(path):
    """
    Read a calibration file and return {K, dist, model, size, rms, path}.

    Two formats are accepted:

    1. OpenCV FileStorage YAML - what this tool writes.
    2. Plain YAML - hand-written or produced by another tool. `camera_matrix`
       and `distortion_coefficients` may be {rows, cols, data} blocks, nested
       lists or flat lists; if `camera_matrix` is absent, scalar fx/fy/cx/cy
       are used instead. ROS distortion-model names (plumb_bob,
       rational_polynomial, equidistant) are recognised.

    `distortion_model` is optional: with no usable name the model is inferred
    from the coefficient count (4 fisheye, 5 pinhole, 8 rational).

    Raises ValueError with a readable message on anything malformed, since
    this is user-supplied input.
    """
    if not os.path.isfile(path):
        raise ValueError(f"File not found: {path}")

    K = dist = None
    model = ""
    size = None
    rms = None
    fmt = "plain"

    # --- 1. OpenCV FileStorage -------------------------------------------
    fs = None
    try:
        fs = cv2.FileStorage(path, cv2.FILE_STORAGE_READ)
    except Exception:
        fs = None                      # raises, rather than returning closed, on plain YAML
    if fs is not None and fs.isOpened():
        try:
            k_node = fs.getNode("camera_matrix")
            d_node = fs.getNode("distortion_coefficients")
            if k_node.empty() and not fs.getNode("Intrinsic").empty():
                # This tool's camera_params.xml (save_camera_xml).
                K = fs.getNode("Intrinsic").mat()
                dist = fs.getNode("Distortion_Coefficient").mat()
                m_node = fs.getNode("Calibration_Model")
                model = m_node.string() if not m_node.empty() else ""
                w_node, h_node = fs.getNode("image_Width"), fs.getNode("image_Height")
                if not w_node.empty() and not h_node.empty():
                    size = (int(w_node.real()), int(h_node.real()))
                r_node = fs.getNode("Mean_Reprojection_Error")
                rms = float(r_node.real()) if not r_node.empty() else None
                fmt = "xml"
            elif not k_node.empty() and not d_node.empty():
                K = k_node.mat()
                dist = d_node.mat()
                m_node = fs.getNode("distortion_model")
                model = m_node.string() if not m_node.empty() else ""
                w_node, h_node = fs.getNode("image_width"), fs.getNode("image_height")
                if not w_node.empty() and not h_node.empty():
                    size = (int(w_node.real()), int(h_node.real()))
                r_node = fs.getNode("reprojection_error")
                rms = float(r_node.real()) if not r_node.empty() else None
                fmt = "opencv"
        except Exception:
            K = dist = None            # fall through to the plain-YAML reader
            fmt = "plain"
        finally:
            fs.release()

    # --- 2. Plain YAML ----------------------------------------------------
    if K is None or dist is None:
        doc = _load_yaml_plain(path)

        K_flat = _yaml_matrix(_first_key(doc, "camera_matrix", "K", "intrinsics"), "camera_matrix")
        if K_flat is None:
            fx = _first_key(doc, "fx"); fy = _first_key(doc, "fy")
            cx = _first_key(doc, "cx"); cy = _first_key(doc, "cy")
            if None in (fx, fy, cx, cy):
                raise ValueError("No 'camera_matrix' and no complete fx/fy/cx/cy set.")
            K_flat = np.array([fx, 0.0, cx, 0.0, fy, cy, 0.0, 0.0, 1.0], dtype=np.float64)
        if K_flat.size != 9:
            raise ValueError(f"'camera_matrix' needs 9 values, found {K_flat.size}.")
        K = K_flat.reshape(3, 3)

        dist = _yaml_matrix(
            _first_key(doc, "distortion_coefficients", "dist_coeffs", "distortion", "D"),
            "distortion_coefficients")
        if dist is None:
            raise ValueError("No 'distortion_coefficients' (or 'D' / 'dist_coeffs') found.")

        model = str(_first_key(doc, "distortion_model", "camera_model", "model") or "")
        w = _first_key(doc, "image_width", "width")
        h = _first_key(doc, "image_height", "height")
        if w is not None and h is not None:
            size = (int(w), int(h))
        r = _first_key(doc, "reprojection_error", "rms", "rms_error")
        rms = float(r) if r is not None else None

    K = np.asarray(K, dtype=np.float64).reshape(3, 3)
    dist = np.asarray(dist, dtype=np.float64).ravel()

    key = MODEL_ALIASES.get(str(model).strip().lower().replace("-", "_"), "")
    if not key:
        # No usable name: infer from how many coefficients there are.
        key = {4: "fisheye", 5: "pinhole", 8: "pinhole_rational"}.get(dist.size, "")
        if not key:
            raise ValueError(f"Cannot tell which distortion model this is: "
                             f"model name '{model}' is unrecognised and {dist.size} "
                             f"coefficients matches none of 4 (fisheye), 5 (pinhole) "
                             f"or 8 (rational).")
    if dist.size != EXPECTED_DIST_COEFFS[key]:
        raise ValueError(f"Model '{key}' expects {EXPECTED_DIST_COEFFS[key]} coefficients "
                         f"but the file has {dist.size}.")
    if not np.isfinite(K).all() or not np.isfinite(dist).all():
        raise ValueError("Camera matrix or distortion coefficients contain non-finite values.")
    if K[0, 0] <= 0 or K[1, 1] <= 0:
        raise ValueError(f"Non-positive focal length in the file (fx={K[0, 0]}, fy={K[1, 1]}).")

    return {"K": K, "dist": dist, "model": key, "size": size, "rms": rms,
            "path": path, "format": fmt}


def _yaml_num(v):
    """Shortest round-trip decimal for a float - no precision lost, no noise."""
    return repr(float(v))


def _yaml_block(name, arr, rows, cols):
    lines = [f"{name}:", f"  rows: {rows}", f"  cols: {cols}", "  data:"]
    lines += [f"    - {_yaml_num(v)}" for v in np.asarray(arr, dtype=np.float64).ravel()]
    return "\n".join(lines)


CALIBRATION_FILENAME = "camera_params.xml"


def _cv_num(v):
    """
    A double the way OpenCV's FileStorage prints it: the shortest exact
    digits, padded with zeros to 16 decimals (-3.0441869196689500e-02).
    Plain %.16e would print -3.0441869196689501e-02 - the same double, but
    not the same text as files written by OpenCV.
    """
    mant, exp = np.format_float_scientific(float(v), unique=True, exp_digits=2).split("e")
    whole, _, frac = mant.partition(".")
    return f"{whole}.{(frac + '0' * 16)[:16]}e{exp}"


def _xml_matrix(name, arr, rows, cols):
    """An OpenCV-style matrix block: one row per line."""
    a = np.asarray(arr, dtype=np.float64).reshape(rows, cols)
    lines = [f'<{name} type_id="opencv-matrix">', f"<rows>{rows}</rows>", f"<cols>{cols}</cols>",
             "<dt>d</dt>", "<data>"]
    # OpenCV's spacing: a row starts at column 4, or column 3 when its first
    # value is negative, and values are separated by one space.
    lines += [("    " if row[0] >= 0 else "   ") + " ".join(_cv_num(v) for v in row) for row in a]
    lines += ["</data>", f"</{name}>"]
    return "\n".join(lines)


def save_camera_xml(path, K, dist, model, size, rms=None, num_frames=0,
                    hfov=None, vfov=None, z_actual=None, z_estimated=None, scale=None,
                    serial=None, cam_location=None):
    """
    Write camera_params.xml - the calibration file this tool produces.

    The layout is fixed by the software that consumes it (OpenCV FileStorage
    XML): intrinsics, the fisheye and the generic distortion vectors, the
    reprojection error, an empty extrinsic, the model and the validation
    numbers, plus the camera's serial number when there is one (quoted, like
    the date, so its 14 digits are read back as text). Validation values that were not measured are written as -1
    (Zactual / Zestimated) and 1 (scalefactor), as the YAML used to.

    Raises ValueError on a missing or non-finite K or D, as save_camera_params
    does: a calibration file with garbage in it is worse than none.
    """
    if K is None or dist is None:
        raise ValueError("Cannot write calibration: camera matrix or distortion coefficients missing.")
    K = np.asarray(K, dtype=np.float64).reshape(3, 3)
    dist = np.asarray(dist, dtype=np.float64).ravel()
    if not np.isfinite(K).all() or not np.isfinite(dist).all() or dist.size == 0:
        raise ValueError("Cannot write calibration: non-finite or empty camera matrix / distortion.")
    if K[0, 0] <= 0 or K[1, 1] <= 0:
        raise ValueError(f"Cannot write calibration: non-positive focal length "
                         f"(fx={K[0, 0]}, fy={K[1, 1]}).")
    key = MODEL_ALIASES.get(str(model).strip().lower().replace("-", "_"), "") or \
        {4: "fisheye", 5: "pinhole", 8: "pinhole_rational"}.get(dist.size, str(model))
    fisheye = key == "fisheye"
    w, h = (int(size[0]), int(size[1])) if size is not None else (0, 0)

    def num(v, default):
        v = default if v is None else float(v)
        return repr(float(v)) if np.isfinite(v) else repr(float(default))

    out = ['<?xml version="1.0"?>', "<opencv_storage>", "",
           f'<calibration_Time>"{time.strftime("%Y-%m-%d")}"</calibration_Time>',
           ] + ([f'<serial_Number>"{serial}"</serial_Number>'] if serial else []) + (
               [f'<cam_location>"{cam_location}"</cam_location>'] if cam_location else []) + [
           f"<numFrames>{int(num_frames)}</numFrames>", "",
           f"<image_Height>{h}</image_Height>", f"<image_Width>{w}</image_Width>", "",
           "<isvalidIntrensic>1</isvalidIntrensic>", "",
           _xml_matrix("Intrinsic", K, 3, 3), "",
           # The fisheye block holds the four fisheye coefficients; for a
           # pinhole model it is zeros and Distortion_Coefficient carries them.
           _xml_matrix("Distortion_Fisheye", dist if fisheye else np.zeros(4), 4, 1), "",
           _xml_matrix("Distortion_Coefficient", dist, dist.size, 1), "",
           f"<Mean_Reprojection_Error>{num(rms, -1.0)}</Mean_Reprojection_Error>", "",
           "<isvalidExtrensic>0</isvalidExtrensic>", "",
           '<Extrensic type_id="opencv-matrix">', "<rows>4</rows>", "<cols>4</cols>",
           "<dt>d</dt>", "<data>"] + ["    0. 0. 0. 0."] * 4 + ["</data>", "</Extrensic>", "",
           f"<Fisheye>{1 if fisheye else 0}</Fisheye>",
           f"<Calibration_Model>{key}</Calibration_Model>", "",
           f"<HFOV>{num(hfov, 0.0)}</HFOV>", f"<VFOV>{num(vfov, 0.0)}</VFOV>",
           f"<Zactual_mm>{num(z_actual, -1.0)}</Zactual_mm>",
           f"<Zestimated_mm>{num(z_estimated, -1.0)}</Zestimated_mm>",
           f"<scalefactor>{num(scale, 1.0)}</scalefactor>", "",
           "</opencv_storage>", ""]
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(out))
    return path


def save_camera_params(path, K, dist, model, size=None, rms=None, extra=None):
    """
    Write calibration parameters in this project's canonical plain-YAML form.

    Plain YAML rather than OpenCV FileStorage, because FileStorage files are
    awkward to read or hand-edit outside OpenCV (the '%YAML:1.0' header and
    '!!opencv-matrix' tags make most YAML parsers refuse them outright).
    This format loads with any YAML library, and the scalar fx/fy/cx/cy
    duplicates make it readable at a glance.

    Raises ValueError if the camera matrix or distortion coefficients are
    missing, the wrong shape, or non-finite - a calibration file with a
    missing K or D is worse than no file at all, since everything downstream
    would silently use garbage.
    """
    if K is None:
        raise ValueError("Cannot write calibration: camera matrix (K) is missing.")
    if dist is None:
        raise ValueError("Cannot write calibration: distortion coefficients (D) are missing.")

    K = np.asarray(K, dtype=np.float64)
    if K.size != 9:
        raise ValueError(f"Cannot write calibration: camera matrix needs 9 values, got {K.size}.")
    K = K.reshape(3, 3)
    dist = np.asarray(dist, dtype=np.float64).ravel()
    if dist.size == 0:
        raise ValueError("Cannot write calibration: distortion coefficients are empty.")
    if not np.isfinite(K).all():
        raise ValueError("Cannot write calibration: camera matrix has non-finite values.")
    if not np.isfinite(dist).all():
        raise ValueError("Cannot write calibration: distortion coefficients have non-finite values.")
    if K[0, 0] <= 0 or K[1, 1] <= 0:
        raise ValueError(f"Cannot write calibration: non-positive focal length "
                         f"(fx={K[0, 0]}, fy={K[1, 1]}).")

    key = MODEL_ALIASES.get(str(model).strip().lower().replace("-", "_"), "")
    if not key:
        key = {4: "fisheye", 5: "pinhole", 8: "pinhole_rational"}.get(dist.size, "")
    if key and dist.size != EXPECTED_DIST_COEFFS[key]:
        raise ValueError(f"Cannot write calibration: model '{key}' expects "
                         f"{EXPECTED_DIST_COEFFS[key]} coefficients, got {dist.size}.")

    out = ["# Camera calibration parameters",
           "# Plain YAML - readable by any YAML parser, not just OpenCV FileStorage.",
           ""]
    out.append(_yaml_block("camera_matrix", K, 3, 3))
    out.append("")
    out.append(_yaml_block("distortion_coefficients", dist, 1, int(dist.size)))
    out.append("")
    if key:
        out.append(f"distortion_model: {key}")
    if size is not None:
        out.append(f"image_width: {int(size[0])}")
        out.append(f"image_height: {int(size[1])}")
    if rms is not None and np.isfinite(rms):
        out.append(f"reprojection_error: {_yaml_num(rms)}")
    out.append("")
    out.append("# Convenience scalars - identical to the camera_matrix above.")
    out.append(f"fx: {_yaml_num(K[0, 0])}")
    out.append(f"fy: {_yaml_num(K[1, 1])}")
    out.append(f"cx: {_yaml_num(K[0, 2])}")
    out.append(f"cy: {_yaml_num(K[1, 2])}")
    if extra:
        out.append("")
        for k, v in extra.items():
            if v is None:
                continue
            out.append(f"{k}: {_yaml_num(v) if isinstance(v, (int, float, np.floating)) else v}")
    out.append("")

    with open(path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(out))
    return path


def normalize_camera_params_file(src, dst=None):
    """
    Rewrite any accepted calibration file into the canonical format.

    Writes a NEW file rather than editing in place - the source may be
    someone else's, or the only copy. `dst` defaults to '<stem>_normalized.yaml'
    beside the source, falling back to the current directory if that location
    is not writable.
    """
    params = load_camera_params(src)
    if dst is None:
        stem = os.path.splitext(os.path.basename(src))[0]
        dst = os.path.join(os.path.dirname(os.path.abspath(src)), f"{stem}_normalized.yaml")
    try:
        return save_camera_params(dst, params["K"], params["dist"], params["model"],
                                  params["size"], params["rms"])
    except OSError:
        fallback = os.path.join(os.getcwd(), os.path.basename(dst))
        return save_camera_params(fallback, params["K"], params["dist"], params["model"],
                                  params["size"], params["rms"])


def scale_intrinsics(K, cal_size, stream_size):
    """
    Rescale K when streaming at a different resolution than the calibration.

    Valid only when the capture mode is a pure rescale of the same field of
    view. If the aspect ratio changes the mode is almost certainly cropping,
    and a scaled K would be wrong - the caller is told so rather than being
    given a silently bad matrix.
    """
    cw, ch = cal_size
    sw, sh = stream_size
    if (cw, ch) == (sw, sh):
        return K.copy(), None
    sx, sy = sw / float(cw), sh / float(ch)
    K2 = K.copy()
    K2[0, 0] *= sx; K2[0, 2] *= sx
    K2[1, 1] *= sy; K2[1, 2] *= sy
    warn = None
    if abs((cw / float(ch)) - (sw / float(sh))) > 0.01:
        warn = (f"Calibration was done at {cw}x{ch} but the stream is {sw}x{sh}, and the "
                f"aspect ratio differs. A different-aspect mode usually CROPS the sensor "
                f"rather than rescaling it, so simply scaling the intrinsics is not correct. "
                f"Recalibrate at the streaming resolution for trustworthy results.")
    else:
        warn = (f"Calibration was done at {cw}x{ch}; intrinsics scaled by "
                f"{sx:.3f} for the {sw}x{sh} stream.")
    return K2, warn


def build_undistort_maps(K, dist, model, size, zoom=1.0):
    """
    Precompute remap tables once, so each frame costs a single cv2.remap.

    The output matrix is the SOURCE K, straight through - no
    estimateNewCameraMatrixForUndistortRectify, no getOptimalNewCameraMatrix.
    That keeps the corrected image at exactly the same scale as the raw one,
    which is the only way a side-by-side comparison means anything: whatever
    differs between the two panes is the undistortion itself.

    `zoom` is applied by scaling fx and fy (the principal point is left
    alone, so the zoom is centred on the optical axis): >1 magnifies and
    crops in, <1 pulls back and reveals more of the undistorted field.

    Returns (map1, map2, K_new).
    """
    w, h = size
    zoom = float(np.clip(zoom, 0.2, 5.0))
    K = np.asarray(K, dtype=np.float64)

    K_new = K.copy()
    K_new[0, 0] *= zoom
    K_new[1, 1] *= zoom

    if model == "fisheye":
        D = np.asarray(dist, dtype=np.float64).reshape(4, 1)
        m1, m2 = cv2.fisheye.initUndistortRectifyMap(
            K, D, np.eye(3), K_new, (w, h), cv2.CV_16SC2)
    else:
        D = np.asarray(dist, dtype=np.float64).reshape(1, -1)
        m1, m2 = cv2.initUndistortRectifyMap(
            K, D, np.eye(3), K_new, (w, h), cv2.CV_16SC2)
    return m1, m2, K_new


def _label_bar(img, text, colour=(255, 255, 255)):
    """Caption strip across the top of a pane."""
    h, w = img.shape[:2]
    s = max(1.0, w / 1280.0)
    bar = int(38 * s)
    roi = img[0:bar, 0:w]
    roi[:] = cv2.addWeighted(roi, 0.35, np.zeros_like(roi), 0.0, 0.0)
    cv2.putText(img, text, (int(14 * s), int(27 * s)), cv2.FONT_HERSHEY_SIMPLEX,
                0.75 * s, colour, max(2, int(2 * s)), cv2.LINE_AA)


def _draw_ref_grid(img, step_frac=0.1):
    """Straight reference lines - the quickest way to judge a rectification."""
    h, w = img.shape[:2]
    for i in range(1, int(1 / step_frac)):
        x = int(w * i * step_frac); y = int(h * i * step_frac)
        cv2.line(img, (x, 0), (x, h), (0, 220, 255), 1, cv2.LINE_AA)
        cv2.line(img, (0, y), (w, y), (0, 220, 255), 1, cv2.LINE_AA)


def fit_window_to_screen(window_name, frame_w, frame_h, screen_fraction=0.9):
    """
    Size an OpenCV window to fill most of the screen while keeping the
    camera's aspect ratio. Falls back to a large fixed size if the screen
    dimensions cannot be queried (e.g. no X display info available).
    """
    try:
        probe = tk.Tk()
        probe.withdraw()
        avail_w = int(probe.winfo_screenwidth() * screen_fraction)
        avail_h = int(probe.winfo_screenheight() * screen_fraction)
        probe.destroy()
    except Exception:
        avail_w, avail_h = 1600, 900

    scale = min(avail_w / float(frame_w), avail_h / float(frame_h))
    scale = max(scale, 1.0) if frame_w < avail_w and frame_h < avail_h else scale
    win_w, win_h = int(frame_w * scale), int(frame_h * scale)
    cv2.resizeWindow(window_name, win_w, win_h)
    return win_w, win_h


RAW_SUBDIR = "raw"          # every frame the collector accepted, kept intact
INLIER_SUBDIR = "inliers"   # the subset calibration actually used, rebuilt each run


def _noop_fit_window(*args, **kwargs):
    """
    No-op stand-in for fit_window_to_screen().

    The original opened a throwaway tk.Tk() purely to read the X screen size,
    which both requires a display and is meaningless here -- the browser
    scales the canvas to whatever the operator's viewport is.
    """
    return None


def _slugify(name):
    """Filesystem-safe fragment of a user-supplied session name."""
    keep = []
    for ch in (name or "").strip():
        keep.append(ch if (ch.isalnum() or ch in "._-") else "-")
    slug = "".join(keep).strip("-.")
    while "--" in slug:
        slug = slug.replace("--", "-")
    return slug[:48]


def new_session_dir(sessions_root, name=""):
    """
    A fresh, never-reused folder for one finished session.

    Named <name>_<timestamp> (the serial number first, so one camera's
    sessions sort together), or just <timestamp> without a name, with a
    numeric suffix in the unlikely case of two sessions finishing in the same
    second. Slugging also means a session
    name can never escape sessions/ - "../../etc" becomes "etc".
    """
    stamp = time.strftime("%Y%m%d_%H%M%S")
    slug = _slugify(name)
    base = f"{slug}_{stamp}" if slug else stamp
    path = os.path.join(sessions_root, base)
    n = 1
    while os.path.exists(path):
        path = os.path.join(sessions_root, f"{base}-{n}")
        n += 1
    os.makedirs(path, exist_ok=True)
    return path


# The plan, written beside each session's output so the reasoning survives
# the dialog that produced it.
PLAN_FILENAME = "calibration_plan.txt"

# Simple mode's record of the session: every focus check, calibration and
# validation verdict, appended as it happens, in place of the results panel.
SESSION_LOG_FILENAME = "session_log.txt"


def _focus_tool(config):
    """The standalone focus checker (focus_tool.py), not a calibration."""
    return config.get("APP_MODE") == "focus"


def _logs_results(config):
    """Verdicts go to session_log.txt instead of a results panel."""
    return (str(config.get("USER_LEVEL", "")).lower() == "simple"
            or _focus_tool(config))


def _session_log(output_dir, title, verdict, rows=(), lines=()):
    """
    Append one entry to session_log.txt:

        [14:05:12] CALIBRATION - PASS
            RMS px ........ 0.2992
            ...
            | the run's own printed report, indented

    Never raises: losing a log line must not cost the operator a calibration.
    """
    import datetime
    out = [f"[{datetime.datetime.now():%H:%M:%S}] {title} - {verdict}"]
    for k, v in rows:
        if v is not None and v != "":
            out.append(f"    {k:<18} {v}")
    report = [ln.rstrip() for ln in lines if str(ln).strip()]
    if report:
        out.append("    report:")
        out.extend(f"    | {ln}" for ln in report)
    try:
        with open(os.path.join(output_dir, SESSION_LOG_FILENAME), "a", encoding="utf-8") as f:
            f.write("\n".join(out) + "\n\n")
    except OSError as e:
        print(f"[!] Could not write {SESSION_LOG_FILENAME}: {e}")
        return
    print(f"[log] {title}: {verdict} - written to {SESSION_LOG_FILENAME}")


def _num(x, d):
    return None if x is None else f"{x:.{d}f}"


def _log_result(output_dir, r):
    """A results-panel payload, as a session_log.txt entry."""
    kind = r.get("kind")
    if kind == "focus":
        verdict = {"ok": "PASS", "warn": "SOFT"}.get(r.get("status"), "FAIL")
        rows = [("result", r.get("headline")),
                ("merit / 100", _num(r.get("merit"), 0)),
                ("sigma px", _num(r.get("sigma"), 2)),
                ("MTF50 cyc/px", _num(r.get("mtf50"), 3)),
                ("edges used", f"{r.get('n_used')} / {r.get('n_total')}"),
                ("board cover %", _num(r.get("board_cover"), 1))]
        _session_log(output_dir, "FOCUS MEASUREMENT", verdict, rows, r.get("report") or ())
        return

    verdict = "PASS" if r.get("status") == "ok" else "FAIL"
    size = r.get("size")
    K, D = r.get("K"), r.get("D")
    rows = [("result", r.get("headline")),
            ("model", r.get("model")),
            ("resolution", "x".join(map(str, size)) if size else None),
            ("RMS px", _num(r.get("rms"), 4)),
            ("inliers", f"{r.get('inliers')} / {r.get('captured')}")]
    if K:
        rows.append(("fx fy", f"{K[0][0]:.4f} {K[1][1]:.4f}"))
        rows.append(("cx cy", f"{K[0][2]:.4f} {K[1][2]:.4f}"))
    if D:
        rows.append(("D", " ".join(f"{x:.6f}" for x in D)))
    v = r.get("validation")
    if v:
        rows += [("Z actual mm", _num(v.get("z_actual"), 1)),
                 ("Z estimated mm", _num(v.get("z_estimated"), 1)),
                 ("scale", _num(v.get("scale"), 4))]
    rows.append(("calibration file", r.get("yaml")))
    _session_log(output_dir, "VALIDATION" if kind == "validation" else "CALIBRATION",
                 verdict, rows, r.get("report") or ())


def _report_result(collector, payload):
    """Results panel in Advanced, a session_log.txt entry in Simple."""
    if _logs_results(collector.config):
        _log_result(collector.output_dir, payload)
    else:
        bridge.publish_result(payload)


def archive_session(output_dir, session_name=""):
    """
    Copy the keepers out of output/ into sessions/<timestamp>[_<name>]/.

    Called at the END of a session, so the yaml and the validation image
    exist by now - the old images/ sync ran at the start of calibration and
    could only ever capture raw frames.

    Only raw frames, the validation image and the yaml are kept. inliers/ are
    copies of raw frames and dataset.npz is rebuilt from them, so neither is
    worth the disk on a robot.
    """
    sessions_root = os.path.join(os.path.dirname(output_dir), "sessions")
    os.makedirs(sessions_root, exist_ok=True)
    dest = new_session_dir(sessions_root, session_name)

    copied = 0
    src_raw = raw_dir(output_dir)
    dest_raw = os.path.join(dest, RAW_SUBDIR)
    if os.path.isdir(src_raw):
        for fname in sorted(os.listdir(src_raw)):
            sp = os.path.join(src_raw, fname)
            if os.path.isfile(sp):
                # created lazily: an empty raw/ would make the "nothing to
                # archive" cleanup below unable to remove the session folder
                os.makedirs(dest_raw, exist_ok=True)
                shutil.copy2(sp, os.path.join(dest_raw, fname))
                copied += 1

    extras = []
    for fname in ("validation_frontoplanar.png", CALIBRATION_FILENAME,
                  PLAN_FILENAME, SESSION_LOG_FILENAME, "focus_gate.png"):
        sp = os.path.join(output_dir, fname)
        if os.path.isfile(sp):
            shutil.copy2(sp, os.path.join(dest, fname))
            extras.append(fname)

    if copied == 0 and not extras:
        # Nothing was produced (the operator quit straight away) - do not leave
        # an empty folder behind to be puzzled over later.
        shutil.rmtree(dest, ignore_errors=True)
        print(f"[session] nothing to archive")
        return None

    print(f"[session] archived to sessions/{os.path.basename(dest)}/  "
          f"({copied} raw frame(s)"
          + (", " + ", ".join(extras) if extras else "") + ")")
    return dest


def _await_home():
    """
    Wait for the operator to end a finished session.

    True to run another, False to shut down. If the bridge cannot ask (running
    head-less, or the browser has gone for good) this returns False rather
    than hanging on forever.
    """
    try:
        return bool(bridge.ask_home())
    except Exception as e:
        print(f"[!] Could not ask what to do next ({e}); closing.")
        return False


def raw_dir(output_dir):
    return os.path.join(output_dir, RAW_SUBDIR)


def inlier_dir(output_dir):
    return os.path.join(output_dir, INLIER_SUBDIR)


def reset_directory(path):
    """Delete `path` if present and recreate it empty."""
    if os.path.isdir(path):
        shutil.rmtree(path, ignore_errors=True)
    os.makedirs(path, exist_ok=True)
    return path


def clear_output_directory(output_dir):
    os.makedirs(output_dir, exist_ok=True)
    for item in os.listdir(output_dir):
        item_path = os.path.join(output_dir, item)
        try:
            if os.path.isdir(item_path):
                shutil.rmtree(item_path)
            else:
                os.remove(item_path)
        except Exception as e:
            print(f"[!] Could not remove {item_path}: {e}")


SUBPIX_CRITERIA = (cv2.TERM_CRITERIA_EPS + cv2.TERM_CRITERIA_MAX_ITER, 100, 0.001)


def _subpix_half_window(corners, board_size):
    """
    Pick a cornerSubPix half-window from the actual on-image square size.
    A fixed (15,15) half-window is a 31x31 search area, which is bigger than
    a square when the board is far away or squashed by distortion, and lets
    refinement jump onto a neighbouring corner.
    """
    cols, rows = board_size
    grid = corners.reshape(rows, cols, 2)
    dx = np.linalg.norm(np.diff(grid, axis=1), axis=2)
    dy = np.linalg.norm(np.diff(grid, axis=0), axis=2)
    min_spacing = float(min(dx.min(), dy.min()))
    return int(np.clip(0.35 * min_spacing, 3, 11))


def _refine_full_res(gray, corners, board_size):
    """
    Border check + adaptive cornerSubPix on the full-resolution image.
    Frames whose corners are too close to the border are rejected rather
    than clamped (clamping moves real corners to fake positions).
    """
    h, w = gray.shape[:2]
    half = _subpix_half_window(corners, board_size)
    margin = half + 2
    xs, ys = corners[:, 0, 0], corners[:, 0, 1]
    if xs.min() < margin or ys.min() < margin or xs.max() > w - 1 - margin or ys.max() > h - 1 - margin:
        return False, None, "corners too close to image border"
    corners = cv2.cornerSubPix(gray, corners, (half, half), (-1, -1), SUBPIX_CRITERIA)
    return True, corners.astype(np.float32).reshape(-1, 1, 2), None


def board_objp(board_size, square_size):
    """
    Object points (mm, z = 0) for one view, in detection order: the active
    marker board's own layout, or the checkerboard's square grid.
    """
    t = targets.active()
    if t is not None and t.kind != targets.CHECKER and tuple(t.grid) == tuple(board_size):
        return t.objp.copy()
    objp = np.zeros((board_size[0] * board_size[1], 3), np.float32)
    objp[:, :2] = np.mgrid[0:board_size[0], 0:board_size[1]].T.reshape(-1, 2) * square_size
    return objp


def focus_on(gray, corners, board_size, cfg):
    """estimate_focus() with the active board's own edges (marker boards)."""
    import focus_estimator as fe
    t = targets.active()
    edges, frac = t.focus_edges() if t is not None else (None, None)
    return fe.estimate_focus(gray, corners, board_size, cfg, edges=edges, across_frac=frac)


def detect_checkerboard(gray, board_size, thorough=False):
    """
    Robust full-resolution detection (used for uploads, validation, and as
    the live fallback).

    1. findChessboardCornersSB (sub-pixel accurate on its own).
    2. If SB fails, classic detector with adaptive threshold + normalisation
       (no FAST_CHECK, which gives false negatives on busy backgrounds),
       then adaptive sub-pixel refinement.

    Returns (ok, corners[N,1,2] float32, method) where method is
    "SB", "classic", or a failure reason.

    With a marker board (ArUco, ChArUco, AprilTag) active, that board's own
    detector runs instead; board_size is then its point grid.
    """
    if targets.marker_board_active():
        return targets.active().detect(gray)
    sb_flags = cv2.CALIB_CB_NORMALIZE_IMAGE
    if thorough:
        sb_flags |= cv2.CALIB_CB_EXHAUSTIVE | cv2.CALIB_CB_ACCURACY
    ok, corners = cv2.findChessboardCornersSB(gray, board_size, flags=sb_flags)
    if ok:
        return True, corners.astype(np.float32).reshape(-1, 1, 2), "SB"

    ok, corners = cv2.findChessboardCorners(
        gray, board_size,
        cv2.CALIB_CB_ADAPTIVE_THRESH | cv2.CALIB_CB_NORMALIZE_IMAGE)
    if not ok:
        return False, None, "not found"

    ok, corners, reason = _refine_full_res(gray, corners, board_size)
    return (True, corners, "classic") if ok else (False, None, reason)


def detect_live(gray, board_size, half_res=True, board_recently_seen=False):
    """
    Cheap detector for the live preview.

    - Runs SB on a half-resolution image (~4x fewer pixels), then maps the
      corners back and refines them on the full-resolution image, so saved
      corners keep full sub-pixel accuracy.
    - The expensive full-resolution SB + classic fallback only runs when the
      half-res pass fails but the board was seen on the previous detection
      (e.g. board too far away for half-res). When no board is in view, the
      preview only pays for one half-res SB call.
    """
    if targets.marker_board_active():
        return targets.active().detect(gray, precise=False)
    if half_res:
        h, w = gray.shape[:2]
        small = cv2.resize(gray, (w // 2, h // 2), interpolation=cv2.INTER_AREA)
        ok, corners = cv2.findChessboardCornersSB(small, board_size, flags=cv2.CALIB_CB_NORMALIZE_IMAGE)
        if ok:
            # INTER_AREA 2x: small-pixel centre i maps to full-res 2i + 0.5
            corners = corners.astype(np.float32).reshape(-1, 1, 2) * 2.0 + 0.5
            ok, corners, reason = _refine_full_res(gray, corners, board_size)
            return (True, corners, "SB-half") if ok else (False, None, reason)
        if not board_recently_seen:
            return False, None, "not found"
    return detect_checkerboard(gray, board_size)


class DetectionWorker(threading.Thread):
    """
    Runs checkerboard detection off the UI thread. OpenCV releases the GIL
    inside the detectors, so this is real parallelism. Only the newest frame
    is kept; frames that arrive while a detection is running are dropped.
    """

    def __init__(self, board_size):
        super().__init__(daemon=True, name="DetectionWorker")
        self.board_size = board_size
        self.half_res = True
        self._cond = threading.Condition()
        self._pending = None
        self._result = None
        self._stopping = False
        self._last_ok = False

    def submit(self, gray):
        with self._cond:
            self._pending = gray          # overwrite: newest frame wins
            self._cond.notify()

    def poll(self):
        """Return (ok, corners, method, gray) for a new result, or None."""
        with self._cond:
            result, self._result = self._result, None
        return result

    def stop(self):
        with self._cond:
            self._stopping = True
            self._cond.notify()
        self.join(timeout=2.0)

    def run(self):
        while True:
            with self._cond:
                while self._pending is None and not self._stopping:
                    self._cond.wait()
                if self._stopping:
                    return
                gray, self._pending = self._pending, None
                half_res = self.half_res
            try:
                ok, corners, method = detect_live(gray, self.board_size, half_res, self._last_ok)
            except cv2.error as e:
                ok, corners, method = False, None, f"cv2 error: {e}"
            self._last_ok = ok
            with self._cond:
                self._result = (ok, corners, method, gray)


class ImageWriter(threading.Thread):
    """Writes captured PNGs off the UI thread."""

    def __init__(self, max_queue=64):
        super().__init__(daemon=True, name="ImageWriter")
        self._q = queue.Queue(maxsize=max_queue)

    def write(self, path, img):
        self._q.put((path, img))

    def flush(self):
        """Block until every queued image is on disk."""
        self._q.join()

    def stop(self):
        self.flush()
        self._q.put(None)
        self.join(timeout=5.0)

    def run(self):
        while True:
            item = self._q.get()
            try:
                if item is None:
                    return
                path, img = item
                if not cv2.imwrite(path, img, [cv2.IMWRITE_PNG_COMPRESSION, PNG_COMPRESSION_LEVEL]):
                    print(f"[!] Failed to write {path}")
            finally:
                self._q.task_done()


def use_equidistant(model_key, hfov):
    """
    Which projection formula relates FOV to focal length.

    Rectilinear (pinhole) for 'pinhole' and 'pinhole_rational' always, and
    also for 'fisheye' below ~150 deg: datasheet FOV figures are geometric
    /rectilinear, and a lens specified that way is described by
    f = (W/2)/tan(HFOV/2) whichever model is later FITTED to it. Only beyond
    ~150 deg, where tan blows up, is the equidistant form the only option.
    """
    return model_key == "fisheye" and hfov >= 150.0


def focal_from_fov(extent_px, fov_deg, equidistant):
    """Focal length in pixels implied by a FOV across `extent_px` pixels."""
    if equidistant:
        return extent_px / math.radians(fov_deg)
    return extent_px / (2.0 * math.tan(math.radians(fov_deg) / 2.0))


def fov_from_focal(extent_px, f, equidistant):
    """Inverse of focal_from_fov: the FOV spanned by `extent_px` at focal `f`."""
    if equidistant:
        return math.degrees(extent_px / f)
    return 2.0 * math.degrees(math.atan(extent_px / (2.0 * f)))


def theoretical_focal(img_size, model_key, hfov, vfov=None):
    """
    The single theoretical focal length in pixels implied by the lens FOV.

    A sensor has square pixels, so there is ONE focal length: fx == fy. The
    horizontal FOV and the image WIDTH determine it; the vertical FOV is not
    an independent quantity and must not be used to derive a separate fy.
    (Deriving fx from HFOV and fy from VFOV produces a camera matrix with a
    51% pixel aspect ratio for a 105 x 89 deg spec at 1280x720 - no real
    sensor looks like that, and it makes the fx and fy checks disagree with
    each other for no physical reason.)

    Projection model decides the formula:

      pinhole / rational : r = f * tan(theta)  ->  f = (W/2) / tan(HFOV/2)
      fisheye            : r = f * theta       ->  f = (W/2) / (HFOV/2)

    These differ a lot at wide angles - at HFOV=105 deg the fisheye focal is
    about 42% larger - so using the pinhole formula for a fisheye lens both
    mis-seeds the solver and makes a correct calibration fail the focal check.

    HFOV is used because a lower-resolution capture mode is usually a
    vertical crop of the sensor, which preserves horizontal FOV while
    reducing vertical FOV. `vfov` is accepted only so callers can pass it;
    fov_consistency() is what cross-checks it.

    IMPORTANT for the fisheye model: the equidistant relation only holds
    when k1..k4 are zero. A real lens absorbs its deviation from equidistant
    into those coefficients, so the fitted f is NOT pinned to W/HFOV_rad.
    Datasheet FOV figures are normally rectilinear, and lenses up to roughly
    150 deg are usually well described that way, so the rectilinear formula
    is the better SEED even when fitting the fisheye model. This value is a
    starting point for the solver and a gross sanity bound - it is not a
    validation target. FOV is validated from the full fitted model instead
    (see model_fov).
    """
    w, _h = img_size
    return focal_from_fov(w, hfov, use_equidistant(model_key, hfov))


def theoretical_K(img_size, model_key, hfov, vfov=None):
    """Theoretical camera matrix: one focal length on both axes, centred."""
    w, h = img_size
    f = theoretical_focal(img_size, model_key, hfov, vfov)
    return np.array([[f, 0.0, w / 2.0],
                     [0.0, f, h / 2.0],
                     [0.0, 0.0, 1.0]], dtype=np.float64)


def fov_consistency(img_size, model_key, hfov, vfov, tol_percent=10.0):
    """
    A lens has ONE focal length. HFOV and VFOV are therefore not independent:
    together with the image size they must imply the same f. If they do not,
    the FOV pair cannot describe this camera at this resolution, and every
    focal check downstream is comparing against a number that is partly wrong.

    The usual cause is taking FOV figures from a datasheet quoted at a
    different aspect ratio (4:3 specs used for a 16:9 capture mode, say).

    Returns (ok, message, suggested_vfov).
    """
    w, h = img_size
    # Same regime as theoretical_focal / the solver seed, so the consistency
    # check, the suggested VFOV and the seed can never disagree.
    eq = use_equidistant(model_key, hfov)
    f_h = focal_from_fov(w, hfov, eq)
    f_v = focal_from_fov(h, vfov, eq)
    suggested = fov_from_focal(h, f_h, eq)
    diff = abs(f_h - f_v) / max(1e-9, min(f_h, f_v)) * 100.0
    if diff <= tol_percent:
        return True, "", suggested
    msg = (f"Lens FOV {hfov:g} x {vfov:g} deg is not self-consistent for a "
           f"{w}x{h} image under the "
           f"{'equidistant' if eq else 'rectilinear'} relation used for "
           f"'{model_key}'.\n\n"
           f"  HFOV {hfov:g} implies focal length {f_h:.1f} px\n"
           f"  VFOV {vfov:g} implies focal length {f_v:.1f} px\n"
           f"  (these differ by {diff:.0f}% - one lens has only one focal length)\n\n"
           f"If the horizontal figure is the reliable one, VFOV at this resolution "
           f"should be about {suggested:.1f} deg.\n\n"
           f"Datasheet FOV is often quoted for the sensor's full 4:3 area; a 16:9 "
           f"capture mode usually crops vertically, which keeps HFOV but reduces VFOV.")
    return False, msg, suggested


def model_fov(K, img_size):
    """
    The horizontal and vertical field of view the calibration describes.

    ALWAYS the rectilinear (pinhole) relation, from K alone, for EVERY
    distortion model:

        HFOV = atan(cx / fx) + atan((W-1-cx) / fx)
        VFOV = atan(cy / fy) + atan((H-1-cy) / fy)

    Datasheet FOV is a geometric/rectilinear figure, so this is the only
    form that compares like with like. Deriving the angle by un-projecting
    edge pixels THROUGH the fitted distortion model instead makes the
    reported FOV a property of the model family rather than of the lens:
    Kannala-Brandt is built on r = f*theta, which already reads ~23 deg
    high at the frame edge of a 105 deg lens before a single coefficient is
    applied, and four coefficients cannot pull that back. That is reported
    separately by distortion_model_fov() as information, never as pass/fail.
    """
    w, h = img_size
    fx, fy = float(K[0, 0]), float(K[1, 1])
    cx, cy = float(K[0, 2]), float(K[1, 2])
    if not (fx > 0.0 and fy > 0.0):
        return None, None
    hfov = math.degrees(math.atan(cx / fx) + math.atan((w - 1.0 - cx) / fx))
    vfov = math.degrees(math.atan(cy / fy) + math.atan((h - 1.0 - cy) / fy))
    if not (math.isfinite(hfov) and math.isfinite(vfov)):
        return None, None
    return hfov, vfov


def distortion_model_fov(K, dist, img_size, model_key):
    """
    The FOV implied by un-projecting the edge pixels through the FITTED
    distortion model. Informational only - see model_fov() for why this is
    not the pass/fail number. A large gap between the two is a useful
    signal that the model family suits the lens badly.
    """
    w, h = img_size
    cx, cy = float(K[0, 2]), float(K[1, 2])
    pts = np.array([[[0.0, cy]], [[w - 1.0, cy]], [[cx, 0.0]], [[cx, h - 1.0]]], dtype=np.float64)
    try:
        if model_key == "fisheye":
            norm = cv2.fisheye.undistortPoints(pts, K, np.asarray(dist, dtype=np.float64))
        else:
            norm = cv2.undistortPoints(pts, K, np.asarray(dist, dtype=np.float64))
    except cv2.error:
        return None, None
    ang = [math.degrees(math.atan(math.hypot(a, b))) for a, b in norm.reshape(-1, 2)]
    if not all(np.isfinite(ang)):
        return None, None
    return ang[0] + ang[1], ang[2] + ang[3]


def coverage_extent(imgpoints, img_size):
    """
    How close the calibration corners actually got to each image edge.

    This matters because a distortion model is only meaningful where it has
    data. The fisheye model's four coefficients are a high-order polynomial
    in theta; a few tens of pixels beyond the outermost corner it is pure
    extrapolation and can fan out to an absurd field of view while still
    fitting the captured corners to a fraction of a pixel.

    The tool also refuses frames whose corners sit within a sub-pixel window
    of the border (clamping them would corrupt the data), so some gap is
    unavoidable - what matters is whether it is small.

    Returns a dict of gaps in pixels and as a fraction of width/height.
    """
    w, h = img_size
    pts = np.concatenate([np.asarray(p, dtype=np.float64).reshape(-1, 2) for p in imgpoints], axis=0)
    left, right = float(pts[:, 0].min()), float(pts[:, 0].max())
    top, bottom = float(pts[:, 1].min()), float(pts[:, 1].max())
    return {
        "left_px": left, "right_px": (w - 1) - right,
        "top_px": top, "bottom_px": (h - 1) - bottom,
        "left_frac": left / w, "right_frac": ((w - 1) - right) / w,
        "top_frac": top / h, "bottom_frac": ((h - 1) - bottom) / h,
        "worst_frac": max(left / w, ((w - 1) - right) / w, top / h, ((h - 1) - bottom) / h),
        "box": (left, top, right, bottom),
    }


def screen_views(objpoints, imgpoints, paths, board_size):
    """
    Drop views that will make the calibration solver abort.

    cv2.fisheye.calibrate raises an un-catchable-looking assertion
    ("fabs(norm_u1) > 0") rather than returning an error when a view's
    object->image homography degenerates. The two inputs that guarantee
    this are non-finite corners and corners collapsed onto (nearly) one
    point, so they are removed before the solver ever sees them.

    Returns (objpoints, imgpoints, paths, rejected) with rejected as a list
    of (index, path, reason).
    """
    keep_o, keep_i, keep_p, rejected = [], [], [], []
    cols, rows = board_size
    for idx, (o, i, path) in enumerate(zip(objpoints, imgpoints, paths)):
        pts = np.asarray(i, dtype=np.float64).reshape(-1, 2)
        reason = None
        if pts.shape[0] != cols * rows:
            reason = f"expected {cols * rows} corners, got {pts.shape[0]}"
        elif not np.isfinite(pts).all():
            reason = "non-finite corner coordinates"
        else:
            quad = np.array([pts[0], pts[cols - 1], pts[-1], pts[(rows - 1) * cols]], dtype=np.float32)
            area = abs(float(cv2.contourArea(quad)))
            if area < 16.0:
                reason = f"degenerate board quad (area {area:.1f} px^2)"
            elif float(np.ptp(pts, axis=0).max()) < 2.0:
                reason = "corners collapsed onto a single point"
        if reason is None:
            keep_o.append(o); keep_i.append(i); keep_p.append(path)
        else:
            rejected.append((idx, path, reason))
    return keep_o, keep_i, keep_p, rejected


def sane_intrinsics(K, dist, img_size, model_key, hfov, vfov, max_focal_factor=4.0):
    """
    Is this K plausible enough to keep? The fisheye solver can diverge and
    still return without raising - observed results include negative and
    wildly inflated focal lengths. Saving those silently is worse than
    reporting a failure, so every fit is checked before it is accepted.
    """
    if K is None or not np.isfinite(K).all() or not np.isfinite(np.asarray(dist)).all():
        return False, "non-finite parameters"
    w, h = img_size
    fx, fy, cx, cy = K[0, 0], K[1, 1], K[0, 2], K[1, 2]
    if fx <= 0 or fy <= 0:
        return False, f"non-positive focal length (fx={fx:.1f}, fy={fy:.1f})"
    theo = theoretical_K(img_size, model_key, hfov, vfov)
    for got, exp, name in ((fx, theo[0, 0], "fx"), (fy, theo[1, 1], "fy")):
        if not (exp / max_focal_factor <= got <= exp * max_focal_factor):
            return False, (f"{name}={got:.1f} is more than {max_focal_factor:g}x away from the "
                           f"theoretical {exp:.1f} - solver diverged")
    if not (0 < cx < w and 0 < cy < h):
        return False, f"principal point ({cx:.1f}, {cy:.1f}) outside the image"
    return True, None


def calculate_angle(pt1, pt2, pt3):
    v1 = np.array(pt1) - np.array(pt2)
    v2 = np.array(pt3) - np.array(pt2)
    cosine_angle = np.dot(v1, v2) / (np.linalg.norm(v1) * np.linalg.norm(v2) + 1e-8)
    angle = np.degrees(np.arccos(np.clip(cosine_angle, -1.0, 1.0)))
    return angle


# ==========================================
# CALIBRATION & VALIDATION LOGIC
# ==========================================
# --- coverage-ui patch applied ---
# --- edge-ui patch applied ---
# --- state-ui patch applied ---
# --- result-ui patch applied ---
# --- sessions patch applied ---
# --- focus ui patch applied ---
# --- focus detect patch applied ---
# --- focus gate patch applied ---
# --- edge gate patch applied ---
class CalibrationCollector:
    def __init__(self, config, output_dir):
        self.config = config
        self.board_size = config["PATTERN_SIZE"]
        self.square_size = config["SQUARE_SIZE"]
        self.capture_delay = CAPTURE_DELAY
        self.min_images_required = config["USER_MIN_IMAGES"]
        self.hfov = float(config.get("HFOV", DEFAULT_HFOV))
        self.vfov = float(config.get("VFOV", DEFAULT_VFOV))
        self.last_capture_time = 0
        self.output_dir = output_dir
        os.makedirs(raw_dir(output_dir), exist_ok=True)

        self.image_paths = []
        self.imgpoints = []
        self.objpoints = []

        self.objp = board_objp(self.board_size, self.square_size)

        # One entry per captured view, aligned with image_paths / imgpoints.
        # Coverage is always recomputed from these, so the same function can
        # report coverage of the inlier set after outlier rejection.
        self.view_params = []
        self.prev_det_corners = None
        self.last_motion = float("inf")
        self.last_view = None             # params of the newest detection (for on-screen readout)
        self._K_approx = None

        self.progress = {"Grid": 0.0, "Edge": 0.0, "Dist": 0.0, "Pitch": 0.0, "Yaw": 0.0}
        self.inlier_coverage = None

        self.button_rect = None
        self.val_button_rect = None
        self.calibrate_requested = False
        self.validate_requested = False
        self.is_ready = False
        self.calibration_done = False

        self.K = None
        self.dist = None
        self.inlier_paths = []
        self.inlier_imgpoints = []
        self.final_rms = None

        # --- Fronto-planar
        # .3Czx
        # . validation capture state ---
        # Instead of auto-selecting a "best" fronto-planar image from the
        # calibration set, the user now explicitly captures a fresh live
        # frame with the checkerboard held fronto-planar, and enters the
        # actual measured depth (Zactual) to it.
        self.validation_capture_mode = False
        self.capture_button_rect = None
        self.focus_button_rect = None
        self.focus_requested = False
        self.focus_gate_active = False
        self.focus_gate_need = 60.0
        self.focus_gate_result = None      # the focus payload, for the banner
        self.focus_gate_passed = False
        self.gate_measure_rect = None
        self.gate_proceed_rect = None
        self.gate_back_rect = None
        self.gate_measure_requested = False
        self.gate_proceed_requested = False
        self.gate_back_requested = False
        self.capture_requested = False

        self.live_val_ret = False
        self.live_val_corners = None
        self.live_val_gray = None

        self.captured_val_path = None
        self.captured_val_corners = None

        self.z_actual = None
        self.z_estimated = None
        self.scale_factor = None

        self.tolerances = {
            "tilt_target_deg":   float(config.get("TILT_TARGET_DEG",   25.0)),
            "dist_ratio_target": float(config.get("DIST_RATIO_TARGET", 2.0)),
            "grid_cols":         int(config.get("GRID_COLS",           4)),
            "grid_rows":         int(config.get("GRID_ROWS",           3)),
            "novelty_min":       float(config.get("NOVELTY_MIN",       0.35)),
            "max_images":        int(config.get("MAX_IMAGES",          80)),
            "max_motion_px":     float(config.get("MAX_MOTION_PX",     6.0)),
            "views_per_bin":     int(config.get("VIEWS_PER_BIN",     3)),
            "tilt_bins":         int(config.get("TILT_BINS",         4)),
            "dist_bins":         int(config.get("DIST_BINS",         3)),
            "grid_min_views":    int(config.get("GRID_MIN_VIEWS",    2)),
            "edge_target_px":    float(config.get("EDGE_TARGET_PX",  40.0)),
            "focus_sigma_sharp": float(config.get("FOCUS_SIGMA_SHARP", 0.60)),
            "focus_sigma_soft":  float(config.get("FOCUS_SIGMA_SOFT",  2.00)),
            "min_inliers":       int(config.get("MIN_INLIERS",       10)),
            "grid_min_corners":  4,   # corners needed in a cell for it to count as covered
        }
        
        # Detection result shown on the preview (may lag the display by a frame or two)
        self.last_ret = False
        self.last_corners = None

        # Image size is stored once instead of re-reading a PNG to get it
        self.image_size = None            # (w, h)

        # Nothing here ever moves or deletes a source image: raw captures stay
        # in raw/ and inliers are COPIED into inliers/, so an uploaded folder's
        # originals are safe by construction.

        # Background threads (live mode only; see start_workers)
        self.detector = None
        self.writer = None

    def start_workers(self):
        self.detector = DetectionWorker(self.board_size)
        self.writer = ImageWriter()
        self.detector.start()
        self.writer.start()

    def stop_workers(self):
        if self.detector is not None:
            self.detector.stop()
        if self.writer is not None:
            self.writer.stop()

    # ------------------------------------------------------------------
    # Coverage metrics
    # ------------------------------------------------------------------
    def _approx_K(self):
        """
        Rough K from the configured HFOV/VFOV, for the selected projection
        model. Only used to turn corners into a board pose for coverage
        bookkeeping, never for calibration. Distortion is ignored, so
        angles/distances near the image edge are biased, but they are
        consistent from frame to frame, which is all coverage tracking needs.
        """
        if self._K_approx is None:
            self._K_approx = theoretical_K(
                self.image_size, self.config["DISTORTION_MODEL"].lower(), self.hfov, self.vfov)
        return self._K_approx

    def compute_view_params(self, corners):
        """
        Per-view descriptor:
          cx, cy   board centre, normalised by the room left after subtracting
                   board size (a frame-filling board reads as centred, not as
                   covering everything)
          size     sqrt(board quad area / image area): rotation invariant
          pitch    board tilt about the image X axis (deg, signed)
          yaw      board tilt about the image Y axis (deg, signed)
          dist_mm  camera-to-board-centre distance from PnP
          cells    image grid cells containing >= grid_min_corners corners
        """
        w, h = self.image_size
        cols, rows = self.board_size
        pts = corners.reshape(-1, 2).astype(np.float64)

        quad = np.array([pts[0], pts[cols - 1], pts[-1], pts[(rows - 1) * cols]], dtype=np.float32)
        area = abs(float(cv2.contourArea(quad)))
        border = math.sqrt(area)
        mean_x, mean_y = pts.mean(axis=0)
        cx = float(np.clip((mean_x - border / 2.0) / max(1.0, w - border), 0.0, 1.0))
        cy = float(np.clip((mean_y - border / 2.0) / max(1.0, h - border), 0.0, 1.0))
        size = math.sqrt(area / float(w * h))

        pitch = yaw = 0.0
        dist_mm = float("nan")
        ok, rvec, tvec = cv2.solvePnP(self.objp.astype(np.float64), pts, self._approx_K(), None,
                                      flags=cv2.SOLVEPNP_IPPE)
        if ok:
            R, _ = cv2.Rodrigues(rvec)
            n = R[:, 2]
            if n[2] < 0:            # the normal's sign is ambiguous (square board); fix it toward +Z
                n = -n
            pitch = math.degrees(math.atan2(n[1], n[2]))
            yaw = math.degrees(math.atan2(n[0], n[2]))
            centre = R @ self.objp.mean(axis=0).astype(np.float64) + tvec.ravel()
            dist_mm = float(np.linalg.norm(centre))

        gc, gr = self.tolerances["grid_cols"], self.tolerances["grid_rows"]
        ci = np.clip((pts[:, 0] / w * gc).astype(int), 0, gc - 1)
        ri = np.clip((pts[:, 1] / h * gr).astype(int), 0, gr - 1)
        counts = np.bincount(ri * gc + ci, minlength=gc * gr)
        cells = frozenset(np.flatnonzero(counts >= self.tolerances["grid_min_corners"]).tolist())

        return {"cx": cx, "cy": cy, "size": size, "pitch": pitch, "yaw": yaw,
                "dist_mm": dist_mm, "cells": cells,
                # nearest approach of this view's corners to each image border
                "gaps": (float(pts[:, 0].min()), float(w - 1 - pts[:, 0].max()),
                         float(pts[:, 1].min()), float(h - 1 - pts[:, 1].max()))}

    def _novelty_vector(self, vp):
        T = self.tolerances["tilt_target_deg"]
        # +-T maps to +-0.5, the same scale as the other components
        return np.array([vp["cx"], vp["cy"], vp["size"],
                         0.5 * np.clip(vp["pitch"] / T, -1, 1),
                         0.5 * np.clip(vp["yaw"] / T, -1, 1)])

    def compute_coverage(self, params_list):
        """
        Progress bars for a set of views (captured set, or the inlier set
        after rejection).

        Every metric counts how many views land in each BIN, not just whether
        an extreme was reached. Measuring extremes alone means two well-chosen
        poses can fill all four bars — the board covers every image cell in
        two shots, the nearest and farthest views set the distance range, and
        one steep view each way maxes out Pitch and Yaw. Requiring
        `Views / Bin` views in every bin forces a dataset that is actually
        large and evenly spread.
        """
        cov = {"Grid": 0.0, "Edge": 0.0, "Dist": 0.0, "Pitch": 0.0, "Yaw": 0.0}
        if not params_list:
            return cov

        T = self.tolerances["tilt_target_deg"]
        vpb = max(1, self.tolerances["views_per_bin"])
        nb_t = max(2, self.tolerances["tilt_bins"])
        nb_d = max(2, self.tolerances["dist_bins"])
        gmv = max(1, self.tolerances["grid_min_views"])

        def filled(counts, n_bins, need):
            """Fraction of the required (bin x view) slots that are occupied."""
            return sum(min(c, need) for c in counts) / float(n_bins * need)

        # --- Grid: every image cell needs `grid_min_views` DISTINCT views ---
        n_cells = self.tolerances["grid_cols"] * self.tolerances["grid_rows"]
        seen = Counter()
        for vp in params_list:
            seen.update(vp["cells"])
        cov["Grid"] = filled([seen.get(i, 0) for i in range(n_cells)], n_cells, gmv)

        # --- Edge: how close the corners have come to each of the four borders.
        #     Grid alone cannot express this: at 4x3 the bottom cells are 400 px
        #     tall, so a board stopping 163 px short still fills them, while the
        #     distortion model is left to extrapolate across that whole strip.
        t = max(1.0, self.tolerances["edge_target_px"])
        if any("gaps" in vp for vp in params_list):
            best = self.edge_gaps(params_list)
            # full credit at <= t, no credit at >= 4t, linear between
            cov["Edge"] = float(np.mean([np.clip((4.0 * t - g) / (3.0 * t), 0.0, 1.0)
                                         for g in best]))

        # --- Pitch / Yaw: bins spanning -T..+T, values clamped into the ends ---
        def tilt_cov(key):
            counts = [0] * nb_t
            for vp in params_list:
                v = float(np.clip(vp[key], -T, T))
                idx = int((v + T) / (2.0 * T) * nb_t)
                counts[min(max(idx, 0), nb_t - 1)] += 1
            return filled(counts, nb_t, vpb)

        cov["Pitch"] = tilt_cov("pitch")
        cov["Yaw"] = tilt_cov("yaw")

        # --- Dist: log-spaced bins from the nearest view out to the target
        #     ratio, and still capped by the range actually achieved ---
        dists = [vp["dist_mm"] for vp in params_list
                 if np.isfinite(vp["dist_mm"]) and vp["dist_mm"] > 0]
        if len(dists) >= 2:
            d_min, d_max = min(dists), max(dists)
            span = math.log(self.tolerances["dist_ratio_target"])
            counts = [0] * nb_d
            for d in dists:
                f = math.log(d / d_min) / span
                idx = int(np.clip(f * nb_d, 0, nb_d - 1))
                counts[idx] += 1
            ratio_term = min(1.0, math.log(d_max / d_min) / span)
            cov["Dist"] = min(filled(counts, nb_d, vpb), ratio_term)
        return cov

    def edge_gaps(self, params_list):
        """Closest any stored corner came to (left, right, top, bottom), in px."""
        gaps = [vp["gaps"] for vp in params_list if "gaps" in vp]
        if not gaps:
            return (float("inf"),) * 4
        return tuple(min(g[i] for g in gaps) for i in range(4))

    def coverage_detail(self, params_list):
        """Per-bin view counts, for the console report after calibration."""
        T = self.tolerances["tilt_target_deg"]
        nb_t = max(2, self.tolerances["tilt_bins"])
        nb_d = max(2, self.tolerances["dist_bins"])
        out = {}
        for key in ("pitch", "yaw"):
            counts = [0] * nb_t
            for vp in params_list:
                v = float(np.clip(vp[key], -T, T))
                counts[min(max(int((v + T) / (2.0 * T) * nb_t), 0), nb_t - 1)] += 1
            edges = [-T + 2.0 * T * k / nb_t for k in range(nb_t + 1)]
            out[key] = [(f"{edges[k]:+.0f}..{edges[k + 1]:+.0f}", counts[k]) for k in range(nb_t)]
        dists = [vp["dist_mm"] for vp in params_list
                 if np.isfinite(vp["dist_mm"]) and vp["dist_mm"] > 0]
        if len(dists) >= 2:
            d_min = min(dists)
            span = math.log(self.tolerances["dist_ratio_target"])
            counts = [0] * nb_d
            for d in dists:
                counts[int(np.clip(math.log(d / d_min) / span * nb_d, 0, nb_d - 1))] += 1
            out["dist"] = [(f"{d_min * math.exp(span * k / nb_d) / 1000.0:.2f}-"
                            f"{d_min * math.exp(span * (k + 1) / nb_d) / 1000.0:.2f} m", counts[k])
                           for k in range(nb_d)]
        else:
            out["dist"] = []
        return out

    def _is_informative(self, vp):
        """A view is worth capturing if it differs enough from every stored view,
        or if it adds something the coverage bars are still missing."""
        if not self.view_params:
            return True, "first view"

        if len(self.view_params) < self.tolerances["max_images"]:
            vec = self._novelty_vector(vp)
            novelty = min(float(np.abs(vec - self._novelty_vector(old)).sum()) for old in self.view_params)
            if novelty >= self.tolerances["novelty_min"]:
                return True, f"novel ({novelty:.2f})"

        # --- the last border ------------------------------------------------
        # Edge is the mean of four per-border credits, so a border contributes
        # at most (1 - credit) / 4 to it. Once the other three clip at 1.0 and
        # this one is close, that whole remaining contribution is smaller than
        # COVERAGE_STEP, and the averaged test below can never fire again: the
        # bar sticks just short of full however the board is presented, and
        # CALIB stays disabled because _update_ready() wants every bar at 1.0.
        #
        # So inside exactly that blind band - and only there, or this becomes a
        # second capture rule running all session - keep any view that closes
        # the border by a real amount.
        if "gaps" in vp:
            t = max(1.0, float(self.tolerances["edge_target_px"]))
            blind = 4.0 * t - 3.0 * t * (1.0 - 4.0 * COVERAGE_STEP)
            best = self.edge_gaps(self.view_params)
            for i, side in enumerate(("left", "right", "top", "bottom")):
                old = float(best[i])
                new = float(vp["gaps"][i])
                if not (t < old <= blind):
                    continue          # satisfied, or the averaged test can see it
                if new <= old - EDGE_GAIN_PX:
                    return True, f"closes {side} edge ({old:.0f}->{new:.0f}px)"

        # --- the last cells -------------------------------------------------
        # Grid is slots / (cells * min_views), so filling ONE cell moves it by
        # 1 / (cells * min_views) - 1.67% at 5x4 cells and 3 views, under
        # COVERAGE_STEP. A view whose only contribution is the last cell is
        # then thrown away and the bar sticks short of full, exactly as Edge
        # used to.
        #
        # Both bounds below are derived from the grid, never hard-coded, so
        # this behaves the same at any cols x rows x min_views:
        #
        #   need  = slots a single view must add for the averaged test to see
        #           it at all = floor(COVERAGE_STEP * slots) + 1
        #   scope = fire only once at most `need` cells are still short. Above
        #           that, a view can still cover `need` of them and be kept by
        #           the ordinary rule, so the operator has a route and this
        #           must stay out of the way; at or below it, no placement can
        #           reach the threshold and this is the only way in.
        #
        # Counting SHORT CELLS rather than missing slots is what makes it
        # scale: at min_views 5 a single short cell is five slots deep, and a
        # slot-count bound would switch itself off exactly when it is needed.
        n_cells = max(1, self.tolerances["grid_cols"] * self.tolerances["grid_rows"])
        gmv = max(1, self.tolerances["grid_min_views"])
        slots = n_cells * gmv
        if 1.0 / float(slots) <= COVERAGE_STEP:
            seen = Counter()
            for old in self.view_params:
                seen.update(old["cells"])
            short = {i for i in range(n_cells) if seen.get(i, 0) < gmv}
            need = int(COVERAGE_STEP * slots + 1e-9) + 1
            if 0 < len(short) <= need:
                hit = sorted(short & set(vp["cells"]))
                if hit:
                    gc = self.tolerances["grid_cols"]
                    where = ", ".join(f"r{i // gc}c{i % gc}" for i in hit[:3])
                    return True, f"fills grid cell {where}"

        before = self.compute_coverage(self.view_params)
        after = self.compute_coverage(self.view_params + [vp])
        for k in before:
            if after[k] > before[k] + COVERAGE_STEP:
                return True, f"improves {k}"
        return False, None

    def _motion_px(self, corners):
        if self.prev_det_corners is None or self.prev_det_corners.shape != corners.shape:
            return float("inf")
        a = corners.reshape(-1, 2); b = self.prev_det_corners.reshape(-1, 2)
        # corner order can reverse between detections of a square board
        return float(min(np.linalg.norm(a - b, axis=1).mean(),
                         np.linalg.norm(a - b[::-1], axis=1).mean()))

    def process_frame(self, frame):
        h, w = frame.shape[:2]
        if self.image_size is None:
            self.image_size = (w, h)

        gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
        self.detector.half_res = not self.validation_capture_mode
        self.detector.submit(gray)
        result = self.detector.poll()      # None if no new detection finished

        if self.focus_gate_active:
            return self.process_focus_gate_frame(frame, result)

        if self.validation_capture_mode:
            return self.process_validation_capture_frame(frame, result)

        if result is not None:
            ret, corners_refined, _method, det_gray = result
            self.last_ret = ret
            if ret:
                self.last_corners = corners_refined
                self._update_coverage_and_maybe_capture(corners_refined, det_gray, frame)
            else:
                self.prev_det_corners = None
                self.last_motion = float("inf")

        if self.last_ret and self.last_corners is not None:
            cv2.drawChessboardCorners(frame, self.board_size, self.last_corners, True)

        self.draw_ui(frame)
        return frame

    def _update_coverage_and_maybe_capture(self, corners_refined, det_gray, frame):
        """
        Handle one new detection. det_gray is the exact frame the corners were
        detected on, so the saved image and its corners always match.
        """
        vp = self.compute_view_params(corners_refined)
        self.last_view = vp

        motion = self._motion_px(corners_refined)
        self.prev_det_corners = corners_refined
        self.last_motion = motion
        steady = motion <= self.tolerances["max_motion_px"]

        current_time = time.time()
        if steady and current_time - self.last_capture_time > self.capture_delay:
            is_good, _why = self._is_informative(vp)
            if is_good and targets.marker_board_active():
                # Kept views of a marker board are measured again with the
                # precise corner refinement; no full board -> not kept.
                ok, precise, _m = targets.active().detect(det_gray, precise=True)
                if ok:
                    corners_refined = precise
                    self.last_corners = precise
                else:
                    is_good = False
            if is_good:
                img_path = os.path.join(raw_dir(self.output_dir),
                                        f"raw_{len(self.image_paths):04d}.png")
                # det_gray is a fresh array per frame and never modified afterwards,
                # so it can be handed to the writer thread without copying.
                self.writer.write(img_path, det_gray)
                self.image_paths.append(img_path)
                self.imgpoints.append(corners_refined)
                self.objpoints.append(self.objp)
                self.view_params.append(vp)
                self.last_capture_time = current_time
                frame[:] = (255, 255, 255)

                self.progress = self.compute_coverage(self.view_params)
                self._update_ready()

    def _update_ready(self):
        coverage_ready = all(v >= 1.0 for v in self.progress.values())
        if self.config.get("OVERRIDE_MIN_IMAGES", False):
            # Even when overriding Min Images, never let CALIB enable on a set
            # smaller than the outlier stage is allowed to keep.
            self.is_ready = coverage_ready and (
                len(self.image_paths) >= max(4, int(self.tolerances["min_inliers"])))
        else:
            self.is_ready = coverage_ready and (len(self.image_paths) >= self.min_images_required)

    def _ui_scale(self, w):
        """Overlay scale factor so text stays readable at any capture resolution."""
        return max(1.0, w / 1280.0)

    @staticmethod
    def _panel(frame, x0, y0, x1, y1, alpha=0.55):
        """Translucent dark plate, so white text stays readable over a bright scene."""
        x0, y0 = max(0, x0), max(0, y0)
        x1, y1 = min(frame.shape[1], x1), min(frame.shape[0], y1)
        if x1 <= x0 or y1 <= y0:
            return
        roi = frame[y0:y1, x0:x1]
        roi[:] = cv2.addWeighted(roi, 1.0 - alpha, np.zeros_like(roi), 0.0, 0.0)
        cv2.rectangle(frame, (x0, y0), (x1 - 1, y1 - 1), (110, 110, 110), 1)

    def ui_state(self):
        """
        JSON-safe snapshot of everything the browser panels render.

        Built from the same functions that score the bars - compute_coverage
        for the percentages, coverage_detail for the per-bin counts,
        edge_gaps for the borders - so the panels cannot drift from the
        metric the way the old in-frame overlay did.
        """
        gc, gr = self.tolerances["grid_cols"], self.tolerances["grid_rows"]
        gmv = max(1, self.tolerances["grid_min_views"])
        vpb = max(1, self.tolerances["views_per_bin"])
        et = max(1.0, self.tolerances["edge_target_px"])
        n_cells = gc * gr

        seen = Counter()
        for p in self.view_params:
            seen.update(p["cells"])
        per_cell = [int(seen.get(i, 0)) for i in range(n_cells)]
        slots = sum(min(c, gmv) for c in per_cell)
        short = sum(1 for c in per_cell if c < gmv)

        detail = self.coverage_detail(self.view_params) if self.view_params else {}

        def bins(key):
            rows = detail.get(key, [])
            return [{"label": lbl, "count": int(c),
                     "pct": min(1.0, c / float(vpb))} for lbl, c in rows]

        def num(x):
            """JSON has no inf/nan."""
            try:
                x = float(x)
            except (TypeError, ValueError):
                return None
            return x if math.isfinite(x) else None

        detected = bool(self.last_ret and self.last_view is not None)
        v = self.last_view if detected else None
        live = None
        if detected:
            live = {"pitch": num(v["pitch"]), "yaw": num(v["yaw"]),
                    "dist_m": (num(v["dist_mm"] / 1000.0)
                               if num(v["dist_mm"]) is not None else None)}

        return {
            "progress": {k: round(float(val), 4) for k, val in self.progress.items()},
            "collected": len(self.image_paths),
            "min_images": int(self.min_images_required),
            "ready": bool(self.is_ready),
            "calibrated": bool(self.calibration_done),
            "detected": detected,
            "hold_still": bool(detected
                               and self.last_motion > self.tolerances["max_motion_px"]),
            "live": live,
            "grid": {"slots": int(slots), "total": int(n_cells * gmv),
                     "short": int(short), "cells": int(n_cells),
                     "cols": int(gc), "rows": int(gr), "need": int(gmv),
                     "per_cell": per_cell},
            "edge": {"gaps": [num(g) for g in self.edge_gaps(self.view_params)],
                     "target": float(et)},
            # Static for the session, and republished with every snapshot so a
            # browser opened late still gets it. Four numbers; no real cost.
            "board": {"cols": int(self.board_size[0]), "rows": int(self.board_size[1]),
                      "square_mm": float(self.square_size),
                      "print_mm": [float((self.board_size[0] + 1) * self.square_size),
                                   float((self.board_size[1] + 1) * self.square_size)]},
            "bins": {"pitch": bins("pitch"), "yaw": bins("yaw"), "dist": bins("dist"),
                     "need": int(vpb)},
        }

    def result_payload(self, kind, lines):
        """
        JSON-safe summary of a finished calibration or validation.

        `lines` is whatever the run printed. The verdict is taken from the last
        line carrying a tick or a cross, which is how the tool already marks
        its conclusion - so the panel's headline is the tool's own words rather
        than a second opinion computed here.
        """
        def f(x):
            try:
                x = float(x)
            except (TypeError, ValueError):
                return None
            return x if math.isfinite(x) else None

        headline, status = "", "ok"
        for ln in reversed(lines):
            if "\u274c" in ln or "\u2705" in ln:
                headline = ln.strip()
                status = "fail" if "\u274c" in ln else "ok"
                break
        if not headline:
            headline = ("Calibration finished" if kind == "calibration"
                        else "Validation finished")
            status = "ok" if self.K is not None else "fail"

        K = self.K.tolist() if self.K is not None else None
        D = (np.asarray(self.dist).ravel().tolist()
             if self.dist is not None else None)
        yaml_path = os.path.join(self.output_dir, CALIBRATION_FILENAME)

        return {
            "kind": kind,
            "status": status,
            "headline": headline,
            "model": str(self.config.get("DISTORTION_MODEL", "")),
            "size": list(self.image_size) if self.image_size else None,
            "rms": f(self.final_rms),
            "K": [[f(v) for v in row] for row in K] if K else None,
            "D": [f(v) for v in D] if D else None,
            "captured": len(self.image_paths),
            "inliers": len(self.inlier_paths),
            "validation": ({"z_actual": f(self.z_actual),
                            "z_estimated": f(self.z_estimated),
                            "scale": f(self.scale_factor)}
                           if self.z_actual is not None else None),
            "yaml": yaml_path if os.path.exists(yaml_path) else None,
            "report": [ln for ln in lines if ln.strip()][-300:],
        }

    def draw_ui(self, frame):
        h, w = frame.shape[:2]
        s = self._ui_scale(w)
        m = int(18 * s)                                  # margin
        # Spatial overlays stay in the frame - they mean nothing away from the
        # pixels they mark.
        self._draw_grid_overlay(frame)
        self._draw_edge_overlay(frame)
        self._draw_buttons(frame, s, m)
        # The bars and the pose readout go to the browser as data instead of
        # being burned into the JPEG. publish_state() dedupes and paces itself.
        try:
            bridge.publish_state(self.ui_state())
        except Exception:
            pass          # a UI hiccup must never stop the capture loop

    def _draw_progress_bars(self, frame, s, m):
        """Coverage bars, top-left."""
        bar_w, bar_h = int(260 * s), int(26 * s)
        label_w = int(86 * s)
        row_h = int(40 * s)
        font, th = cv2.FONT_HERSHEY_SIMPLEX, max(1, int(2 * s))
        fs = 0.72 * s

        n = len(self.progress)
        self._panel(frame, m - int(8 * s), m - int(8 * s),
                    m + label_w + bar_w + int(78 * s), m + n * row_h + int(44 * s), alpha=0.68)

        y = m + int(22 * s)
        for name, value in self.progress.items():
            full = value >= 1.0
            colour = (120, 255, 120) if full else (0, 235, 255)
            cv2.putText(frame, name, (m, y + int(6 * s)), font, fs, colour, th, cv2.LINE_AA)
            x0 = m + label_w
            cv2.rectangle(frame, (x0, y - int(14 * s)), (x0 + bar_w, y + int(bar_h - 14 * s)),
                          (70, 70, 70), -1)
            fill = int(bar_w * min(1.0, max(0.0, value)))
            if fill > 0:
                cv2.rectangle(frame, (x0, y - int(14 * s)), (x0 + fill, y + int(bar_h - 14 * s)),
                              (60, 200, 60) if full else (0, 170, 255), -1)
            cv2.rectangle(frame, (x0, y - int(14 * s)), (x0 + bar_w, y + int(bar_h - 14 * s)),
                          (200, 200, 200), max(1, int(1 * s)))
            cv2.putText(frame, f"{int(round(100 * min(1.0, value))):3d}%",
                        (x0 + bar_w + int(10 * s), y + int(6 * s)), font, 0.62 * s,
                        (255, 255, 255), th, cv2.LINE_AA)
            y += row_h

        # Red until the minimum image count is reached, then green.
        short = len(self.image_paths) < self.min_images_required
        cv2.putText(frame, f"Collected: {len(self.image_paths)} / {self.min_images_required}",
                    (m, y + int(10 * s)), font, 0.72 * s,
                    (80, 80, 255) if short else (120, 255, 120), th, cv2.LINE_AA)

    def _draw_live_readout(self, frame, s, m):
        """
        Large live pose readout in the top-right corner: what the board is
        doing right now (Pitch / Yaw / Dist), plus how much of the image the
        captured set has covered (Grid).

        Each note line shows the PER-BIN view counts, because that is what the
        bars actually score. A bar at 85% with "reached +24/-25 of 25" told the
        operator nothing about where to point the board next; "bins 3|3|1|0"
        says plainly that one end is empty.

        Note: OpenCV's Hershey fonts have no degree glyph, so angles are
        labelled "deg" in the note line rather than with a degree sign.
        """
        h, w = frame.shape[:2]
        font = cv2.FONT_HERSHEY_SIMPLEX
        th = max(2, int(2 * s))
        lab_fs, val_fs, note_fs = 0.66 * s, 1.15 * s, 0.48 * s
        row_h = int(64 * s)
        pw, ph = int(400 * s), int(5 * row_h + 26 * s)
        x0, y0 = w - pw - m, m
        self._panel(frame, x0, y0, x0 + pw, y0 + ph, alpha=0.72)

        detected = self.last_ret and self.last_view is not None
        v = self.last_view if detected else None
        gc, gr = self.tolerances["grid_cols"], self.tolerances["grid_rows"]
        gmv = max(1, self.tolerances["grid_min_views"])
        vpb = max(1, self.tolerances["views_per_bin"])
        n_cells = gc * gr

        # Grid measured the way the bar measures it: view-slots, not cells.
        seen = Counter()
        for p in self.view_params:
            seen.update(p["cells"])
        slots = sum(min(seen.get(i, 0), gmv) for i in range(n_cells))
        short = sum(1 for i in range(n_cells) if seen.get(i, 0) < gmv)

        # Per-bin counts straight from coverage_detail(), so the note can never
        # disagree with the bar above it.
        detail = self.coverage_detail(self.view_params) if self.view_params else {}

        def bins_note(key, unit):
            counts = [c for _, c in detail.get(key, [])]
            if not counts:
                return f"{unit}   no views yet"
            return f"{unit}   bins " + "|".join(str(c) for c in counts) + f"   need {vpb}"

        dists = [p["dist_mm"] for p in self.view_params
                 if np.isfinite(p["dist_mm"]) and p["dist_mm"] > 0]
        dist_note = bins_note("dist", "m") if len(dists) >= 2 else "m   need 2 depths"

        # Edge: all four gaps spelled out. The bar AVERAGES them, which hides
        # the one border that was never reached - and a single unconstrained
        # border is enough to wreck the FOV estimate.
        et = max(1.0, self.tolerances["edge_target_px"])
        gaps = self.edge_gaps(self.view_params)
        if all(np.isfinite(g) for g in gaps):
            worst = max(gaps)
            edge_val = "OK" if worst <= et else f"{worst:.0f}"
            edge_note = (f"px   L{gaps[0]:.0f} R{gaps[1]:.0f} "
                         f"T{gaps[2]:.0f} B{gaps[3]:.0f}   target {et:.0f}")
        else:
            edge_val, edge_note = "--", f"px   target {et:.0f}, no views yet"

        rows = [
            ("PITCH", f"{v['pitch']:+.0f}" if detected else "--", bins_note("pitch", "deg")),
            ("YAW", f"{v['yaw']:+.0f}" if detected else "--", bins_note("yaw", "deg")),
            ("DIST", f"{v['dist_mm'] / 1000.0:.2f}"
             if detected and np.isfinite(v["dist_mm"]) else "--", dist_note),
            ("GRID", f"{slots}/{n_cells * gmv}",
             f"view-slots   {short} of {n_cells} cells short" if short else "view-slots   all cells done"),
            ("EDGE", edge_val, edge_note),
        ]

        y = y0 + int(40 * s)
        for label, value, note in rows:
            cv2.putText(frame, label, (x0 + int(16 * s), y), font, lab_fs,
                        (185, 225, 255), th, cv2.LINE_AA)
            (tw, _), _ = cv2.getTextSize(value, font, val_fs, th)
            cv2.putText(frame, value, (x0 + pw - int(18 * s) - tw, y + int(6 * s)),
                        font, val_fs, (255, 255, 255), th, cv2.LINE_AA)
            cv2.putText(frame, note, (x0 + int(16 * s), y + int(26 * s)), font, note_fs,
                        (165, 165, 165), max(1, int(1 * s)), cv2.LINE_AA)
            y += row_h

        if detected and self.last_motion > self.tolerances["max_motion_px"]:
            txt, fs = "HOLD STILL", 1.25 * s
        elif not detected:
            txt, fs = "NO BOARD", 1.0 * s
        else:
            return
        colour = (0, 190, 255) if detected else (150, 150, 150)
        (tw, tht), _ = cv2.getTextSize(txt, font, fs, th + 1)
        bx, by = x0 + (pw - tw) // 2, y0 + ph + int(46 * s)
        self._panel(frame, bx - int(18 * s), by - tht - int(14 * s),
                    bx + tw + int(18 * s), by + int(16 * s), alpha=0.65)
        cv2.putText(frame, txt, (bx, by), font, fs, colour, th + 1, cv2.LINE_AA)

    def _draw_buttons(self, frame, s, m):
        h, w = frame.shape[:2]
        font = cv2.FONT_HERSHEY_SIMPLEX
        btn_w, btn_h = int(190 * s), int(58 * s)
        th = max(2, int(2 * s))
        gap = int(14 * s)

        # FOCUS sits above CALIB. It is live whenever a board is in view,
        # before and after calibration: focus is something you check first and
        # re-check after anyone touches the lens.
        foc_x, foc_y = w - btn_w - m, h - (btn_h * 3) - (gap * 2) - m
        self.focus_button_rect = (foc_x, foc_y, btn_w, btn_h)
        foc_live = bool(self.last_ret)
        cv2.rectangle(frame, (foc_x, foc_y), (foc_x + btn_w, foc_y + btn_h),
                      (120, 80, 190) if foc_live else (90, 90, 90), -1)
        cv2.rectangle(frame, (foc_x, foc_y), (foc_x + btn_w, foc_y + btn_h),
                      (230, 230, 230), max(1, int(1 * s)))
        (tw, tht), _ = cv2.getTextSize("FOCUS", font, 0.9 * s, th)
        cv2.putText(frame, "FOCUS", (foc_x + (btn_w - tw) // 2, foc_y + (btn_h + tht) // 2),
                    font, 0.9 * s, (255, 255, 255) if foc_live else (160, 160, 160),
                    th, cv2.LINE_AA)

        cal_x, cal_y = w - btn_w - m, h - (btn_h * 2) - gap - m
        self.button_rect = (cal_x, cal_y, btn_w, btn_h)
        cv2.rectangle(frame, (cal_x, cal_y), (cal_x + btn_w, cal_y + btn_h),
                      (0, 200, 0) if self.is_ready else (90, 90, 90), -1)
        cv2.rectangle(frame, (cal_x, cal_y), (cal_x + btn_w, cal_y + btn_h), (230, 230, 230),
                      max(1, int(1 * s)))
        (tw, tht), _ = cv2.getTextSize("CALIB", font, 0.9 * s, th)
        cv2.putText(frame, "CALIB", (cal_x + (btn_w - tw) // 2, cal_y + (btn_h + tht) // 2),
                    font, 0.9 * s, (255, 255, 255) if self.is_ready else (160, 160, 160),
                    th, cv2.LINE_AA)

        val_x, val_y = w - btn_w - m, h - btn_h - m
        self.val_button_rect = (val_x, val_y, btn_w, btn_h)
        cv2.rectangle(frame, (val_x, val_y), (val_x + btn_w, val_y + btn_h),
                      (200, 100, 0) if self.calibration_done else (90, 90, 90), -1)
        cv2.rectangle(frame, (val_x, val_y), (val_x + btn_w, val_y + btn_h), (230, 230, 230),
                      max(1, int(1 * s)))
        (tw, tht), _ = cv2.getTextSize("VALIDATE", font, 0.9 * s, th)
        cv2.putText(frame, "VALIDATE", (val_x + (btn_w - tw) // 2, val_y + (btn_h + tht) // 2),
                    font, 0.9 * s, (255, 255, 255) if self.calibration_done else (160, 160, 160),
                    th, cv2.LINE_AA)
    def _draw_edge_overlay(self, frame):
        """
        Blue band along each image border, showing how far that border still is
        from being reached.

        Shade is the Edge bar's own per-border deficit: darkest where nothing
        has come near, clear once the closest approach is within
        `edge_target_px`. The thin line IS the target - push the board's outer
        corners past it on all four sides.

        Grid cannot express this. At 4x3 on 1600x1200 the outer cells are
        400 px deep, so a board stopping 163 px short still fills them while
        the distortion model extrapolates across that whole strip - and that
        strip is exactly where radial distortion is largest.
        """
        h, w = frame.shape[:2]
        t = max(1.0, self.tolerances["edge_target_px"])
        gaps = self.edge_gaps(self.view_params)          # (left, right, top, bottom)

        s = self._ui_scale(w)
        font = cv2.FONT_HERSHEY_SIMPLEX
        fs, th = 0.58 * s, max(1, int(2 * s))
        band = int(min(4.0 * t, min(w, h) / 6.0))        # never swallow the frame
        if band < 2:
            return

        # Same expression as compute_coverage(), so shade and bar cannot drift.
        credits = [float(np.clip((4.0 * t - g) / (3.0 * t), 0.0, 1.0)) for g in gaps]

        def shade(roi, deficit):
            if roi.size == 0 or deficit <= 0.0:
                return
            keep = 1.0 - 0.55 * deficit                  # darken red+green
            roi[:, :, 0] = np.minimum(
                255, roi[:, :, 0].astype(np.uint16) + int(70 * deficit)).astype(np.uint8)
            roi[:, :, 1] = (roi[:, :, 1] * keep).astype(np.uint8)
            roi[:, :, 2] = (roi[:, :, 2] * keep).astype(np.uint8)

        for roi, credit in zip(
                (frame[:, 0:band], frame[:, w - band:w],
                 frame[0:band, :], frame[h - band:h, :]),
                credits):
            shade(roi, 1.0 - credit)

        # target guide lines
        gl, lw = (200, 160, 60), max(1, int(1 * s))
        ti = int(min(t, band - 1))
        cv2.line(frame, (ti, 0), (ti, h - 1), gl, lw)
        cv2.line(frame, (w - 1 - ti, 0), (w - 1 - ti, h - 1), gl, lw)
        cv2.line(frame, (0, ti), (w - 1, ti), gl, lw)
        cv2.line(frame, (0, h - 1 - ti), (w - 1, h - 1 - ti), gl, lw)

        # closest approach so far, per border
        col = (255, 210, 140)
        def label(g):
            if not np.isfinite(g):
                return "--"
            return "OK" if g <= t else f"{g:.0f}px"

        texts = [label(g) for g in gaps]
        sizes = [cv2.getTextSize(x, font, fs, th)[0] for x in texts]
        pos = [
            (int(6 * s), h // 2),                                    # left
            (w - band + int(6 * s), h // 2),                         # right
            ((w - sizes[2][0]) // 2, int(band * 0.62)),              # top
            ((w - sizes[3][0]) // 2, h - int(band * 0.42)),          # bottom
        ]
        for txt, (tx, ty) in zip(texts, pos):
            cv2.putText(frame, txt, (tx, ty), font, fs, col, th, cv2.LINE_AA)

    def _draw_grid_overlay(self, frame):
        """
        Faint grid. Cells are tinted in proportion to how many more views they
        still need, and each carries that number.

        This used to tint on a UNION of covered cells, so a cell went clear
        after ONE view - while the Grid bar counts `grid_min_views` DISTINCT
        views per cell. The tint therefore vanished while the bar was still at
        85-90%, and nothing on screen said which cells were short.
        """
        h, w = frame.shape[:2]
        gc, gr = self.tolerances["grid_cols"], self.tolerances["grid_rows"]
        gmv = max(1, self.tolerances["grid_min_views"])

        seen = Counter()
        for vp in self.view_params:
            seen.update(vp["cells"])

        s = self._ui_scale(w)
        font = cv2.FONT_HERSHEY_SIMPLEX
        fs, th = 0.9 * s, max(1, int(2 * s))
        cw, ch = w / gc, h / gr

        for idx in range(gc * gr):
            need = gmv - seen.get(idx, 0)
            if need <= 0:
                continue
            r, c = divmod(idx, gc)
            x0, y0 = int(c * cw), int(r * ch)
            x1, y1 = int((c + 1) * cw), int((r + 1) * ch)
            roi = frame[y0:y1, x0:x1]
            # full strength at zero views, fainter as the cell fills
            tint = int(round(40.0 * need / gmv))
            roi[:, :, 2] = np.minimum(255, roi[:, :, 2].astype(np.uint16) + tint).astype(np.uint8)
            txt = str(need)
            (tw, tht), _ = cv2.getTextSize(txt, font, fs, th)
            cv2.putText(frame, txt,
                        (x0 + (int(cw) - tw) // 2, y0 + (int(ch) + tht) // 2),
                        font, fs, (60, 60, 255), th, cv2.LINE_AA)

        for c in range(1, gc):
            cv2.line(frame, (int(c * cw), 0), (int(c * cw), h), (80, 80, 80), 1)
        for r in range(1, gr):
            cv2.line(frame, (0, int(r * ch)), (w, int(r * ch)), (80, 80, 80), 1)

    def process_focus_gate_frame(self, frame, result):
        """
        The focus-check screen: live preview, a MEASURE button, and the last
        verdict. Detection keeps running so the operator can see the board is
        in view before spending a measurement on it.
        """
        if result is not None:
            ret, corners, _method, _gray = result
            self.last_ret = ret
            if ret:
                self.last_corners = corners
        if self.last_ret and self.last_corners is not None:
            cv2.drawChessboardCorners(frame, self.board_size, self.last_corners, True)

        h, w = frame.shape[:2]
        s = self._ui_scale(w)
        m = int(18 * s)
        font, th = cv2.FONT_HERSHEY_SIMPLEX, max(2, int(2 * s))

        r = self.focus_gate_result
        _gd = _gate_distance(self.config)
        lines = ([f"Hold the board about {_gd[0]:.0f} mm away "
                  f"({_gd[1]:.0f}-{_gd[2]:.0f} mm), then press MEASURE."]
                 if _gd else
                 ["Hold the checkerboard in view and press MEASURE."])
        lines.append("Focus the lens at this distance, then MEASURE until it passes."
                     if _focus_tool(self.config) else
                     "Capture cannot start until the lens passes this check.")
        # Kept for the verdict branch below, which used to replace `lines`
        # outright and so threw away the one number this screen is asking for.
        _target_line = lines[0]
        colour = (0, 255, 255)
        title = ("FOCUS CHECK" if _focus_tool(self.config)
                 else "FOCUS CHECK - required before capture")
        if r is not None and _focus_tool(self.config):
            # The focus tool shows the verdict only; the merit, sigma and the
            # reason for a fail are in session_log.txt.
            if r.get("passed"):
                colour, title = (120, 255, 120), "FOCUS CHECK - PASS"
                lines = [_target_line, "Press FINISH to end, or MEASURE again."]
            else:
                colour, title = (80, 80, 255), "FOCUS CHECK - FAIL"
                lines = [_target_line]
        elif r is not None:
            if r.get("passed"):
                colour = (120, 255, 120)
                lines = [f"PASS - {r['verdict']}, merit {r['merit']:.0f} "
                         f"(need {self.focus_gate_need:.0f})",
                         "Press FINISH to end the check, or MEASURE again."
                         if _focus_tool(self.config) else
                         "Press PROCEED to start capturing."]
            elif r.get("measured"):
                colour = (80, 80, 255)
                lines = [f"FAIL - {r['verdict']}, merit {r['merit']:.0f} "
                         f"(need {self.focus_gate_need:.0f})",
                         r.get("why", "Adjust the focus and measure again.")] + [_target_line]
            else:
                colour = (0, 200, 255)
                lines = ["Could not measure this frame.",
                         r.get("why", "Try again.")] + [_target_line]

        # Wrapped, not cut: the fail reason is usually the longest line and
        # its end ("... 8% needed") is the part the operator acts on.
        import textwrap
        lines = [part for ln in lines for part in (textwrap.wrap(ln, 84) or [""])][:5]
        self._panel(frame, m - int(8 * s), m - int(8 * s),
                    m + int(900 * s), m + int((52 + 30 * len(lines)) * s))
        cv2.putText(frame, title,
                    (m, m + int(28 * s)), font, 0.8 * s, colour, th, cv2.LINE_AA)
        y = m + int(62 * s)
        for ln in lines:
            cv2.putText(frame, ln, (m, y), font, 0.62 * s,
                        (235, 235, 235), max(1, int(1 * s)), cv2.LINE_AA)
            y += int(30 * s)

        # Naming the board only when detection is failing: that is when it is
        # news. "Board NOT detected" on its own reads as a focus problem, and
        # the planner may well have chosen a board nobody has picked up yet.
        det = ("Board detected" if self.last_ret else
               f"Board NOT detected - expecting the whole "
               f"{targets.active().describe() if targets.marker_board_active() else ''}"
               if targets.marker_board_active() else
               f"Board NOT detected - expecting {self.board_size[0]}x"
               f"{self.board_size[1]} inner corners, {self.square_size:g} mm squares")
        # Live distance while the board is up: the screen asks for one, so
        # it should show the one it is getting.
        # "Too far" is decided by the board's actual cover - the same number
        # MEASURE will compute - so "good" only ever shows when the coverage
        # test will pass. The distance is there to aim by.
        if self.last_ret and self.last_corners is not None and _gd:
            _d = self._gate_live_distance(self.last_corners)
            _c = _corner_cover(self.last_corners, w, h)
            _dt = "" if _d is None else f"{_d:.0f} mm, "
            fill = f"fills {100 * _c:.0f}% (needs {100 * _gd[3]:.0f}%)"
            if _c < _gd[3]:
                det += f"  |  {_dt}{fill} - too far, come closer to ~{_gd[0]:.0f} mm"
            elif _d is not None and _d < _gd[1]:
                det += f"  |  {_dt}too close, back off to ~{_gd[0]:.0f} mm"
            else:
                det += f"  |  {_dt}{fill} - good, press MEASURE"
        cv2.putText(frame, det, (m, h - m - int(10 * s)), font, 0.66 * s,
                    (120, 255, 120) if self.last_ret else (80, 80, 255),
                    th, cv2.LINE_AA)

        btn_w, btn_h, gap = int(210 * s), int(58 * s), int(14 * s)
        bx = w - btn_w - m

        by = h - btn_h - m
        self.gate_back_rect = (bx, by, btn_w, btn_h)
        self._gate_button(frame, self.gate_back_rect, "BACK", (90, 90, 110), True, s)

        by -= btn_h + gap
        self.gate_measure_rect = (bx, by, btn_w, btn_h)
        self._gate_button(frame, self.gate_measure_rect, "MEASURE",
                          (120, 80, 190), bool(self.last_ret), s)

        by -= btn_h + gap
        if self.focus_gate_passed:
            self.gate_proceed_rect = (bx, by, btn_w, btn_h)
            self._gate_button(frame, self.gate_proceed_rect,
                              "FINISH" if _focus_tool(self.config) else "PROCEED",
                              (0, 200, 0), True, s)
        else:
            self.gate_proceed_rect = None

        return frame

    def _gate_live_distance(self, corners):
        """
        Roughly how far the board is, for aiming during the focus check.

        The gate does not build view parameters, so this does its own
        solvePnP against the same approximate K the coverage bars use. It
        reports the distance to the board CENTRE, which for an off-axis board
        is longer than the perpendicular depth - fine to aim with, and the
        reason the pass/fail still rests on coverage rather than on this.
        """
        try:
            ok, rvec, tvec = cv2.solvePnP(
                self.objp.astype(np.float64), corners, self._approx_K(), None,
                flags=cv2.SOLVEPNP_IPPE)
            if not ok:
                return None
            R, _ = cv2.Rodrigues(rvec)
            centre = R @ self.objp.mean(axis=0).astype(np.float64) + tvec.ravel()
            return float(np.linalg.norm(centre))
        except cv2.error:
            return None


    def _gate_button(self, frame, rect, text, colour, live, s):
        x, y, bw, bh = rect
        font, th = cv2.FONT_HERSHEY_SIMPLEX, max(2, int(2 * s))
        cv2.rectangle(frame, (x, y), (x + bw, y + bh),
                      colour if live else (90, 90, 90), -1)
        cv2.rectangle(frame, (x, y), (x + bw, y + bh), (230, 230, 230),
                      max(1, int(1 * s)))
        (tw, tht), _ = cv2.getTextSize(text, font, 0.9 * s, th)
        cv2.putText(frame, text, (x + (bw - tw) // 2, y + (bh + tht) // 2),
                    font, 0.9 * s, (255, 255, 255) if live else (160, 160, 160),
                    th, cv2.LINE_AA)

    def process_validation_capture_frame(self, frame, result):
        """
        Live view shown after the user clicks VALIDATE. Full-resolution
        detection runs on the worker thread (as fast as it can keep up, not
        on every displayed frame). The stored gray image is the one the
        corners came from, so CAPTURE always saves a matching pair.
        """
        if result is not None:
            ok, corners, _method, det_gray = result
            self.live_val_ret = ok
            self.live_val_corners = corners if ok else None
            self.live_val_gray = det_gray

        ret = self.live_val_ret
        if ret and self.live_val_corners is not None:
            cv2.drawChessboardCorners(frame, self.board_size, self.live_val_corners, True)

        h, w = frame.shape[:2]
        s = self._ui_scale(w)
        m = int(18 * s)
        font, th = cv2.FONT_HERSHEY_SIMPLEX, max(2, int(2 * s))

        self._panel(frame, m - int(8 * s), m - int(8 * s), m + int(660 * s), m + int(78 * s))
        cv2.putText(frame, "Hold checkerboard FRONTO-PLANAR to the camera",
                    (m, m + int(26 * s)), font, 0.78 * s, (0, 255, 255), th, cv2.LINE_AA)
        status_txt = "Board detected - ready to CAPTURE" if ret else "Board NOT detected"
        cv2.putText(frame, status_txt, (m, m + int(62 * s)), font, 0.7 * s,
                    (120, 255, 120) if ret else (80, 80, 255), th, cv2.LINE_AA)

        btn_w, btn_h = int(220 * s), int(58 * s)
        cap_x, cap_y = w - btn_w - m, h - btn_h - m
        self.capture_button_rect = (cap_x, cap_y, btn_w, btn_h)
        cv2.rectangle(frame, (cap_x, cap_y), (cap_x + btn_w, cap_y + btn_h),
                      (0, 200, 0) if ret else (90, 90, 90), -1)
        cv2.rectangle(frame, (cap_x, cap_y), (cap_x + btn_w, cap_y + btn_h), (230, 230, 230),
                      max(1, int(1 * s)))
        (tw, tht), _ = cv2.getTextSize("CAPTURE", font, 0.9 * s, th)
        cv2.putText(frame, "CAPTURE", (cap_x + (btn_w - tw) // 2, cap_y + (btn_h + tht) // 2),
                    font, 0.9 * s, (255, 255, 255) if ret else (160, 160, 160), th, cv2.LINE_AA)

        return frame

    def capture_validation_image(self):
        """
        Saves the current live frame as the fronto-planar validation image
        and prompts the user to enter the actual measured depth (Zactual).
        """
        if not self.live_val_ret or self.live_val_corners is None:
            print("[!] Checkerboard not detected in the live frame - cannot capture.")
            return

        val_path = os.path.join(self.output_dir, "validation_frontoplanar.png")
        cv2.imwrite(val_path, self.live_val_gray, [cv2.IMWRITE_PNG_COMPRESSION, PNG_COMPRESSION_LEVEL])
        self.captured_val_path = val_path
        self.captured_val_corners = self.live_val_corners.copy()

        # Prompt for Zactual via a small tkinter dialog (units match SQUARE_SIZE, i.e. mm)
        z_val = bridge.ask_float(
            "Enter Actual Depth (Zactual)",
            "Enter the ACTUAL measured depth to the checkerboard\n"
            "(same units as your Square Size, i.e. mm):", minvalue=0.0001
        )

        if z_val is None:
            print("[!] Zactual not provided - validation capture cancelled.")
            self.captured_val_path = None
            self.captured_val_corners = None
            return

        self.z_actual = float(z_val)
        print(f"✅ Captured fronto-planar validation image: {val_path}")
        print(f"   Zactual = {self.z_actual:.2f} mm (user-entered)")
        self.validation_capture_mode = False

    def save_dataset(self, output_dir):
        """
        Persist detected corners next to the captured images so a failed
        calibration never costs a whole capture session. The archive can be
        recalibrated offline without recapturing anything.
        """
        try:
            path = os.path.join(output_dir, "dataset.npz")
            np.savez_compressed(
                path,
                imgpoints=np.asarray(self.imgpoints, dtype=np.float32),
                objp=self.objp,
                image_paths=np.asarray(self.image_paths),
                board_size=np.asarray(self.board_size),
                square_size=np.asarray([self.square_size]),
                image_size=np.asarray(self.image_size if self.image_size else (0, 0)),
                fov=np.asarray([self.hfov, self.vfov]),
            )
            print(f"  [i] Corner dataset saved to {path} ({len(self.imgpoints)} views).")
        except Exception as e:                      # never let a backup failure stop calibration
            print(f"  [!] Could not save corner dataset: {e}")

    def compute_per_view_errors(self, objpoints, imgpoints, rvecs, tvecs, K, dist, model_type):
        errors = []
        for i in range(len(objpoints)):
            if model_type.lower() == "fisheye":
                obj_fe = objpoints[i].reshape(-1, 1, 3)
                img_fe = imgpoints[i].reshape(-1, 1, 2)
                imgpoints2, _ = cv2.fisheye.projectPoints(obj_fe, rvecs[i], tvecs[i], K, dist)
                error = cv2.norm(img_fe, imgpoints2, cv2.NORM_L2) / np.sqrt(len(imgpoints2))
            else:
                # Covers both "pinhole" and "pinhole_rational" — cv2.projectPoints
                # reads the distortion model directly from dist's coefficient count.
                imgpoints2, _ = cv2.projectPoints(objpoints[i], rvecs[i], tvecs[i], K, dist)
                error = cv2.norm(imgpoints[i], imgpoints2, cv2.NORM_L2) / np.sqrt(len(imgpoints2))
            errors.append(error)
        return np.array(errors)

    def run_calibration_and_save(self, output_dir):
        if len(self.image_paths) < self.min_images_required and not self.config.get("OVERRIDE_MIN_IMAGES", False):
            print(f"Only {len(self.image_paths)} images. Collect at least {self.min_images_required} before calibrating!")
            return

        self.output_dir = output_dir
        model_key = self.config["DISTORTION_MODEL"].lower()
        model_is_fisheye = (model_key == "fisheye")
        model_is_rational = (model_key == "pinhole_rational")

        model_label = "Fisheye" if model_is_fisheye else ("Rational Pinhole" if model_is_rational else "Pinhole")
        print(f"\n[▶] Starting Iterative {model_label} Calibration with Outlier Rejection …")

        # Make sure every queued capture is on disk before files are moved/deleted.
        if self.writer is not None:
            self.writer.flush()
        self.save_dataset(output_dir)


        want = max(4, int(self.tolerances["min_inliers"]))
        if len(self.image_paths) < want:
            print(f"  [!] Only {len(self.image_paths)} views captured. Calibration from fewer than "
                  f"{want} views is poorly constrained — the result may fit these images well "
                  f"and generalise badly. Collect more before trusting it.")

        if self.image_size is None:
            first_img = cv2.imread(self.image_paths[0], cv2.IMREAD_GRAYSCALE)
            self.image_size = (first_img.shape[1], first_img.shape[0])
            del first_img
        img_size = self.image_size

        if model_is_fisheye:
            # The cold pass is seeded with the FOV-derived K and USE_INTRINSIC_GUESS.
            # Starting cv2.fisheye.calibrate from a zero K (OpenCV's own weak
            # internal init) lets the alternating intrinsic/extrinsic refinement
            # wander until InitExtrinsics degenerates and OpenCV aborts the
            # process with an assertion. A sane seed makes it converge instead.
            FLAGS_COLD = (cv2.fisheye.CALIB_RECOMPUTE_EXTRINSIC | cv2.fisheye.CALIB_FIX_SKEW
                          | cv2.fisheye.CALIB_USE_INTRINSIC_GUESS)
            FLAGS_WARM = FLAGS_COLD
            dist = np.zeros((4, 1), dtype=np.float64)
        elif model_is_rational:
            FLAGS_COLD = cv2.CALIB_RATIONAL_MODEL
            FLAGS_WARM = cv2.CALIB_RATIONAL_MODEL | cv2.CALIB_USE_INTRINSIC_GUESS
            dist = np.zeros((8, 1), dtype=np.float64)
        else:
            FLAGS_COLD = 0
            FLAGS_WARM = cv2.CALIB_USE_INTRINSIC_GUESS
            dist = np.zeros((5, 1), dtype=np.float64)

        # Use user-supplied advanced settings when available, otherwise fall back to defaults.
        MAX_PASSES     = int(self.config.get("MAX_PASSES",     20))
        CONVERGE_DELTA = float(self.config.get("CONVERGE_DELTA", 0.0001))
        OL_START       = float(self.config.get("OL_START",       2.5))
        OL_STEP        = float(self.config.get("OL_STEP",        0.2))
        OL_MIN         = float(self.config.get("OL_MIN",         1.2))

        cur_obj = list(self.objpoints)
        cur_img = list(self.imgpoints)
        cur_paths = list(self.image_paths)
        have_params = len(self.view_params) == len(self.image_paths)
        cur_params = list(self.view_params) if have_params else []

        # Drop views the solver cannot handle at all, before it sees them.
        cur_obj, cur_img, cur_paths, screened = screen_views(
            cur_obj, cur_img, cur_paths, self.board_size)
        if screened:
            print(f"  [!] {len(screened)} view(s) dropped before calibration:")
            for idx, path, reason in screened:
                print(f"      {os.path.basename(path)}: {reason}")
            if have_params:
                bad = {i for i, _, _ in screened}
                cur_params = [v for i, v in enumerate(cur_params) if i not in bad]
        if len(cur_obj) < 4:
            print(f"❌ Only {len(cur_obj)} usable views remain after screening. Cannot calibrate.")
            return

        K = (theoretical_K(img_size, model_key, self.hfov, self.vfov)
             if model_is_fisheye else np.zeros((3, 3), dtype=np.float64))
        prev_rms = float("inf")
        ol_mult  = OL_START
        flags    = FLAGS_COLD

        def _fit_once(obj_list, img_list, K_in, dist_in, fit_flags, crit):
            if model_is_fisheye:
                obj_pts = [o.reshape(-1, 1, 3).astype(np.float64) for o in obj_list]
                img_pts = [i.reshape(-1, 1, 2).astype(np.float64) for i in img_list]
                return cv2.fisheye.calibrate(
                    obj_pts, img_pts, img_size, K_in, dist_in,
                    flags=fit_flags, criteria=crit
                )
            # Both "pinhole" and "pinhole_rational" go through calibrateCamera;
            # the flag (set above) is what tells OpenCV to fit k4,k5,k6 as well.
            return cv2.calibrateCamera(
                obj_list, img_list, img_size, K_in, dist_in,
                flags=fit_flags, criteria=crit
            )

        def _fit(obj_list, img_list, K_in, dist_in, fit_flags, crit):
            """
            Fit with fallbacks. cv2.fisheye.calibrate can abort on an
            assertion mid-optimisation; when it does, retry from a
            deliberately conservative starting point instead of taking the
            whole application down with it. Every result is sanity-checked,
            because a diverged fit can also return quietly with a negative or
            absurd focal length.
            """
            attempts = [("requested", K_in, dist_in, fit_flags, crit)]
            if model_is_fisheye:
                warm_crit = (cv2.TERM_CRITERIA_EPS + cv2.TERM_CRITERIA_MAX_ITER, 30, 1e-6)
                fixed = (cv2.fisheye.CALIB_FIX_SKEW | cv2.fisheye.CALIB_USE_INTRINSIC_GUESS)
                attempts.append(("theoretical seed, extrinsics fixed",
                                 theoretical_K(img_size, model_key, self.hfov, self.vfov),
                                 np.zeros((4, 1)), fixed, warm_crit))
            last_err = None
            for label, K0, d0, fl, cr in attempts:
                try:
                    out = _fit_once(obj_list, img_list, np.array(K0, dtype=np.float64),
                                    np.array(d0, dtype=np.float64), fl, cr)
                except cv2.error as e:
                    last_err = str(e).strip().splitlines()[-1]
                    continue
                ok, why = sane_intrinsics(out[1], out[2], img_size, model_key, self.hfov, self.vfov)
                if ok:
                    if label != "requested":
                        print(f"  [i] Solver aborted; recovered using fallback: {label}.")
                        # Refine the recovered estimate with the normal settings.
                        try:
                            out2 = _fit_once(obj_list, img_list, out[1].copy(), out[2].copy(),
                                             FLAGS_WARM, crit)
                            if sane_intrinsics(out2[1], out2[2], img_size, model_key,
                                               self.hfov, self.vfov)[0]:
                                return out2
                        except cv2.error:
                            pass
                    return out
                last_err = why
            raise RuntimeError(
                "Calibration did not converge to a usable camera matrix "
                f"({last_err}). This usually means the dataset is too small or too "
                "one-sided for the selected distortion model, or that the Lens FOV "
                f"entered ({self.hfov} x {self.vfov} deg) does not match this camera. "
                "Check the FOV, try a different Distortion Model, or collect more varied views."
            )

        for pass_num in range(1, MAX_PASSES + 1):
            # Pass 1 starts cold and needs the tight criteria; later passes start
            # from a good estimate and only drive outlier selection, so a looser
            # solve is enough. The final refit below restores full precision.
            crit = TERM_CRIT_TIGHT if pass_num == 1 else TERM_CRIT_WARM
            rms, K, dist, rvecs, tvecs = _fit(cur_obj, cur_img, K, dist, flags, crit)

            pve = self.compute_per_view_errors(cur_obj, cur_img, rvecs, tvecs, K, dist, self.config["DISTORTION_MODEL"])
            improvement = prev_rms - rms

            # Pass 1 uses median multiplier to prune extreme outliers.
            # Pass 2+ applies the 0.4 px ceiling to drive error below target tolerance.
            rel_threshold = ol_mult * np.median(pve)
            threshold = min(rel_threshold, 0.4) if pass_num > 1 else rel_threshold
            keep      = pve <= threshold
            n_keep    = int(keep.sum())
            n_rej     = int((~keep).sum())

            print(f"  Pass-{pass_num}  RMS={rms:.4f} px  "
                  f"(Δ={improvement:+.4f})  outlier_thr={threshold:.4f} px  "
                  f"rejected={n_rej}  kept={n_keep}")

            # Never cut below Min Inliers, and never claim to keep more
            # frames than actually exist in the current set.
            min_inliers = max(4, int(self.tolerances["min_inliers"]))
            floor = min(min_inliers, len(pve))
            if n_keep < floor:
                print(f"  [!] Rejection would leave {n_keep} frames; min inliers floor is "
                      f"{min_inliers} - keeping the {floor} best instead.")
                best_indices = np.argsort(pve)[:floor]
                keep = np.zeros(len(pve), dtype=bool)
                keep[best_indices] = True
                n_keep = floor
                n_rej = len(pve) - n_keep

            cur_obj = [o for o, k in zip(cur_obj, keep) if k]
            cur_img = [i for i, k in zip(cur_img, keep) if k]
            cur_paths = [p for p, k in zip(cur_paths, keep) if k]
            if have_params:
                cur_params = [v for v, k in zip(cur_params, keep) if k]

            # Converge if target error is met and no outliers remain,
            # or if 0.4 px threshold is active and zero frames exceed it.
            if pass_num > 1 and (n_rej == 0 and threshold <= 0.4 or rms <= 0.5 and improvement < CONVERGE_DELTA):
                print(f"  → Converged after pass {pass_num}.")
                break

            prev_rms = rms
            ol_mult  = max(OL_MIN, ol_mult - OL_STEP)
            flags    = FLAGS_WARM

        # Final tight refit on the surviving inliers. This (a) restores full
        # solver precision after the looser warm passes and (b) guarantees the
        # saved K/dist/RMS describe exactly the frames kept as inliers.
        rms, K, dist, rvecs, tvecs = _fit(cur_obj, cur_img, K, dist, FLAGS_WARM, TERM_CRIT_TIGHT)
        print(f"  Final refit on {len(cur_obj)} inliers  RMS={rms:.4f} px")

        self.final_rms = float(rms)
        print(f"\n  Final RMS reprojection error  : {self.final_rms:.4f} px")

        # Raw captures are never deleted: they are the record of the session and
        # let you recalibrate offline with different settings. Rejected frames
        # simply do not get copied into the inlier folder.
        #
        # The inlier folder is emptied first, so pressing CALIB again (or
        # changing the distortion model and retrying) can never leave stale
        # images from a previous run mixed in with the current ones.
        dest_dir = reset_directory(inlier_dir(output_dir))
        final_inlier_paths = []
        for i, path in enumerate(cur_paths):
            new_path = os.path.join(dest_dir, f"inlier_{i:04d}.png")
            if os.path.abspath(path) != os.path.abspath(new_path):
                shutil.copy2(path, new_path)
            final_inlier_paths.append(new_path)
        n_rejected = len(self.image_paths) - len(cur_paths)
        print(f"  {len(final_inlier_paths)} inliers copied to '{os.path.relpath(dest_dir, output_dir)}/' "
              f"({n_rejected} rejected; all {len(self.image_paths)} raw frames kept in "
              f"'{RAW_SUBDIR}/')")

        self.K = K
        self.dist = dist
        self.inlier_paths = final_inlier_paths
        self.inlier_imgpoints = list(cur_img)

        # Coverage of the frames that SURVIVED outlier rejection. The live bars
        # describe everything captured; rejection often removes exactly the edge
        # and steep-tilt views that filled them.
        if have_params:
            self.inlier_coverage = self.compute_coverage(cur_params)
            captured_cov = self.compute_coverage(self.view_params)
            print("\n--- Coverage of inlier set (captured -> inliers) ---")
            for k, v in self.inlier_coverage.items():
                c = captured_cov[k]
                if v >= 1.0:
                    flag = ""
                elif v < c - 1e-6:
                    flag = "   <-- lost after outlier rejection"
                else:
                    flag = "   <-- never fully covered"
                print(f"  {k:<6}: {100 * min(c, 1.0):5.1f}% -> {100 * min(v, 1.0):5.1f}%{flag}")
            l, r, tp, b = self.edge_gaps(cur_params)
            print(f"  Corner reach (inliers): left {l:.0f}px  right {r:.0f}px  "
                  f"top {tp:.0f}px  bottom {b:.0f}px  "
                  f"(target {self.tolerances['edge_target_px']:.0f}px)")
            gc, gr = self.tolerances["grid_cols"], self.tolerances["grid_rows"]
            covered = set().union(*(vp["cells"] for vp in cur_params)) if cur_params else set()
            missing = sorted(set(range(gc * gr)) - covered)
            if missing:
                print("  Uncovered grid cells (row, col): " +
                      ", ".join(f"({i // gc}, {i % gc})" for i in missing))
            det = self.coverage_detail(cur_params)
            print("  Views per bin (inliers):")
            for key in ("pitch", "yaw"):
                print(f"    {key:<5}: " + "  ".join(f"[{lo}] {n}" for lo, n in det[key]))
            if det["dist"]:
                print("    dist : " + "  ".join(f"[{lo}] {n}" for lo, n in det["dist"]))
            if len(cur_params) < max(4, int(self.tolerances["min_inliers"])):
                print(f"  [!] Only {len(cur_params)} inliers survived. That is too few for a "
                      f"trustworthy calibration — recapture with more views, or relax the "
                      f"outlier settings (raise OL Min, or the 0.4 px cap).")
            if any(v < 1.0 for v in self.inlier_coverage.values()):
                print("  [!] Inlier coverage is incomplete. Intrinsics may be poorly constrained "
                      "in those regions/poses; consider relaxing the outlier threshold or "
                      "recollecting those views.")

        # Guard: confirm the produced distortion vector actually matches the
        # coefficient count expected for the selected model. This prevents a
        # stale/mismatched self.dist from silently reaching validation if the
        # dropdown selection and calibration state ever get out of sync.
        if model_key not in EXPECTED_DIST_COEFFS:
            raise RuntimeError(
                f"Unrecognized distortion model '{model_key}' — no expected "
                f"coefficient count registered in EXPECTED_DIST_COEFFS."
            )
        expected = EXPECTED_DIST_COEFFS[model_key]
        dist_flat = np.asarray(self.dist).ravel()
        actual = dist_flat.size

        if actual != expected:
            # Known OpenCV behavior (confirmed on 4.13.0): calibrateCamera can
            # return the full 14-element distortion vector even when only
            # CALIB_RATIONAL_MODEL is requested, leaving thin-prism/tilted
            # terms (indices 8-13) fixed at exactly 0.0 rather than omitting
            # them. This is expected on some OpenCV versions, not an error.
            print(f"[i] cv2={cv2.__version__}  flags_used={flags:#x}  "
                  f"dist_returned={actual} coeffs, expected={expected} for '{model_key}' "
                  f"(OpenCV version returns the full-length vector; trailing terms should be 0)")

            # OpenCV's distortion vector is always ordered
            # (k1,k2,p1,p2,k3,k4,k5,k6,s1,s2,s3,s4,taux,tauy). If it came back
            # longer than requested, the leading `expected` terms are still
            # the correct rational-model coefficients — but only truncate if
            # the trailing (unrequested) terms are actually ~0. If they're
            # not, the extra distortion flags were genuinely active and
            # fitted real values, so truncating would silently discard them.
            if actual > expected:
                trailing = dist_flat[expected:]
                if np.allclose(trailing, 0.0, atol=1e-8):
                    print(f"    Trailing {actual - expected} coeffs are ~0 — "
                          f"truncating to the first {expected} (safe).")
                    self.dist = dist_flat[:expected].reshape(-1, 1)
                else:
                    raise RuntimeError(
                        f"Distortion coefficient mismatch after calibration: got {actual}, "
                        f"expected {expected} for model '{model_key}', and trailing terms "
                        f"are non-zero ({trailing}) — extra distortion flags were genuinely "
                        f"active. Check flags_used above against the model you intended."
                    )
            else:
                raise RuntimeError(
                    f"Distortion coefficient mismatch after calibration: got {actual}, "
                    f"expected {expected} for model '{model_key}'. "
                    f"Calibration and validation must use the same distortion model."
                )

        self.calibration_done = True

        # --- ADDED: Print Intrinsics here ---
        print("\n--- Estimated Intrinsics ---")
        print(f"Camera Matrix (K):\n{self.K}")
        print(f"Distortion Coefficients:\n{self.dist.ravel()}")
        print(f"fx: {self.K[0,0]:.2f}, fy: {self.K[1,1]:.2f}")
        print(f"cx: {self.K[0,2]:.2f}, cy: {self.K[1,2]:.2f}\n")

    def run_validation(self):
        if not self.calibration_done:
            print("Please run calibration first.")
            return

        # Re-confirm model/coefficient consistency before validation runs,
        # in case config or self.dist changed between calibrate and validate.
        model_key = self.config["DISTORTION_MODEL"].lower()
        if model_key not in EXPECTED_DIST_COEFFS:
            print(f"❌ FAILED: Unrecognized distortion model '{model_key}'. Cannot validate.")
            return
        expected = EXPECTED_DIST_COEFFS[model_key]
        actual = int(np.asarray(self.dist).size)
        if actual != expected:
            print(f"❌ FAILED: Distortion coeff mismatch – got {actual}, "
                  f"expected {expected} for model '{model_key}'. Recalibrate before validating.")
            return

        print("\n--- 1. Computing Theoretical Parameters ---")
        if self.image_size is None:
            first_img = cv2.imread(self.inlier_paths[0], cv2.IMREAD_GRAYSCALE)
            self.image_size = (first_img.shape[1], first_img.shape[0])
            del first_img
        img_width, img_height = self.image_size

        # Focal length alone cannot be validated against a formula: for the
        # fisheye model, f and the k1..k4 coefficients jointly determine the
        # field of view, so the same lens can be described by quite different
        # f values. What IS comparable to the datasheet is the field of view
        # the fitted model actually produces, so that is the pass/fail test.
        theo_K = theoretical_K(self.image_size, model_key, self.hfov, self.vfov)
        theo_fx, theo_fy = theo_K[0, 0], theo_K[1, 1]     # equal: square pixels
        theo_cx, theo_cy = theo_K[0, 2], theo_K[1, 2]
        print(f"  Model '{model_key}': reference f = {theo_fx:.1f} px for both axes "
              f"(square pixels), from HFOV={self.hfov} and width {img_width} "
              f"- used for seeding and as a gross sanity bound, not as the pass/fail test")

        ok_fov, fov_msg, suggested_vfov = fov_consistency(
            self.image_size, model_key, self.hfov, self.vfov)
        if not ok_fov:
            _eq = use_equidistant(model_key, self.hfov)
            print(f"  [!] The Lens FOV entered is not self-consistent: HFOV implies "
                  f"f={focal_from_fov(img_width, self.hfov, _eq):.1f} px "
                  f"but VFOV implies f={focal_from_fov(img_height, self.vfov, _eq):.1f} px. "
                  f"For this resolution VFOV should be about {suggested_vfov:.1f} deg. "
                  f"Until that is fixed the fx/fy checks below are comparing against "
                  f"partly wrong targets.")

        pts_for_extent = self.inlier_imgpoints or self.imgpoints
        extent = coverage_extent(pts_for_extent, self.image_size) if pts_for_extent else None
        if extent is not None:
            print(f"  Corner reach: left {extent['left_px']:.0f}px  right {extent['right_px']:.0f}px  "
                  f"top {extent['top_px']:.0f}px  bottom {extent['bottom_px']:.0f}px from the edges "
                  f"(worst {100 * extent['worst_frac']:.0f}% of the frame never had a corner)")

        got_h, got_v = model_fov(self.K, self.image_size)
        if got_h is not None:
            print(f"  FOV your calibration describes: "
                  f"H={got_h:.1f} deg, V={got_v:.1f} deg  (you entered "
                  f"H={self.hfov:g}, V={self.vfov:g})")
            print(f"      pinhole relation from K alone - the same formula for every "
                  f"distortion model, matching how datasheet FOV is quoted")
            d_h, d_v = distortion_model_fov(self.K, self.dist, self.image_size, model_key)
            if d_h is not None and (abs(d_h - got_h) > 2.0 or abs(d_v - got_v) > 2.0):
                print(f"      [i] un-projecting the edge pixels through the fitted "
                      f"'{model_key}' model instead would read H={d_h:.1f}, V={d_v:.1f}. "
                      f"That gap is a property of the model family, not of the lens, "
                      f"and is not used for pass/fail.")


        aspect = float(self.K[1, 1]) / max(1e-9, float(self.K[0, 0]))
        print(f"  Calibrated fy/fx = {aspect:.4f} "
              f"({'square pixels, as expected' if abs(aspect - 1.0) <= 0.02 else 'UNEXPECTED - a square-pixel sensor should give ~1.000'})")

        calib_fx = self.K[0, 0]
        calib_fy = self.K[1, 1]
        calib_cx = self.K[0, 2]
        calib_cy = self.K[1, 2]

        fx_diff = abs(calib_fx - theo_fx) / theo_fx * 100
        fy_diff = abs(calib_fy - theo_fy) / theo_fy * 100
        cx_diff = abs(calib_cx - theo_cx)
        cy_diff = abs(calib_cy - theo_cy)

        tol_focal  = float(self.config.get("TOL_FOCAL_PERCENT", TOLERANCE_FOCAL_PERCENT))
        tol_center = float(self.config.get("TOL_CENTER_PIXELS", TOLERANCE_CENTER_PIXELS))
        tol_angle  = float(self.config.get("TOL_ANGLE_DEG",     TOLERANCE_ANGLE_DEG))

        print(f"  Calibrated f: fx={calib_fx:.1f}, fy={calib_fy:.1f} "
              f"(informational: {fx_diff:.1f}% / {fy_diff:.1f}% from the reference f)")

        # Pass/fail on field of view, in the same units as the datasheet.
        hfov_diff = abs(got_h - self.hfov) / self.hfov * 100 if got_h is not None else None
        vfov_diff = abs(got_v - self.vfov) / self.vfov * 100 if got_v is not None else None
        fov_checked = hfov_diff is not None
        if not fov_checked:
            print("  [!] Could not un-project the image edges with this model, so the FOV "
                  "check is skipped and the focal-length comparison is used instead.")

        intrinsics_passed = (cx_diff <= tol_center and cy_diff <= tol_center)
        if fov_checked:
            intrinsics_passed = intrinsics_passed and (hfov_diff <= tol_focal and
                                                       vfov_diff <= tol_focal)
        else:
            intrinsics_passed = intrinsics_passed and (fx_diff <= tol_focal and
                                                       fy_diff <= tol_focal)

        print("\n--- 2. Using User-Captured Fronto-Planar Image for Validation ---")
        if self.captured_val_path is None or self.captured_val_corners is None:
            print("❌ FAILED: No fronto-planar validation image was captured. "
                  "Click VALIDATE, position the checkerboard fronto-planar, then click CAPTURE.")
            return
        if self.z_actual is None:
            print("❌ FAILED: Zactual (actual measured depth) was not provided.")
            return

        best_path = self.captured_val_path
        best_corners = self.captured_val_corners
        print(f"✅ Using captured validation image: {best_path}")
        print(f"   Zactual (user-entered) = {self.z_actual:.2f} mm")

        print("\n--- 3. Checking Angles on Best Undistorted Image ---")
        angles_passed = True
        max_angle_deviation_found = 0.0
        angle_deviations = []          # every square's worst-corner deviation
        worst_square_radius = 0.0      # how far off-axis the worst square sat
        best_gray = cv2.imread(best_path, cv2.IMREAD_GRAYSCALE)

        if self.config["DISTORTION_MODEL"].lower() == "fisheye":
            pts_reshaped = best_corners.reshape(-1, 1, 2)
            undistorted_corners = cv2.fisheye.undistortPoints(pts_reshaped, self.K, self.dist, P=self.K)
            if self.config["VISUALIZE_VALIDATION"]:
                undistorted_img = cv2.fisheye.undistortImage(best_gray, self.K, self.dist, Knew=self.K)
        else:
            # Covers both "pinhole" and "pinhole_rational" — cv2.undistortPoints /
            # cv2.undistort read the distortion model from self.dist's shape.
            undistorted_corners = cv2.undistortPoints(best_corners, self.K, self.dist, P=self.K)
            if self.config["VISUALIZE_VALIDATION"]:
                undistorted_img = cv2.undistort(best_gray, self.K, self.dist, None, self.K)

        grid = undistorted_corners.reshape(self.board_size[1], self.board_size[0], 2)

        squares = []
        # On an ArUco / AprilTag board the point grid alternates marker and
        # gap: only the cells starting on even rows and columns are markers.
        # The thin gap cells are real rectangles too, but too narrow to
        # measure an angle on.
        markers_only = (targets.marker_board_active()
                        and targets.active().kind in (targets.ARUCO, targets.APRILTAG))
        for r in range(self.board_size[1] - 1):
            for c in range(self.board_size[0] - 1):
                if markers_only and (r % 2 or c % 2):
                    continue
                pt_tl = grid[r, c]
                pt_tr = grid[r, c + 1]
                pt_br = grid[r + 1, c + 1]
                pt_bl = grid[r + 1, c]

                center_x = (pt_tl[0] + pt_tr[0] + pt_br[0] + pt_bl[0]) / 4.0
                center_y = (pt_tl[1] + pt_tr[1] + pt_br[1] + pt_bl[1]) / 4.0

                dist_to_center = math.hypot(center_x - theo_cx, center_y - theo_cy)
                squares.append({'pts': [pt_tl, pt_tr, pt_br, pt_bl], 'dist': dist_to_center})

        squares.sort(key=lambda x: x['dist'])

        if self.config["VISUALIZE_VALIDATION"]:
            display_img = cv2.cvtColor(undistorted_img, cv2.COLOR_GRAY2BGR)

        total_squares = len(squares)

        for s_idx, sq in enumerate(squares):
            pts = sq['pts']
            a1 = calculate_angle(pts[3], pts[0], pts[1])
            a2 = calculate_angle(pts[0], pts[1], pts[2])
            a3 = calculate_angle(pts[1], pts[2], pts[3])
            a4 = calculate_angle(pts[2], pts[3], pts[0])

            angles = [a1, a2, a3, a4]
            max_deviation = max([abs(a - 90.0) for a in angles])

            if max_deviation > tol_angle:
                angles_passed = False
            
            angle_deviations.append(max_deviation)
            if max_deviation > max_angle_deviation_found:
                max_angle_deviation_found = max_deviation
                worst_square_radius = sq['dist']

            if self.config["VISUALIZE_VALIDATION"]:
                ratio = s_idx / max(1, total_squares - 1)
                color = (int(255 * ratio), int(50 + 100 * (1 - abs(0.5 - ratio) * 2)), int(255 * (1 - ratio)))
                poly_pts = np.array(pts, dtype=np.int32).reshape((-1, 1, 2))
                cv2.polylines(display_img, [poly_pts], isClosed=True, color=color, thickness=2)

        if self.config["VISUALIZE_VALIDATION"]:
            bridge.named_window("Validation Undistorted (Best Fronto-Planar)", cv2.WINDOW_NORMAL)
            _noop_fit_window("Validation Undistorted (Best Fronto-Planar)",
                                 display_img.shape[1], display_img.shape[0], screen_fraction=0.8)
            bridge.imshow("Validation Undistorted (Best Fronto-Planar)", display_img)
            bridge.wait_key(2000)
            bridge.destroy_window("Validation Undistorted (Best Fronto-Planar)")

        # --- report the angle check -------------------------------------------
        # Previously this section computed the deviations and said nothing
        # unless the whole validation failed, so a passing run printed an
        # empty header. Always show the numbers: a rectified checkerboard
        # square must have 90 deg corners, and HOW square they are - plus
        # where the worst one sat - is the most direct read on whether the
        # distortion model actually straightened the image.
        if angle_deviations:
            devs = np.asarray(angle_deviations, dtype=np.float64)
            r_frac = worst_square_radius / max(1.0, math.hypot(theo_cx, theo_cy))
            print(f"  Squares checked : {len(devs)} (rectified, sorted centre -> edge)")
            print(f"  Corner angle deviation from 90 deg: "
                  f"median {np.median(devs):.2f} deg  "
                  f"mean {devs.mean():.2f} deg  "
                  f"max {max_angle_deviation_found:.2f} deg")
            print(f"  Worst square sat {worst_square_radius:.0f} px off-axis "
                  f"({100.0 * r_frac:.0f}% of the way to the image corner)")
            print(f"  Tolerance {tol_angle:.2f} deg  ->  "
                  f"{'PASS' if angles_passed else 'FAIL'}")
            if angles_passed and r_frac < 0.6:
                print("  [i] The worst square is still well inside the frame; this check "
                      "says little about the periphery. Capture the validation board "
                      "closer so its squares reach the image corners.")
        else:
            print("  [!] No squares to check - the validation image gave no usable grid.")

        print("\n--- 3b. Estimating Depth via PnP (Zestimated) ---")
        self.z_estimated = None
        self.scale_factor = None

        # undistorted_corners were mapped back into K's pixel space via
        # P=self.K above, so solvePnP can treat them as an ideal pinhole
        # projection (zero distortion) with the same K.
        obj_pts_pnp = self.objp.reshape(-1, 1, 3).astype(np.float64)
        img_pts_pnp = undistorted_corners.reshape(-1, 1, 2).astype(np.float64)
        zero_dist = np.zeros((5, 1), dtype=np.float64)

        pnp_ok, rvec, tvec = cv2.solvePnP(
            obj_pts_pnp, img_pts_pnp, self.K, zero_dist, flags=cv2.SOLVEPNP_ITERATIVE
        )

        if pnp_ok:
            R_val, _ = cv2.Rodrigues(rvec)
            centre_obj = self.objp.mean(axis=0).astype(np.float64)
            centre_cam = (R_val @ centre_obj) + tvec.ravel()

            # Depth to the board CENTRE, not the origin corner. On a large
            # board the two are far apart - for an 11x11 grid of 80 mm squares
            # the origin corner is ~566 mm from the centre - so if the ruler
            # measurement was taken to the middle of the board (the natural
            # thing to do), comparing it against the corner's depth produces a
            # scale factor that is badly wrong in either direction.
            z_centre = float(centre_cam[2])
            z_corner = float(tvec[2, 0])
            self.z_estimated = z_centre

            # Is the board actually fronto-planar? The whole check assumes it is.
            n_val = R_val[:, 2]
            if n_val[2] < 0:
                n_val = -n_val
            tilt = math.degrees(math.acos(float(np.clip(n_val[2], -1.0, 1.0))))

            print(f"  Zactual    : {self.z_actual:.2f} mm  (user-entered)")
            print(f"  Zestimated : {z_centre:.2f} mm  (PnP, board CENTRE)")
            print(f"               {z_corner:.2f} mm  (PnP, board origin corner - "
                  f"differs by {abs(z_centre - z_corner):.0f} mm)")
            print(f"  Board tilt in the validation image: {tilt:.1f} deg from fronto-planar")
            if tilt > 10.0:
                print(f"  [!] That is not fronto-planar. The orthogonality and depth checks "
                      f"both assume the board is square-on to the camera; retake the "
                      f"validation shot with the board flat to the lens.")
            if abs(z_centre - z_corner) > 0.05 * max(1.0, abs(z_centre)):
                print(f"  [i] Measure Zactual to the CENTRE of the board. Corner and centre "
                      f"differ by {abs(z_centre - z_corner):.0f} mm here, which alone would "
                      f"move the scale factor by {abs(z_centre - z_corner) / max(1.0, abs(z_centre)) * 100:.0f}%.")

            if abs(self.z_estimated) > 1e-6:
                self.scale_factor = self.z_actual / self.z_estimated
                print(f"  Scale Factor (Zactual / Zestimated): {self.scale_factor:.6f}")
            else:
                print("  [!] Zestimated is ~0 - scale factor could not be computed.")
        else:
            print("  [!] solvePnP failed - Zestimated/scale factor could not be computed.")

        print("\n--- 4. Final Decision ---")
        
        failed_reasons = []
        if self.final_rms > 0.5:
            failed_reasons.append(f"Reprojection error ({self.final_rms:.4f} px) exceeded 0.5 px. Calibration has failed.")
        if fov_checked:
            extrapolating = extent is not None and extent["worst_frac"] > 0.04
            if hfov_diff > tol_focal:
                failed_reasons.append(
                    f"horizontal FOV: calibration describes {got_h:.1f} deg but you entered "
                    f"{self.hfov:g} deg ({hfov_diff:.1f}% off, tolerance {tol_focal}%)")
            if vfov_diff > tol_focal:
                failed_reasons.append(
                    f"vertical FOV: calibration describes {got_v:.1f} deg but you entered "
                    f"{self.vfov:g} deg ({vfov_diff:.1f}% off, tolerance {tol_focal}%)")
            if (hfov_diff > tol_focal or vfov_diff > tol_focal) and extrapolating:
                failed_reasons.append(
                    f"MOST LIKELY CAUSE: the board never reached the image edges "
                    f"(nearest approach: left {extent['left_px']:.0f}px, right "
                    f"{extent['right_px']:.0f}px, top {extent['top_px']:.0f}px, bottom "
                    f"{extent['bottom_px']:.0f}px). FOV is measured at the border, so the "
                    f"distortion model is extrapolating there and can fan out wildly while "
                    f"still fitting your corners to a fraction of a pixel. Recapture with the "
                    f"board pushed right into all four edges and corners")
            elif (hfov_diff > tol_focal or vfov_diff > tol_focal):
                failed_reasons.append(
                    "Coverage does reach the edges, so this is a genuine mismatch: either the "
                    "Lens FOV entered is wrong for this resolution (a reduced-resolution mode "
                    "usually crops vertically), or the distortion model is a poor fit")
            if (hfov_diff > tol_focal or vfov_diff > tol_focal) and model_key == "fisheye":
                failed_reasons.append(
                    "TRY 'pinhole_rational' INSTEAD. The fisheye (Kannala-Brandt) model fits "
                    "r = f*theta_d and cannot represent a rectilinear lens across a wide field "
                    "with only 4 coefficients: it recovers the right focal length but bends the "
                    "edge rays too far outward, reporting a much wider FOV than the lens has. "
                    "If your lens is specified with a normal geometric FOV (most lenses up to "
                    "~120 deg are), the pinhole models describe it far better")
        else:
            if fx_diff > tol_focal:
                failed_reasons.append(f"fx deviation ({fx_diff:.2f}%) exceeded {tol_focal}% tolerance")
            if fy_diff > tol_focal:
                failed_reasons.append(f"fy deviation ({fy_diff:.2f}%) exceeded {tol_focal}% tolerance")
        if cx_diff > tol_center:
            failed_reasons.append(f"cx deviation ({cx_diff:.2f} px) exceeded {tol_center} px tolerance")
        if cy_diff > tol_center:
            failed_reasons.append(f"cy deviation ({cy_diff:.2f} px) exceeded {tol_center} px tolerance")
        if not angles_passed:
            failed_reasons.append(f"Angle deviation ({max_angle_deviation_found:.2f} deg) exceeded {tol_angle} deg tolerance")
            failed_reasons.append("distortion is high, improve the coverage or change the camera model")

        if intrinsics_passed and angles_passed and self.final_rms <= 0.5:
            # ONLY ONE YAML IS SAVED NOW
            param_file = os.path.join(self.output_dir, CALIBRATION_FILENAME)
            save_camera_xml(
                param_file, self.K, self.dist, self.config["DISTORTION_MODEL"],
                size=(img_width, img_height), rms=self.final_rms,
                num_frames=len(self.inlier_paths),
                hfov=self.hfov, vfov=self.vfov,
                # Depth scale correction from the fronto-planar capture.
                z_actual=self.z_actual, z_estimated=self.z_estimated,
                scale=self.scale_factor)
            print(f"✅ SUCCESS: Verified parameters saved to '{param_file}'.")
        else:
            print("❌ FAILED: Parameters did not pass tolerances. Please Recalibrate.")
            print("Specific failures:")
            for reason in failed_reasons:
                print(f"  - {reason}")


def handle_mouse_click(event, x, y, flags, param):
    collector = param
    if event != cv2.EVENT_LBUTTONDOWN:
        return

    # The focus gate owns the screen while it is up, so its buttons are
    # checked first and nothing else can fire underneath them.
    if collector.focus_gate_active:
        for rect, flag in ((collector.gate_measure_rect, "gate_measure_requested"),
                           (collector.gate_proceed_rect, "gate_proceed_requested"),
                           (collector.gate_back_rect, "gate_back_requested")):
            if not rect:
                continue
            bx, by, bw, bh = rect
            if bx <= x <= bx + bw and by <= y <= by + bh:
                setattr(collector, flag, True)
        return

    # FOCUS, available in the collection view whether or not a calibration
    # has been run. Only arms a flag: the measurement needs the next
    # unannotated frame, which only the capture loop can hand it.
    if (not collector.validation_capture_mode) and collector.focus_button_rect:
        fx, fy, fw, fh = collector.focus_button_rect
        if fx <= x <= fx + fw and fy <= y <= fy + fh:
            collector.focus_requested = True

    if collector.is_ready and collector.button_rect and not collector.calibration_done:
        bx, by, bw, bh = collector.button_rect
        if bx <= x <= bx + bw and by <= y <= by + bh:
            collector.calibrate_requested = True

    # VALIDATE now just switches into the live fronto-planar capture view
    if (collector.calibration_done and not collector.validation_capture_mode
            and collector.val_button_rect):
        vx, vy, vw, vh = collector.val_button_rect
        if vx <= x <= vx + vw and vy <= y <= vy + vh:
            collector.validation_capture_mode = True

    # CAPTURE button, shown only while in validation_capture_mode
    if (collector.validation_capture_mode and collector.live_val_ret
            and collector.capture_button_rect):
        cx, cy, cw, ch = collector.capture_button_rect
        if cx <= x <= cx + cw and cy <= y <= cy + ch:
            collector.capture_requested = True


def main():
    """
    Run calibration sessions until the operator asks to stop.

    output/ is still wiped at the start of each session, exactly as before, so
    it always describes the run in progress. What is worth keeping is copied
    into sessions/ when the run ends, so a new session never destroys an old
    one's frames or calibration.
    """
    from setup_forms import run_gui as _web_run_gui

    output_directory = os.path.join(data_dir(), "output")

    while True:
        config = _web_run_gui()
        if not config:
            print("Configuration closed. Exiting.")
            return

        session_name = config.get("SESSION_NAME", "")
        # The board this session detects. Stream mode needs none.
        targets.set_active(targets.from_config(config)
                           if config.get("APP_MODE") != "stream" else None)
        if targets.marker_board_active():
            print(f"[board] {targets.active().describe()} - "
                  f"{targets.active().n_points} points per view")
        clear_output_directory(output_directory)
        os.makedirs(raw_dir(output_directory), exist_ok=True)
        os.makedirs(inlier_dir(output_directory), exist_ok=True)

        if _logs_results(config):
            import datetime
            w, h = config.get("IMAGE_RESOLUTION", (0, 0))
            cols, rows = config.get("PATTERN_SIZE", (0, 0))
            _session_log(output_directory, "SESSION START",
                         f"{datetime.datetime.now():%Y-%m-%d %H:%M}",
                         [("camera", config.get("DEVICE_PATH")),
                          ("resolution", f"{w}x{h}"),
                          ("board", f"{cols}x{rows} inner corners, "
                                    f"{config.get('SQUARE_SIZE', 0):g} mm squares"),
                          ("model", config.get("DISTORTION_MODEL"))])

        plan_text = (config.get("PLAN_TEXT") or "").strip()
        if plan_text:
            # After clear_output_directory, or it would be wiped seconds later.
            try:
                with open(os.path.join(output_directory, PLAN_FILENAME),
                          "w", encoding="utf-8") as _f:
                    _f.write(plan_text + "\n")
                print(f"[plan] {PLAN_FILENAME} written; it is archived with "
                      f"the session")
            except OSError as e:
                print(f"[!] Could not write {PLAN_FILENAME}: {e}")

        try:
            if config.get("APP_MODE") == "stream":
                main_stream(config, output_directory)
            elif config.get("CAPTURE_MODE") == "upload":
                main_upload(config, output_directory)
            else:
                main_live(config, output_directory)
        except Exception as e:
            # A failed session must not take the tool down with it - the
            # operator should land back on Home and be able to try again.
            print(f"\n\u274c Session ended with an error: {e}")

        # Streaming produces nothing worth keeping, so it is not archived.
        if config.get("APP_MODE") != "stream":
            try:
                archive_session(output_directory, session_name)
            except Exception as e:
                print(f"[!] Could not archive the session: {e}")

        if not _await_home():
            print("[i] Closing the tool.")
            return
        bridge.publish_result(None)          # clear the panel for the new session


def main_stream(config, output_directory):
    """
    Live side-by-side view: the raw camera image next to the same frame
    undistorted with a saved calibration. The fastest honest way to tell
    whether a calibration is actually usable - straight edges in the world
    should be straight on the right-hand pane.
    """
    device_path = config["DEVICE_PATH"]
    res_w, res_h = config["IMAGE_RESOLUTION"]
    chosen_format = config["PIXEL_FORMAT"]
    params = config["CAMERA_PARAMS"]

    K, warn = scale_intrinsics(params["K"], params["size"] or (res_w, res_h), (res_w, res_h))
    if warn:
        print(f"[!] {warn}")

    model = config.get("DISTORTION_MODEL", params["model"]).lower()
    if model != params["model"]:
        print(f"[!] The YAML was produced with the '{params['model']}' model but "
              f"'{model}' was selected. Using '{model}' with these coefficients will be "
              f"wrong unless you know exactly why you are doing it.")

    print(f"\n[▶] Streaming {device_path} at {res_w}x{res_h}")
    print(f"    Calibration : {params['path']}")
    print(f"    Model       : {model}   coefficients: {np.asarray(params['dist']).ravel()}")
    if params.get("rms") is not None:
        print(f"    Saved RMS   : {params['rms']:.4f} px")
    print("    Keys: [q] quit   [s] snapshot   [g] grid   [-] / [+] zoom   [0] reset zoom")
    print(f"    Undistorting with K_new = K (fx={K[0, 0]:.1f}, fy={K[1, 1]:.1f}), so both "
          f"panes are at the same scale.")

    zoom = 1.0
    m1, m2, new_K = build_undistort_maps(K, params["dist"], model, (res_w, res_h), zoom)
    show_grid = False

    window_name = "Camera Streamer - Distorted | Corrected"
    bridge.named_window(window_name)
    _noop_fit_window(window_name, res_w * 2, res_h, screen_fraction=0.92)

    snap_dir = os.path.join(output_directory, "snapshots")
    os.makedirs(snap_dir, exist_ok=True)
    fps, last_t, n_snap = 0.0, time.time(), 0

    try:
        with Camera(device_path, res_w, res_h, pixelformat=chosen_format) as cam:
            cam.start()
            while True:
                try:
                    frame = cam.read_frame()
                except TimeoutError as e:
                    print(f"Failed to grab frame: {e}.")
                    break
                except RuntimeError as e:
                    print(f"[!] {e}")
                    continue

                corrected = cv2.remap(frame, m1, m2, interpolation=cv2.INTER_LINEAR,
                                      borderMode=cv2.BORDER_CONSTANT)

                now = time.time()
                dt = now - last_t
                last_t = now
                if dt > 0:
                    fps = 0.9 * fps + 0.1 * (1.0 / dt) if fps else 1.0 / dt

                left, right = frame.copy(), corrected.copy()
                if show_grid:
                    _draw_ref_grid(left); _draw_ref_grid(right)
                _label_bar(left, f"DISTORTED (raw)   fx={K[0, 0]:.1f} fy={K[1, 1]:.1f}",
                           (120, 200, 255))
                _label_bar(right, f"UNDISTORTED - {model}   zoom {zoom:.2f}x   "
                                  f"fx={new_K[0, 0]:.1f} fy={new_K[1, 1]:.1f}",
                           (120, 255, 160))
                view = np.hstack([left, right])
                cv2.line(view, (res_w, 0), (res_w, res_h), (255, 255, 255), 2)

                cv2.putText(view, f"{fps:4.1f} fps", (view.shape[1] - int(140), 28),
                            cv2.FONT_HERSHEY_SIMPLEX, 0.7, (255, 255, 255), 2, cv2.LINE_AA)
                bridge.imshow(window_name, view)

                key = bridge.wait_key(1) & 0xFF
                if key == ord('q'):
                    break
                elif key == ord('g'):
                    show_grid = not show_grid
                elif key in (ord('-'), ord('_'), ord('='), ord('+'), ord('0')):
                    if key == ord('0'):
                        zoom = 1.0
                    else:
                        step = 1.1 if key in (ord('='), ord('+')) else 1 / 1.1
                        zoom = float(np.clip(zoom * step, 0.2, 5.0))
                    m1, m2, new_K = build_undistort_maps(K, params["dist"], model,
                                                         (res_w, res_h), zoom)
                    print(f"    zoom = {zoom:.2f}x  ->  fx={new_K[0, 0]:.1f}, fy={new_K[1, 1]:.1f}")
                elif key == ord('s'):
                    a = os.path.join(snap_dir, f"snap_{n_snap:03d}_distorted.png")
                    b = os.path.join(snap_dir, f"snap_{n_snap:03d}_corrected.png")
                    cv2.imwrite(a, frame); cv2.imwrite(b, corrected)
                    print(f"    saved {os.path.basename(a)} and {os.path.basename(b)}")
                    n_snap += 1
    finally:
        bridge.destroy_all_windows()


def main_upload(config, output_directory):
    """Offline calibration from a folder of pre-captured images."""
    image_folder = config["IMAGE_FOLDER"]
    board_size = config["PATTERN_SIZE"]
    square_size = config["SQUARE_SIZE"]

    # Collect all image files
    supported_exts = (".png", ".jpg", ".jpeg", ".bmp", ".tif", ".tiff")
    image_files = sorted([
        os.path.join(image_folder, f)
        for f in os.listdir(image_folder)
        if f.lower().endswith(supported_exts)
    ])

    if not image_files:
        print(f"❌ No images found in '{image_folder}'.")
        return

    print(f"\n[📁] Found {len(image_files)} images in '{image_folder}'.")
    print(f"     Pattern: {board_size[0]}×{board_size[1]}, Square: {square_size} mm")
    print(f"     Model: {config['DISTORTION_MODEL']}\n")

    # Build object points template
    objp = board_objp(board_size, square_size)

    objpoints = []
    imgpoints = []
    valid_paths = []
    failed = 0
    image_size = None

    for img_path in image_files:
        gray = cv2.imread(img_path, cv2.IMREAD_GRAYSCALE)
        if gray is None:
            print(f"  [!] Could not read: {os.path.basename(img_path)}")
            failed += 1
            continue

        ret, corners, method = detect_checkerboard(gray, board_size, thorough=True)
        if not ret:
            print(f"  [!] {os.path.basename(img_path)}: {method}")
            failed += 1
            continue

        raw_copy = os.path.join(raw_dir(output_directory), f"raw_{len(valid_paths):04d}.png")
        try:
            if os.path.abspath(img_path) != os.path.abspath(raw_copy):
                shutil.copy2(img_path, raw_copy)
        except Exception as e:
            print(f"  [!] Could not copy {os.path.basename(img_path)} into raw/: {e}")

        if image_size is None:
            image_size = (gray.shape[1], gray.shape[0])
        elif (gray.shape[1], gray.shape[0]) != image_size:
            print(f"  [!] {os.path.basename(img_path)}: size {gray.shape[1]}x{gray.shape[0]} "
                  f"differs from {image_size[0]}x{image_size[1]} - skipped")
            failed += 1
            continue

        objpoints.append(objp)
        imgpoints.append(corners)
        # Keep the original path; only final inliers get copied to output/
        valid_paths.append(img_path)

        print(f"  ✅ {os.path.basename(img_path)}  ({method})")

    print(f"\n  Corner detection: {len(valid_paths)} succeeded, {failed} failed.")
    if len(valid_paths) < 4:
        print("❌ Need at least 4 images with detected corners. Aborting.")
        return

    # Create a collector with pre-loaded data and run calibration
    collector = CalibrationCollector(config, output_directory)
    collector.image_paths = valid_paths
    collector.imgpoints = imgpoints
    collector.objpoints = objpoints
    collector.image_size = image_size
    ok_fov, fov_msg, _sug = fov_consistency(image_size, config["DISTORTION_MODEL"].lower(),
                                            float(config.get("HFOV", DEFAULT_HFOV)),
                                            float(config.get("VFOV", DEFAULT_VFOV)))
    if not ok_fov:
        print("\n[!] " + fov_msg.replace("\n\n", "\n"))

    collector.view_params = [collector.compute_view_params(c) for c in imgpoints]
    print("\n  Coverage of uploaded set: " +
          "  ".join(f"{k} {100 * min(v, 1.0):.0f}%" for k, v in collector.compute_coverage(collector.view_params).items()))
    collector.is_ready = True

    # Through _safe_calibrate, so folder mode gets the same captured report
    # and results panel as live mode - calling run_calibration_and_save()
    # directly meant the panel never appeared for an upload at all.
    _safe_calibrate(collector, output_directory)

    if not collector.calibration_done:
        print("❌ Calibration failed. Exiting.")
        return

    # --- Validation: ask user for a fronto-planar image + Zactual ---
    print("\n--- Validation ---")
    print("To validate, provide a fronto-planar image and the measured depth (Zactual).")

    init_val_dir = output_directory if (output_directory and os.path.isdir(output_directory)) else os.getcwd()
    val_path = bridge.ask_open_file(
        title="Select fronto-planar validation image",
        initialdir=init_val_dir,
        filetypes=[("Images", "*.png *.jpg *.jpeg *.bmp *.tif *.tiff")]
    )
    if not val_path:
        print("[i] No validation image selected — skipping validation.")
        # Still save params without validation
        param_file = os.path.join(output_directory, CALIBRATION_FILENAME)
        save_camera_xml(param_file, collector.K, collector.dist,
                        config["DISTORTION_MODEL"],
                        size=collector.image_size, rms=collector.final_rms,
                        num_frames=len(collector.inlier_paths),
                        hfov=config.get("HFOV"), vfov=config.get("VFOV"))
        print(f"✅ Parameters saved (unvalidated) to '{param_file}'.")
        return

    z_actual_str = bridge.ask_string("Zactual", "Enter the actual depth (Zactual) in mm:")

    if not z_actual_str:
        print("[i] No Zactual entered — skipping validation.")
        return

    try:
        collector.z_actual = float(z_actual_str)
    except ValueError:
        print("❌ Invalid Zactual value. Skipping validation.")
        return

    # Detect corners in the validation image
    val_gray = cv2.imread(val_path, cv2.IMREAD_GRAYSCALE)
    if val_gray is None:
        print(f"❌ Could not read validation image: {val_path}")
        return

    ret, val_corners, method = detect_checkerboard(val_gray, board_size, thorough=True)
    if not ret:
        print(f"❌ Validation image rejected: {method}.")
        return

    # Save validation image into output dir
    val_dest = os.path.join(output_directory, "validation_frontoplanar.png")
    shutil.copy2(val_path, val_dest)

    collector.captured_val_path = val_dest
    collector.captured_val_corners = val_corners
    print(f"✅ Captured fronto-planar validation image: {val_dest}")
    print(f"   Zactual = {collector.z_actual:.2f} mm (user-entered)")

    _run_validation_reported(collector)


def _board_brief(config, tolerances=None):
    """
    What board this session expects, and the distances it is usable over.

    Derived, never remembered: the planner does not persist anything, and a
    board typed in by hand deserves the same description.
    """
    cols, rows = config["PATTERN_SIZE"]
    sq = float(config["SQUARE_SIZE"])
    w, h = config["IMAGE_RESOLUTION"]
    f = theoretical_focal((w, h), str(config.get("DISTORTION_MODEL", "pinhole")).lower(),
                          float(config.get("HFOV", 70.0)), config.get("VFOV"))

    if (config.get("BOARD_TYPE") or targets.CHECKER) != targets.CHECKER:
        t = targets.from_config(config)
        bw, bh = t.size_mm()
        lines = [f"{t.describe()} -> print it {bw:.0f} x {bh:.0f} mm"]
    else:
        lines = [f"{cols}x{rows} inner corners, {sq:g} mm squares -> print it "
                 f"{(cols + 1) * sq:.0f} x {(rows + 1) * sq:.0f} mm"]
    n = cols * rows
    want = int(config.get("USER_MIN_IMAGES", 0) or 0)
    lines.append(f"{n} corners per view"
                 + (f", {want} views wanted ({n * want} observations)" if want else ""))

    def at(frac):
        """Distance where the printed board covers `frac` of the frame."""
        s_px = math.sqrt(frac * w * h / float((cols + 1) * (rows + 1)))
        return sq * f / s_px

    # A grid cell counts only at 4 corners, and an interval of length L holds
    # floor(L / spacing) of them - so the cell needs two square-spacings in
    # each direction, which is what stops the board being brought too CLOSE.
    gc = int((tolerances or {}).get("grid_cols", 0) or config.get("GRID_COLS", 4))
    gr = int((tolerances or {}).get("grid_rows", 0) or config.get("GRID_ROWS", 3))
    near = sq * f / (min(w / float(gc), h / float(gr)) / 2.0)

    lines.append(f"holds 4 corners per {gc}x{gr} grid cell beyond {near / 1000:.2f} m; "
                 f"fills 8% of the frame at {at(0.08) / 1000:.2f} m and the focus "
                 f"check's 4% floor at {at(0.04) / 1000:.2f} m")
    return lines


def main_live(config, output_directory):
    """Original live-capture calibration pipeline."""
    device_path = config["DEVICE_PATH"]
    res_w, res_h = config["IMAGE_RESOLUTION"]
    chosen_format = config["PIXEL_FORMAT"]

    collector = CalibrationCollector(config, output_directory)
    collector.start_workers()

    for _line in _board_brief(config, getattr(collector, "tolerances", None)):
        print(f"[board] {_line}")


    window_name = "Calibration Collector"
    bridge.named_window(window_name)
    _noop_fit_window(window_name, res_w, res_h)
    bridge.set_mouse_callback(window_name, handle_mouse_click, collector)

    try:
        _live_loop(collector, window_name, device_path, res_w, res_h, chosen_format, output_directory)
    finally:
        collector.stop_workers()
        bridge.destroy_all_windows()


def _run_validation_reported(collector):
    """run_validation(), with its printed report captured for the UI panel."""
    bridge.begin_capture()
    try:
        collector.run_validation()
    finally:
        try:
            _report_result(collector,
                           collector.result_payload("validation", bridge.end_capture()))
        except Exception:
            pass

def _safe_calibrate(collector, output_directory):
    """
    Run calibration without letting a solver failure kill the session. The
    captured images and corners stay in memory and on disk, so the user can
    change the distortion model, collect more views, and try again.

    The printed report is captured and published alongside the numbers, so the
    results panel shows the tool's own verdict and suggestions rather than a
    second opinion recomputed in the UI.
    """
    bridge.begin_capture()
    try:
        collector.run_calibration_and_save(output_directory)
    except Exception as e:
        print(f"\n\u274c Calibration failed: {e}")
        print("   Your captured images and corners are kept \u2014 you can keep "
              "collecting views and press CALIB again, or re-run in Upload mode "
              f"against '{output_directory}' with a different Distortion Model.")
    finally:
        try:
            _report_result(collector,
                           collector.result_payload("calibration", bridge.end_capture()))
        except Exception:
            pass


def _focus_config(collector):
    """FocusConfig from the operator's settings, falling back to the defaults."""
    import focus_estimator as fe
    return fe.FocusConfig(
        sigma_sharp=collector.tolerances.get("focus_sigma_sharp", 0.60),
        sigma_soft=collector.tolerances.get("focus_sigma_soft", 2.00),
    )


def _hold_frame(window_name, img, seconds=8.0):
    """
    Keep one still image on the canvas instead of letting the next live frame
    wipe it a few milliseconds later. Any key dismisses it early.

    wait_key is what pumps queued mouse events on this thread, so this stays
    responsive rather than blocking the UI for the whole hold.
    """
    t_end = time.time() + max(0.5, float(seconds))
    while time.time() < t_end:
        bridge.imshow(window_name, img)
        if (bridge.wait_key(50) & 0xFF) != 255:
            break


FOCUS_ATTEMPTS = 6          # frames to try before giving up on a detection


def _focus_detect(collector, gray, allow_stale=True):
    """
    Find the board for a focus measurement, cheapest workable pass first.

    Returns (ok, corners, method, stale). `stale` means the corners came from
    an earlier frame rather than this one.
    """
    bs = collector.board_size

    # 1. Full resolution, plain. Fast, and the most accurate when it works.
    ok, corners, method = detect_checkerboard(gray, bs, thorough=False)
    if ok:
        return True, corners, method, False

    # 2. The preview's own cascade: SB on a half-resolution copy. Halving the
    #    resolution halves the blur in pixel terms and averages out noise, so
    #    this finds boards the full-resolution pass misses - which is exactly
    #    the case where the overlay is on screen and FOCUS says "not found".
    #    Corners still come back refined at full resolution.
    ok, corners, m2 = detect_live(gray, bs, half_res=True, board_recently_seen=False)
    if ok:
        return True, corners, f"{m2} (half-res)", False

    # 3. EXHAUSTIVE|ACCURACY. Slow at full sensor resolution, so it runs as a
    #    last resort rather than on every press.
    ok, corners, m3 = detect_checkerboard(gray, bs, thorough=True)
    if ok:
        return True, corners, f"{m3} (exhaustive)", False

    # 4. The live detector is tracking a board right now. If it has barely
    #    moved, those corners describe these pixels well enough to measure.
    #    A lattice that no longer lines up produces a large fitted edge offset
    #    per edge, and estimate_focus() rejects those, so this degrades into
    #    discarded edges rather than a wrong number.
    if (allow_stale and collector.last_ret and collector.last_corners is not None
            and collector.last_motion <= collector.tolerances["max_motion_px"]):
        return True, collector.last_corners, "live detector (previous frame)", True

    return False, None, method, False


def run_focus_estimate(collector, raw_bgr, window_name, output_dir, grab=None):
    """
    One focus measurement, from the next frame that yields a board.

    `raw_bgr` must be the camera's own frame, copied BEFORE process_frame()
    drew corners and panels on it. Overlay graphics are hard edges with no
    lens blur at all, and would read as a perfectly sharp lens.

    `grab` is the camera's read_frame. A single shot is too fragile: at the
    frame rates this runs at, the frame after the button press can be 200 ms
    after the one the operator was looking at, which is plenty for a handheld
    board to drift or smear - so a board that was being tracked perfectly well
    comes back "not detected". Given a grabber, this tries up to
    FOCUS_ATTEMPTS frames and measures the first that detects.
    """
    bridge.begin_capture()
    try:
        try:
            import focus_estimator as fe
        except Exception as e:
            print(f"\n[!] Focus estimator not available: {e}")
            print("    focus_estimator.py must sit beside calibration_tool.py "
                  "(and be COPYed into the image).")
            return

        cfg = _focus_config(collector)
        n = FOCUS_ATTEMPTS if grab is not None else 1
        ok = False
        for i in range(n):
            gray = (cv2.cvtColor(raw_bgr, cv2.COLOR_BGR2GRAY)
                    if raw_bgr.ndim == 3 else raw_bgr)
            # Stale corners are a last resort, not a shortcut past a frame that
            # would have detected on its own two grabs later.
            ok, corners, method, stale = _focus_detect(
                collector, gray, allow_stale=(i == n - 1))
            if ok:
                if i:
                    print(f"[focus] board found on frame {i + 1} of {n}")
                break
            if i == n - 1:
                break
            # Say what is happening - this can take a second at low frame rates.
            try:
                busy = raw_bgr.copy()
                hh, ww = busy.shape[:2]
                s = max(1.0, ww / 1280.0)
                cv2.putText(busy, f"FOCUS: looking for the board  {i + 1}/{n}",
                            (int(20 * s), int(44 * s)), cv2.FONT_HERSHEY_SIMPLEX,
                            0.8 * s, (255, 255, 255), max(2, int(2 * s)), cv2.LINE_AA)
                bridge.imshow(window_name, busy)
                bridge.wait_key(1)
            except Exception:
                pass
            try:
                raw_bgr = grab()
            except Exception as e:
                print(f"[!] Focus: could not grab another frame ({e})")
                break

        if not ok:
            res = fe.FocusResult()
            res.image_size = (gray.shape[1], gray.shape[0])
            res.warnings.append(
                f"checkerboard not detected ({method}) - {n} frame(s) were "
                "tried with every detector, including the one the live "
                "preview uses")
            res.warnings.append(
                "the frame has been saved as focus_failed_frame.png so you can "
                "see what the measurement actually got")
            print("\n[!] Focus: checkerboard not detected in the captured frame.")
            try:
                fail_path = os.path.join(output_dir, "focus_failed_frame.png")
                cv2.imwrite(fail_path, raw_bgr,
                            [cv2.IMWRITE_PNG_COMPRESSION, PNG_COMPRESSION_LEVEL])
                print(f"[focus] frame saved to {os.path.basename(fail_path)}")
            except Exception as e:
                print(f"[!] Could not save the failed frame: {e}")
        else:
            print(f"\n[focus] board found by: {method}")
            res = focus_on(gray, corners, collector.board_size, cfg)
            if stale:
                res.warnings.insert(0,
                    "this frame's own detection failed, so the corners come "
                    "from the live detector's previous frame - the board had "
                    f"moved under {collector.last_motion:.1f} px, and any edge "
                    "that no longer lines up has been discarded rather than "
                    "measured")

        lines = fe.report_lines(res, cfg)
        for ln in lines:
            print(ln)

        overlay = fe.draw_focus_overlay(raw_bgr, res, cfg)
        img_path = os.path.join(output_dir, "focus_report.png")
        try:
            cv2.imwrite(img_path, overlay, [cv2.IMWRITE_PNG_COMPRESSION, PNG_COMPRESSION_LEVEL])
            print(f"\n[focus] annotated frame saved to {os.path.basename(img_path)}")
        except Exception as e:
            print(f"[!] Could not save the focus overlay: {e}")
            img_path = None

        try:
            _report_result(collector, fe.payload(res, lines, cfg,
                                                 os.path.basename(img_path) if img_path else None))
        except Exception:
            pass

        _hold_frame(window_name, overlay, seconds=8.0)
    finally:
        # end_capture() must run whatever happened, or the next calibration
        # report would inherit this run's captured stdout.
        try:
            bridge.end_capture()
        except Exception:
            pass


# Board must fill this much of the frame to count. Lives in focus_estimator
# now, next to gate_check() which applies it; mirrored here for existing users.
from focus_estimator import MIN_GATE_COVER


def _gate_distance(config):
    """
    Where to hold the board for the focus check, and the coverage that implies.

    (target_mm, near_mm, far_mm, min_cover), or None when the session was
    configured by hand and there is no planned band to use. near..far is the
    range where the gate's coverage test PASSES - not the whole planned
    calibration band, which reaches further than the gate allows.

    The instruction is a distance because that is what an operator can act
    on; the enforcement is coverage because coverage needs no pose. Distance
    from solvePnP runs through an approximate K and, for an off-axis board,
    reports the distance to the board centre rather than the perpendicular
    depth - fine to aim with, not something to refuse a measurement over.
    """
    cols, rows = config["PATTERN_SIZE"]
    sq = float(config["SQUARE_SIZE"])
    w, h = config["IMAGE_RESOLUTION"]
    f = theoretical_focal((w, h), str(config.get("DISTORTION_MODEL", "pinhole")).lower(),
                          float(config.get("HFOV", 70.0)), config.get("VFOV"))
    # What the gate MEASURES is the box around the detected inner corners
    # (focus_estimator.board_cover): (cols-1) x (rows-1) squares. cover = k / d^2.
    inner_k = ((cols - 1) * sq * f) * ((rows - 1) * sq * f) / float(w * h)

    focus_d = float(config.get("FOCUS_DISTANCE_MM") or 0.0)
    if focus_d > 0.0:
        # The focus tool checks the lens at ONE distance, with a board sized
        # for it (focus_tool.board_for). Hold within 10% of it; the far end
        # also stops where the coverage test would start failing.
        min_cover = float(config.get("FOCUS_MIN_COVER") or MIN_GATE_COVER)
        far_pass = min(1.1 * focus_d, math.sqrt(inner_k / min_cover) * 0.95)
        near_pass = min(0.9 * focus_d, 0.9 * far_pass)
        return focus_d, near_pass, far_pass, min_cover

    near = float(config.get("BAND_NEAR_MM") or 0.0)
    far = float(config.get("BAND_FAR_MM") or 0.0)
    if near <= 0.0 or far <= near:
        return None

    def cover(d):
        s = sq * f / d
        return ((cols + 1) * s) * ((rows + 1) * s) / float(w * h)

    # The pass criterion: the cover the printed board has at the planned far
    # end, a hair under so that edge would count.
    min_cover = cover(far) * 0.95

    # The criterion is in printed-board terms, but the gate measures inner
    # corners: (cols-1) x (rows-1) squares, not (cols+1) x (rows+1). For a 6x4
    # board that is 15 squares against 35, so at the planned far end the
    # measured cover is under half the criterion, and the band used to send
    # the operator to distances the gate then refused. Find the distance
    # where the measured cover meets the criterion instead.
    # 5% inside it: f is the datasheet's, not the calibrated one, and the
    # live distance comes from an approximate pose.
    far_pass = min(far, math.sqrt(inner_k / min_cover) * 0.95)
    near_pass = min(near, 0.8 * far_pass)
    return math.sqrt(near_pass * far_pass), near_pass, far_pass, min_cover


def _corner_cover(corners, w, h):
    """
    The board's cover exactly as the focus gate measures it: the bounding box
    of the detected inner corners over the frame area.
    """
    pts = np.asarray(corners, dtype=np.float64).reshape(-1, 2)
    bw = pts[:, 0].max() - pts[:, 0].min()
    bh = pts[:, 1].max() - pts[:, 1].min()
    return float(bw * bh / max(w * h, 1))


def _publish_verdict(collector, passed):
    """
    The focus tool's big PASS / FAIL indicator in the window. Only the verdict:
    the numbers and the reason are in session_log.txt.
    """
    if not _focus_tool(collector.config):
        return
    bridge.push_control({"type": "verdict", "passed": bool(passed)})


def _gate_measure(collector, raw_bgr, window_name, output_dir, grab):
    """
    One gate measurement. Stores a small verdict dict on the collector for the
    banner and publishes the full report to the results panel.
    """
    import focus_estimator as fe

    cfg = _focus_config(collector)
    gray = (cv2.cvtColor(raw_bgr, cv2.COLOR_BGR2GRAY)
            if raw_bgr.ndim == 3 else raw_bgr)

    n = FOCUS_ATTEMPTS
    ok = False
    for i in range(n):
        ok, corners, method, stale = _focus_detect(collector, gray,
                                                   allow_stale=(i == n - 1))
        if ok or i == n - 1:
            break
        try:
            raw_bgr = grab()
            gray = (cv2.cvtColor(raw_bgr, cv2.COLOR_BGR2GRAY)
                    if raw_bgr.ndim == 3 else raw_bgr)
        except Exception:
            break

    if not ok:
        collector.focus_gate_result = {
            "measured": False, "passed": False,
            "why": "Checkerboard not found - fill more of the frame and hold still."}
        collector.focus_gate_passed = False
        print("\n[gate] focus check: checkerboard not detected.")
        if _logs_results(collector.config):
            _session_log(output_dir, "FOCUS CHECK", "FAIL",
                         [("reason", "checkerboard not detected")])
        _publish_verdict(collector, False)
        return

    res = focus_on(gray, corners, collector.board_size, cfg)
    lines = fe.report_lines(res, cfg)
    for ln in lines:
        print(ln)
    simple = _logs_results(collector.config)
    if not simple:
        # Simple logs the gate's own verdict below instead: that, not the
        # estimate, is what decides whether capture may start.
        try:
            bridge.publish_result(fe.payload(res, lines, cfg, None))
        except Exception:
            pass

    need = float(collector.focus_gate_need)
    # Cover, usable-edge fraction, sharpening, worse-direction blur, merit.
    _gd = _gate_distance(collector.config)
    passed, why = fe.gate_check(res, need, cfg, min_cover=(_gd[3] if _gd else None))
    passed = bool(passed)

    if not res.ok:
        collector.focus_gate_result = {
            "measured": False, "passed": False, "why": why}
        collector.focus_gate_passed = False
        if simple:
            _session_log(output_dir, "FOCUS CHECK", "FAIL", [("reason", why)], lines)
        _publish_verdict(collector, False)
        return

    collector.focus_gate_result = {
        "measured": True, "passed": passed, "merit": float(res.merit),
        "verdict": res.verdict, "sigma": float(res.sigma_median), "why": why}
    collector.focus_gate_passed = passed

    try:
        path = os.path.join(output_dir, "focus_gate.png")
        cv2.imwrite(path, fe.draw_focus_overlay(raw_bgr, res, cfg),
                    [cv2.IMWRITE_PNG_COMPRESSION, PNG_COMPRESSION_LEVEL])
    except Exception:
        pass

    print(f"\n[gate] focus {'PASSED' if passed else 'FAILED'}: "
          f"merit {res.merit:.0f} (need {need:.0f}), "
          f"sigma {res.sigma_median:.2f} px, "
          f"board covers {100 * res.board_cover:.0f}% of the frame")
    if simple:
        _session_log(output_dir, "FOCUS CHECK", "PASS" if passed else "FAIL",
                     [("merit / 100", f"{res.merit:.0f} (need {need:.0f})"),
                      ("verdict", res.verdict),
                      ("sigma px", f"{res.sigma_median:.2f}"),
                      ("board cover %", f"{100 * res.board_cover:.1f}"),
                      ("reason", None if passed else why)],
                     lines)
    _publish_verdict(collector, passed)


# How many 2 s frame timeouts the focus gate tolerates before it gives
# up. Generous on purpose: the cost of waiting is a few seconds, the
# cost of giving up is a session that looks like it never opened.
GATE_FRAME_RETRIES = 8


def _focus_gate(collector, window_name, cam, output_dir):
    """
    Mandatory focus check. True to start capturing, False to go back.

    Everything a calibration reports is computed from corner positions, and a
    soft lens moves corners - quietly, with a plausible RMS. One button press
    here is cheaper than finding out after the board has been walked around
    for ten minutes.
    """
    if not collector.config.get("FOCUS_GATE", True):
        return True

    collector.focus_gate_need = float(collector.config.get("FOCUS_GATE_MERIT", 60.0))
    collector.focus_gate_active = True
    collector.focus_gate_passed = False
    collector.focus_gate_result = None
    # The focus check is the first screen of a session, and it returns from
    # process_frame() before the usual snapshot is published - so without this
    # the side panel reads "waiting..." while the operator is being asked to
    # hold up a board nothing on screen has named. One snapshot, before the
    # loop; the live loop republishes from then on.
    bridge.publish_state(collector.ui_state())
    _gd = _gate_distance(collector.config)
    if _gd:
        print(f"\n[gate] Focus check: hold the board about {_gd[0]:.0f} mm away "
              f"({_gd[1]:.0f}-{_gd[2]:.0f} mm, where the board fills the "
              f"{100 * _gd[3]:.0f}% of the frame this check needs) and press MEASURE. "
              f"Merit must reach {collector.focus_gate_need:.0f}.")
    else:
        print(f"\n[gate] Focus check required (merit >= "
              f"{collector.focus_gate_need:.0f}). Hold the board up and press MEASURE.")
    # Input queued before this screen existed belongs to the screen it was
    # aimed at. Without this, a keystroke left over from the configuration
    # form arrives as the gate's first input and can end the session before
    # the operator has seen anything.
    dropped = bridge.drain_input()
    if dropped:
        print(f"[gate] Ignored {dropped} keystroke(s)/click(s) left over from "
              f"the previous screen.")

    misses = 0
    try:
        while True:
            try:
                frame = cam.read_frame()
            except TimeoutError as e:
                # The first DQBUF after STREAMON is the slowest of the run:
                # USB bandwidth negotiation and exposure settling both land
                # here, and 1600x1200 YUYV is ~3.8 MB a frame. Give it a few
                # goes before deciding the camera is not going to deliver.
                misses += 1
                if misses >= GATE_FRAME_RETRIES:
                    print(f"[gate] No frames from the camera after {misses} "
                          f"tries: {e} Returning to Home.")
                    return False
                print(f"[gate] Waiting for the first frame "
                      f"({misses}/{GATE_FRAME_RETRIES})...")
                continue
            except RuntimeError as e:
                print(f"[!] {e}")
                continue
            misses = 0

            pending = collector.gate_measure_requested
            raw = frame.copy() if pending else None
            bridge.imshow(window_name, collector.process_frame(frame))

            if pending:
                collector.gate_measure_requested = False
                try:
                    _gate_measure(collector, raw, window_name, output_dir,
                                  cam.read_frame)
                except Exception as e:
                    print(f"[!] Focus check failed to run: {e}")
                    collector.focus_gate_result = {
                        "measured": False, "passed": False, "why": str(e)[:84]}

            if collector.gate_proceed_requested:
                collector.gate_proceed_requested = False
                if collector.focus_gate_passed:
                    print("[gate] Focus check passed - starting capture.")
                    return True

            if collector.gate_back_requested:
                collector.gate_back_requested = False
                print("[gate] Focus check abandoned - returning.")
                return False

            key = bridge.wait_key(1) & 0xFF
            # 'q' only, and out loud. Escape is deliberately not here: the
            # live loop this gate stands in front of has never ended on
            # Escape, and a single silent keystroke must not throw away a
            # check the operator is required to pass.
            if key == ord('q'):
                print("[gate] 'q' pressed - focus check abandoned. Nothing was "
                      "captured; you are back at Home.")
                return False
            if key == ord('f') and collector.last_ret:
                collector.gate_measure_requested = True
            if key in (ord('p'), 13) and collector.focus_gate_passed:
                print("[gate] Focus check passed - starting capture.")
                return True
    finally:
        collector.focus_gate_active = False
        bridge.publish_result(None)


def _focus_button_measure(collector, cam, window_name, output_dir):
    """FOCUS button: measure on the next frame."""
    raw = cam.read_frame()
    run_focus_estimate(collector, raw, window_name, output_dir,
                       grab=cam.read_frame)


def _live_loop(collector, window_name, device_path, res_w, res_h, chosen_format, output_directory):
    with Camera(device_path, res_w, res_h, pixelformat=chosen_format) as cam:
        cam.start()

        # Focus first: every number below is computed from corner
        # positions, and a soft lens moves them without ever
        # looking like it did.
        if not _focus_gate(collector, window_name, cam, output_directory):
            return
        bridge.drain_input()        # the gate's own clicks are not capture input

        while True:
            try:
                frame = cam.read_frame()
            except TimeoutError as e:
                print(f"Failed to grab frame: {e}.")
                break
            except RuntimeError as e:
                print(f"[!] {e}")
                continue

            focus_pending = collector.focus_requested

            processed_frame = collector.process_frame(frame)
            bridge.imshow(window_name, processed_frame)

            if focus_pending:
                collector.focus_requested = False
                try:
                    _focus_button_measure(collector, cam, window_name,
                                          output_directory)
                except Exception as e:
                    print(f"\n[!] Focus estimate failed: {e}")

            if collector.calibrate_requested:
                _safe_calibrate(collector, output_directory)
                collector.calibrate_requested = False

            if collector.capture_requested:
                collector.capture_validation_image()
                collector.capture_requested = False
                # capture_validation_image() prompts for Zactual; only proceed
                # to validation if the user actually completed that prompt.
                if collector.captured_val_path is not None:
                    _run_validation_reported(collector)
                    break

            key = bridge.wait_key(1) & 0xFF
            if key == ord('q'):
                break
            elif key == ord('f') and not collector.validation_capture_mode:
                collector.focus_requested = True
            elif key == ord('c') and collector.is_ready and not collector.calibration_done:
                _safe_calibrate(collector, output_directory)
                collector.calibrate_requested = False
            elif key == ord('v') and collector.calibration_done and not collector.validation_capture_mode:
                collector.validation_capture_mode = True
            elif key == ord('s') and collector.validation_capture_mode and collector.live_val_ret:
                collector.capture_requested = True


if __name__ == "__main__":
    print(f"\n[🚀] Process started! System PID to monitor: {os.getpid()}")
    main()

# --- patch_grid_gate.py applied ---

# --- patch_session_start.py applied ---

# --- board banner patch applied v2 ---

# --- gate distance patch applied ---

# --- gate shows distance patch applied ---
