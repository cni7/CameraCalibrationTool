"""
Build Camera_CalibrationTool_Guide.pdf - the printable user guide for the
Camera Calibration tool (calibration tool and camera streamer).

    .venv\\Scripts\\python tools\\make_guide_pdf.py

Needs reportlab (pip install reportlab).
"""

import os

from reportlab.lib import colors
from reportlab.lib.enums import TA_LEFT
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.platypus import (CondPageBreak, Image, KeepTogether, PageBreak, Paragraph,
                                SimpleDocTemplate, Spacer, Table, TableStyle)
from reportlab.platypus.flowables import HRFlowable

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "..")
OUT = os.path.join(ROOT, "Camera_CalibrationTool_Guide.pdf")
IMAGES = os.path.join(ROOT, "guide_images")

# ------------------------------------------------------------------ style
TITLE, PART, SECTION, STEP = "#0d47a1", "#1a237e", "#283593", "#1565c0"
SUB, REVISED, FOOT = "#37474f", "#78909c", "#90a4ae"
HEAD_FILL, STRIPE, GRID = "#1564bf", "#f2f6fb", "#afbdc4"
NOTE_BG, NOTE_FG, IMP_BG, IMP_FG, CODE_BG = "#e2f2fd", "#0d47a1", "#fff8e1", "#f57f17", "#f4f4f4"
WIDTH = A4[0] - 2 * 64

S = {
    "title": ParagraphStyle("title", fontName="Helvetica-Bold", fontSize=28, leading=34,
                            textColor=TITLE, spaceBefore=120),
    "sub": ParagraphStyle("sub", fontName="Helvetica", fontSize=13, leading=18, textColor=SUB),
    "revised": ParagraphStyle("rev", fontName="Helvetica", fontSize=8.5, leading=12,
                              textColor=REVISED),
    "part": ParagraphStyle("part", fontName="Helvetica-Bold", fontSize=20, leading=26,
                           textColor=PART, spaceAfter=4),
    "section": ParagraphStyle("section", fontName="Helvetica-Bold", fontSize=14, leading=18,
                              textColor=SECTION, spaceBefore=12, spaceAfter=6),
    "step": ParagraphStyle("step", fontName="Helvetica-Bold", fontSize=11, leading=15,
                           textColor=STEP, spaceBefore=9, spaceAfter=4),
    "label": ParagraphStyle("label", fontName="Helvetica-Bold", fontSize=10, leading=14,
                            spaceBefore=6, spaceAfter=3),
    "body": ParagraphStyle("body", fontName="Helvetica", fontSize=9.5, leading=13.5,
                           spaceAfter=5, alignment=TA_LEFT),
    "bullet": ParagraphStyle("bullet", fontName="Helvetica", fontSize=9.5, leading=13.5,
                             leftIndent=16, bulletIndent=4, spaceAfter=2),
    "cell": ParagraphStyle("cell", fontName="Helvetica", fontSize=9, leading=12),
    "head": ParagraphStyle("head", fontName="Helvetica-Bold", fontSize=9, leading=12,
                           textColor=colors.white),
    "box": ParagraphStyle("box", fontName="Helvetica", fontSize=8.5, leading=11.5),
    "code": ParagraphStyle("code", fontName="Courier", fontSize=8.5, leading=11),
    "caption": ParagraphStyle("cap", fontName="Helvetica-Oblique", fontSize=8, leading=10.5,
                              textColor=SUB, spaceAfter=8),
}

# Helvetica covers Latin-1 only; the few other symbols come from Symbol/ZapfDingbats,
# as in the original guide.
# ReportLab maps the Unicode character to the font's own glyph, so the character itself goes in.
SYMBOLS = {ch: f'<font name="Symbol">{ch}</font>' for ch in "\u2192\u03c3\u2265\u2264\u2248"}
SYMBOLS.update({"\u25a0": '<font name="ZapfDingbats">\u25a0</font>',
                "\u2026": "...", "\u2212": "-"})


def t(text):
    for k, v in SYMBOLS.items():
        text = text.replace(k, v)
    return text


def c(text):
    """Inline code."""
    return f'<font name="Courier">{text}</font>'


story = []


def P(text, style="body"):
    story.append(Paragraph(t(text), S[style]))


def part(title, first=False):
    if not first:
        story.append(PageBreak())
    story.append(Paragraph(t(title), S["part"]))
    story.append(HRFlowable(width="100%", thickness=1, color=HEAD_FILL, spaceAfter=8))


def section(title, keep=60):
    # keep: room needed below the heading, so it never sits alone at a page foot
    story.append(CondPageBreak(keep))
    P(title, "section")


def step(title):
    story.append(CondPageBreak(50))
    P(title, "step")


def bullets(items, numbered=False):
    for i, it in enumerate(items, 1):
        story.append(Paragraph(t(it), S["bullet"], bulletText=f"{i}." if numbered else "\u2022"))
    story.append(Spacer(1, 4))


def box(kind, text):
    bg, fg = (NOTE_BG, NOTE_FG) if kind == "NOTE" else (IMP_BG, IMP_FG)
    st = ParagraphStyle("b", parent=S["box"], textColor=fg)
    tb = Table([[Paragraph(t(f"<b>{kind}</b> {text}"), st)]], colWidths=[WIDTH])
    tb.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, -1), bg),
                            ("LEFTPADDING", (0, 0), (-1, -1), 6),
                            ("RIGHTPADDING", (0, 0), (-1, -1), 6),
                            ("TOPPADDING", (0, 0), (-1, -1), 5),
                            ("BOTTOMPADDING", (0, 0), (-1, -1), 5)]))
    story.append(tb)
    story.append(Spacer(1, 7))


def code(text):
    lines = [l.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace(" ", "&nbsp;")
             for l in text.strip("\n").split("\n")]
    tb = Table([[Paragraph("<br/>".join(lines), S["code"])]], colWidths=[WIDTH])
    tb.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, -1), CODE_BG),
                            ("LEFTPADDING", (0, 0), (-1, -1), 6),
                            ("TOPPADDING", (0, 0), (-1, -1), 5),
                            ("BOTTOMPADDING", (0, 0), (-1, -1), 5)]))
    story.append(tb)
    story.append(Spacer(1, 7))


def table(header, rows, widths):
    total = sum(widths)
    cw = [WIDTH * 0.92 * w / total for w in widths]
    data = [[Paragraph(t(h), S["head"]) for h in header]]
    data += [[Paragraph(t(str(x)), S["cell"]) for x in r] for r in rows]
    tb = Table(data, colWidths=cw, repeatRows=1, hAlign="LEFT")
    style = [("BACKGROUND", (0, 0), (-1, 0), HEAD_FILL),
             ("GRID", (0, 0), (-1, -1), 0.4, GRID),
             ("VALIGN", (0, 0), (-1, -1), "TOP"),
             ("TOPPADDING", (0, 0), (-1, -1), 4), ("BOTTOMPADDING", (0, 0), (-1, -1), 4)]
    for i in range(1, len(data)):
        style.append(("BACKGROUND", (0, i), (-1, i), colors.white if i % 2 else STRIPE))
    tb.setStyle(TableStyle(style))
    story.append(tb)
    story.append(Spacer(1, 8))


def picture(name, caption, frac=0.72):
    path = os.path.join(IMAGES, name)
    from reportlab.lib.utils import ImageReader
    iw, ih = ImageReader(path).getSize()
    w = WIDTH * frac
    img = Image(path, width=w, height=w * ih / iw)
    img.hAlign = "CENTER"
    cap = Paragraph(t(caption), ParagraphStyle("c2", parent=S["caption"], leftIndent=WIDTH * (1 - frac) / 2,
                                               rightIndent=WIDTH * (1 - frac) / 2))
    story.append(KeepTogether([Spacer(1, 3), img, Spacer(1, 3), cap]))



# =========================================================================
# Cover
# =========================================================================
P("Camera Calibration", "title")
P("Calibration Tool &amp; Camera Streamer — User Guide", "sub")
story.append(HRFlowable(width="100%", thickness=0.5, color=GRID, spaceBefore=8, spaceAfter=8))
P("Revised December 2026 — Windows desktop version: installer, setup form and board wizard, focus check, "
  "capture, calibration, validation, camera_params.xml and the Camera Streamer", "revised")

# =========================================================================
part("Part 1 — Getting Started")
section("Prerequisites")
box("IMPORTANT", "<b>Windows 10 or 11 (64-bit).</b> Camera Calibration is a Windows desktop application. It "
    "installs with a normal setup program — no Docker, Python or other software is needed, and no "
    "admin rights for the default install folder.")
P("You will also need:")
bullets([
    "The camera connected over USB. Most USB cameras use the standard Windows camera driver, so there is "
    "normally nothing to install.",
    "A calibration board mounted on something rigid (acrylic, aluminium composite, or a laminated print "
    "on glass), with its squares or markers measured accurately in millimetres. Four kinds are supported: "
    "checkerboard, ArUco board, ChArUco board and AprilTag board (Part 3, Board Types).",
    "The lens field of view (horizontal × vertical, in degrees) from the datasheet, for the resolution "
    "you will capture at.",
    "A tape measure or ruler for the validation step.",
])

section("Installing Camera Calibration")
step("Step A — Get the installer")
P("Get <b>CameraCalibration_Setup_1.0.0.exe</b> (about 120 MB) from whoever shares it with you. This one "
  "file contains the program and everything it needs.")

step("Step B — Run the installer")
P("Double-click <b>CameraCalibration_Setup_1.0.0.exe</b>. Click <b>Next</b> on the welcome page.")
picture("install_1_welcome.jpg", "Welcome page.", 0.62)
box("NOTE", "The first time it runs, Windows may show <b>\"Windows protected your PC\"</b>, because the "
    "installer is not code-signed. Click <b>More info</b>, then <b>Run anyway</b>. Some company "
    "antivirus tools also flag unsigned installers — ask IT to allow it if so.")

step("Step C — Choose the install folder")
DEFAULT_DIR = c("C:\\Users\\&lt;you&gt;\\AppData\\Local\\Programs\\Camera Calibration")
P(f"Keep the default ({DEFAULT_DIR}, no admin "
  "rights needed) or click <b>Browse…</b> to pick another. Leave both shortcut boxes ticked unless you "
  "do not want them, then click <b>Install</b>.")
picture("install_2_folder.jpg", "Install folder — the line under the folder box shows where the program "
        "will go. It saves its sessions next to itself, inside this folder.", 0.62)
box("NOTE", "If you pick a folder that needs administrator rights (such as Program Files), setup offers to "
    "restart as administrator. Because the program cannot write there afterwards, it then saves to "
    "Documents\\CameraCalibration instead.")

step("Step D — Wait for the copy, then finish")
P("Copying takes a few seconds. On the last page, tick <b>Start Camera Calibration</b> to open it straight "
  "away, and click <b>Finish</b>.")
picture("install_3_installing.jpg", "Installing.", 0.5)
picture("install_4_finish.jpg", "Setup is complete.", 0.5)

step("What gets installed")
code("""<install folder>\\
  |- CameraCalibration\\
       |- CameraCalibration.exe     # the program (support files are in a hidden folder)
       |- output\\                   # created when you run it
       |- sessions\\
       |- logs\\
Start menu  -> Camera Calibration -> Camera Calibration, Uninstall Camera Calibration
Desktop     -> Camera Calibration""")

step("Updating and uninstalling")
bullets([
    "<b>Update:</b> run the new installer and choose the <b>same folder</b>. The program is replaced; "
    "your output, sessions and logs are kept.",
    "<b>Uninstall:</b> Start menu → <b>Camera Calibration → Uninstall Camera Calibration</b>, or "
    "<b>Settings → Apps → Camera Calibration → Uninstall</b>. The program and shortcuts are removed; your "
    "output, sessions and logs are kept, and the uninstaller tells you where.",
])

section("Quick Run — From Start to Finish")
step("Step 1 — Start the tool")
P("Open <b>Camera Calibration</b> from the Start menu or the desktop shortcut. It opens on the "
  "<b>Camera Tools</b> start screen. Plug the camera in before you reach the setup screen, or click "
  "<b>Rescan devices</b> there after plugging it in.")
picture("start_camera_tools.jpg", "Start screen — the Camera Calibration Tool and the Camera Streamer "
        "Tool.", 0.6)

step("Step 2 — Choose the tool and capture mode")
P("On the start screen, choose <b>Camera Calibration Tool</b>, then a capture mode:")
bullets([
    "<b>Live Capture</b> — connect a camera and capture images interactively (used in the rest of this "
    "walkthrough).",
    "<b>Calibrate From Folder</b> — point the tool at a folder of pre-captured board images for "
    "offline calibration. Your original files are never modified. Skip to Step 7 once loaded.",
])

step("Step 3 — Fill in the setup screen")
P("After choosing <b>Live Capture</b>, the <b>Configuration Setup</b> form opens, organised into Camera "
  "settings, Board settings (via the board wizard) and Calibration settings. Pick your camera, check the "
  "resolution, lens FOV and distortion model (Part 3), then set up the board.")
P("<b>Board type</b> comes first under Board settings: Checkerboard (the default), ArUco board, ChArUco "
  "board or AprilTag board. For a checkerboard everything is entered in the wizard below. For the other "
  "three, open that board's section, enter its numbers, then run the wizard — see Board Types in Part 3.")
P("The board wizard:", "label")
P("Board parameters (pattern size, square size, working distance) are not raw form fields. Instead, a "
  "one-line summary shows the current board, and a <b>\"Set up board…\"</b> wizard button opens a guided "
  "three-step flow:")
bullets([
    "<b>Which board will you calibrate with?</b> — choose <i>A board I already have</i> (keeps pattern "
    "and square size) or <i>Size a board for my detection range</i> (overwrites them).",
    "<b>Board numbers or detection range</b> — inner corners, square size, typical board distance (if "
    "using your own board), or detection range (if sizing a new one).",
    "<b>How is this camera used?</b>",
], numbered=True)
table(["Option", "Use when"], [
    ["■ Mounted camera", "Camera is bolted down; the board is carried to it. Modest distance range and "
                         "grid demands; Edge Target 60 px."],
    ["■ Handheld camera", "Camera can be aimed and walked around. Tighter — more tilt bins, wider distance "
                          "spread, Edge Target 40 px. Best intrinsics the lens can give."],
    ["■ Quick check (own board only)", "Deliberately weak thresholds — enough to tell a broken camera "
                                       "from a working one. Not suitable for production use."],
], [1.5, 3.3])
box("NOTE", "The wizard applies the calibration planner and writes all coverage thresholds back into the "
    "form. The summary line above the wizard button (e.g. '6×4 inner corners • 40 mm squares • hold at "
    "600 mm • detecting at 1500 mm') updates whenever the wizard runs. Then click <b>LAUNCH "
    "CALIBRATION</b>.")

step("Step 4 — Pass the focus check")
P("Live capture opens on a <b>FOCUS CHECK — required before capture</b> screen. Capture does not start "
  "until the lens measures sharp enough.")
bullets([
    "Hold the checkerboard at the distance the screen asks for. The line at the bottom of the video shows "
    "the live distance and how much of the frame the board fills, and says <b>too far</b>, <b>too "
    "close</b> or <b>good, press MEASURE</b>.",
    "Click <b>MEASURE</b> (or press f). The focus report opens over the video.",
    "If it does not pass, the banner says what is wrong. Turn the focus ring and click <b>MEASURE</b> "
    "again. Once the check passes, click <b>PROCEED</b> (or press p / Enter) to start capturing.",
], numbered=True)
table(["Banner", "What to do"], [
    ["Board fills only N% of the frame (M% needed)", "Bring the board closer — follow the live line until "
                                                     "it says good, press MEASURE."],
    ["sigma N px. Adjust the focus ring…", "Merit is below Focus Pass Merit. Turn the focus ring, measure "
                                           "again."],
    ["only N of M edges were usable", "Fewer than 6 edges could be measured. Fix that and measure again."],
    ["Checkerboard not found", "Fill more of the frame, hold still, check board pattern counts inner "
                               "corners."],
    ["Board NOT detected - expecting the whole …", "Marker board: get the whole board into the frame, remove "
                                            "glare, check the dictionary and marker counts."],
    ["PASS", "Press PROCEED."],
], [2.2, 2.6])
box("NOTE", "The <b>FOCUS</b> button (or f key) is also available at any time during normal capture. "
    "Re-run it if anyone touches the lens.")

step("Step 5 — Capture the dataset")
P("The live feed appears in the tool window with <b>Coverage</b> and <b>Metrics</b> side panels. Fill "
  "all five bars: <b>Grid, Edge, Dist, Pitch, Yaw</b>.")
bullets([
    "<b>Move, stop, wait for the white flash, move again.</b> Frames are only saved while the board is "
    "still; while it moves, the overlay shows <b>HOLD STILL</b>.",
    "<b>Grid</b> — red-tinted cells still need views; the red number says how many more. Move the board "
    "into them.",
    "<b>Edge</b> — see <i>Covering the edges</i> below.",
    "<b>Pitch / Yaw / Dist</b> — see <i>Filling the bins</i> below.",
], numbered=True)
P("Covering the edges", "label")
P("Each border not yet reached is shaded blue. The label shows the closest approach so far (e.g. "
  "273px); it changes to OK once reached.")
bullets([
    "Step back until the board fills roughly a third of the frame.",
    "Move toward a blue border until the board's outer row of corners passes past the guide line.",
    "Watch the band fade and its label drop to OK. Then do the next border.",
    "The Metrics panel lists four gaps (L, R, T, B). Every gap must come down to the target.",
], numbered=True)
P("Filling the Pitch, Yaw and Dist bins", "label")
bullets([
    "Read your current pose from the PITCH, YAW and DIST readouts at the top of Metrics.",
    "Find pending bins. Green = done; blue = part-filled; empty (red) = still needed.",
    "Move until the live reading falls inside a pending range, hold still for the white flash, repeat.",
    "Combine moves — one frame counts toward every bar it helps.",
], numbered=True)
P("The <b>Collected N / M</b> count under the Coverage bars is <b>red</b> until the minimum image count is "
  "reached, then green. When the bars are full and the minimum image count is reached, the <b>CALIB</b> "
  "button turns green.")

step("Step 6 — Calibrate")
P("Click <b>CALIB</b> (or press c). Outliers are rejected automatically and a final refit is run on the "
  "surviving images. K, D, RMS and the verdict appear in the results panel.")
P("Check the inlier coverage report, not just the RMS: if a bar is flagged <i>lost after outlier "
  "rejection</i>, the calibration is unconstrained in exactly those poses.")

step("Step 7 — Validate")
bullets([
    "Click <b>VALIDATE</b> (or press v).",
    "Hold the board flat and parallel to the camera (fronto-planar, no tilt).",
    "Click <b>CAPTURE</b> (or press s) and enter the ruler-measured distance in millimetres.",
    "Read the results: focal length vs. theory, square orthogonality, and depth scale factor.",
], numbered=True)
P("camera_params.xml is written only when all six checks pass (RMS, fx, fy, cx, cy, orthogonality).")

step("Step 8 — Collect the results")
code("""CameraCalibration\\
  |- sessions\\<YYYYMMDD_HHMMSS>\\
       |- raw\\                          # every captured frame
       |- validation_frontoplanar.png   # if one was captured
       |- camera_params.xml             # only if calibration passed
       |- calibration_plan.txt          # if a plan was used
       |- focus_gate.png                # the last focus measurement""")
P("Each finished session gets its own folder, named by the time it finished. The working copy also sits "
  "in CameraCalibration\\output\\camera_params.xml until the next session starts.")

step("Step 9 — Check visually with the Camera Streamer")
bullets([
    "Click <b>Home — new session</b> to return to the start screen, and choose <b>Camera Streamer "
    "Tool</b>.",
    "The <b>Calibration file</b> field is pre-filled with the newest calibration found. Confirm the "
    "<b>Camera</b>.",
    "Press <b>START STREAM</b>. You get the raw frame on the left and the undistorted frame on the right.",
    "Press g for the reference grid. Straight edges should run parallel to the grid lines.",
    "Press s to save a snapshot pair, - / + / 0 to zoom, and q to quit.",
], numbered=True)

step("Step 10 — Finish")
P("Choose <b>Home — new session</b> to calibrate another camera, or <b>Quit tool</b> to stop.")
box("NOTE", "Use <b>Quit tool</b> rather than closing the window with X in the middle of a session: X stops "
    "the tool before it archives the session, so that session stays only in output\\ until the next one "
    "clears it.")

section("Keyboard shortcut cheat sheet", keep=160)
table(["Tool", "Key", "Action"], [
    ["Calibration", "f", "Measure focus — on the focus-check screen, and at any time during capture"],
    ["Calibration", "p", "Proceed past the focus check (only once it has passed)"],
    ["Calibration", "c", "Run calibration (only once the bars are full)"],
    ["Calibration", "v", "Enter fronto-planar validation mode"],
    ["Calibration", "s", "Capture the validation frame"],
    ["Calibration", "q", "Quit"],
    ["Streamer", "g", "Toggle the reference grid"],
    ["Streamer", "s", "Save a snapshot pair to output\\snapshots\\"],
    ["Streamer", "- / +", "Zoom, 1.1× per press (0.2×–5×)"],
    ["Streamer", "0", "Reset zoom to 1.00×"],
    ["Streamer", "q", "Quit"],
], [1, 0.8, 3.5])

# =========================================================================
part("Part 2 — Practical Guidance")
section("Where Your Files Are")
P("The program keeps its files in its own folder, next to CameraCalibration.exe:")
table(["Folder", "Contents"], [
    ["CameraCalibration\\output\\", "The current calibration session (cleared when the next one starts)."],
    ["CameraCalibration\\sessions\\", "One folder per finished calibration session, named "
                                       "&lt;YYYYMMDD_HHMMSS&gt;."],
    ["CameraCalibration\\logs\\last_run.log", "Everything the program printed during its last run — send "
                                              "it along with a bug report."],
], [2, 3])
box("NOTE", "If the program sits in a folder it cannot write to (for example under Program Files), the "
    "same folders are created under Documents\\CameraCalibration instead.")

section("Things to Know — General Tips")
P("Before you start", "label")
bullets([
    "<b>Mount the board on something rigid.</b> Foam board will bow by a few millimetres. Acrylic, "
    "aluminium composite, or a laminated print on glass is worth the effort.",
    "<b>Measure the square size accurately.</b> The Square Size (mm) field sets the entire metric scale. "
    "A 2% error here is a 2% error in every depth estimate afterwards.",
    "<b>Enter the real lens FOV.</b> It seeds the solver, drives the live pose bars, and sets the focal "
    "length validation expects.",
    "<b>Count inner corners, not squares.</b> A board with 12×12 squares has 11×11 inner corners — "
    "subtract 1 from both rows and columns.",
    "<b>Prefer an asymmetric board if printing a new one.</b> A square pattern (11×11) is rotationally "
    "symmetric, making corner ordering ambiguous. Use 6×5 or 7×4.",
    "<b>Fill the frame at close range.</b> A board always small in frame gives the solver very little to "
    "work with and will not pass the focus check.",
    "<b>Keep a smaller board for mounted cameras.</b> A 6×4 board of 55 mm squares is far easier to "
    "manoeuvre around a machine than an 11×11 of 80 mm. The coverage strategies account for the "
    "lower corner count per view.",
    "<b>Close other camera apps.</b> Teams, the Windows Camera app and similar programs hold the camera; "
    "close them before starting, or the camera will not open.",
])
P("During capture", "label")
bullets([
    "<b>Check focus first, and again after anyone touches the lens.</b> The focus check is mandatory "
    "before capture starts, but the FOCUS button stays available throughout.",
    "<b>Pause at every pose.</b> A slow continuous sweep captures nothing. Move, stop, wait for the white "
    "flash, move again.",
    "<b>Tilt in both directions.</b> The Pitch and Yaw bars each need ±25° — tilting one way fills them "
    "halfway at most.",
    "<b>Get the board into the image corners</b> — this is the Edge bar. Wide lenses distort most at the "
    "periphery; wherever no corner went, the model is extrapolating.",
    "<b>Vary distance genuinely.</b> The Dist bar wants a 2:1 ratio between farthest and nearest.",
    "<b>Keep the lighting steady.</b> Exposure stays automatic, so changing light makes it hunt between "
    "frames and shifts the apparent corner positions slightly.",
])
P("After calibration", "label")
bullets([
    "<b>Read the inlier coverage report, not just the RMS.</b> A low RMS on a biased dataset is a false "
    "pass.",
    "<b>A low RMS with failing orthogonality means the wrong model.</b> Move from pinhole to "
    "pinhole_rational, or to fisheye for FOV above ~100°.",
    "<b>Check the scale factor.</b> A scalefactor far from 1.0 almost always means the square size "
    "entered is wrong.",
    "<b>Recalibrate after any physical change.</b> Refocusing, changing resolution, remounting, or a hard "
    "knock all invalidate the existing intrinsics.",
])

section("When things go wrong")
table(["Symptom", "Likely cause and fix"], [
    ["Camera missing from the list", "Plug it in and click Rescan devices. Close any other program using "
                                     "the camera (Teams, the Camera app)."],
    ["No frames are being captured", "Board is moving. Hold still and wait for the white flash. Or all "
                                     "bars are full and Max Images has been reached — only bar-raising "
                                     "poses save past that point."],
    ["Detection is very slow", "Busy background. Try a plainer background, or accept the lag — detection "
                               "runs on a worker thread so the preview stays smooth."],
    ["Pitch/Yaw bars barely move", "Not enough tilt. Aim for one edge visibly closer than the other "
                                   "(about 25°)."],
    ["Grid bar stuck below 100%", "Some cells have fewer than Grid Min Views. Look for red-tinted cells "
                                  "and move the board there."],
    ["Edge bar stuck below 100%", "At least one border still blue. Read its gap in the Metrics panel and "
                                  "slide corners past the guide line on that side."],
    ["Calibration did not converge", "Lens FOV doesn't match the camera, or dataset too small/one-sided "
                                     "for the model. Check FOV first, then try another model."],
    ["Focus check fails by 40%+", "Lens FOV doesn't match the lens, or wrong distortion model."],
    ["Something unexplained", "Send logs\\last_run.log from the program's folder along with the "
                              "session folder."],
], [1.8, 3.2])

# =========================================================================
part("Part 3 — Configuration Parameters")
section("Camera Settings")
table(["Parameter", "Default", "Description"], [
    ["Camera", "first camera found", "Your camera, by name, in the order Windows lists them (e.g. 0: USB "
                                     "2M GS camera). Rescan devices after plugging one in."],
    ["Resolution (W×H)", "1600×1200", "Capture resolution requested from the camera. Must be a mode the "
                                      "hardware supports."],
    ["Lens FOV (H×V, deg)", "105×89", "From the datasheet, at the resolution above. Seeds the solver and "
                                      "sets the expected focal length that validation checks against. A "
                                      "badly wrong FOV makes fisheye calibration fail to converge, or "
                                      "makes a good calibration fail the focal tolerance."],
    ["Distortion Model", "fisheye", "fisheye (FOV &gt;~100°), pinhole (FOV &lt;~90°), pinhole_rational "
                                    "(complex distortion)."],
    ["Pixel Format", "YUYV", "YUYV is raw and flicker-free. MJPEG provides higher frame rates at the cost "
                             "of compression artefacts."],
], [1.4, 1.1, 3])

section("Board Settings (wizard)")
P("Instead of raw pattern/square-size fields, the setup form shows a one-line board summary and a "
  "<b>\"Set up board…\"</b> wizard button. The summary reads:")
code("6x4 inner corners  -  40 mm squares  -  hold at 600 mm  -  detecting at 1500 mm")
P("The wizard walks through two or three steps (described in Step 3 above). After it runs, the coverage "
  "thresholds are written automatically — no manual tuning needed.")

section("Board Types")
P("The <b>Board type</b> setting chooses which calibration target the tool looks for. All four give the "
  "same output and go through the same capture, coverage, calibration and validation steps.")
table(["Board type", "What it is", "Choose it when"], [
    ["Checkerboard", "Black and white squares; the tool finds the inner corners.",
     "You have one already. Highest corner accuracy for the money; the default."],
    ["ArUco board", "A grid of ArUco markers separated by white gaps; the four corners of every marker "
                    "are used.", "You want a board that is identified by its markers, so it cannot be "
                                 "confused with other patterns in the scene."],
    ["ChArUco board", "A checkerboard with an ArUco marker in each white square; the checker corners "
                      "are used.", "You want checkerboard accuracy plus marker identification."],
    ["AprilTag board", "Like the ArUco board, with AprilTag markers (36h11 by default).",
     "Your team already prints AprilTag targets."],
], [1.1, 2.1, 2.1])
picture("board_type_settings.jpg", "Board settings with ChArUco selected and its section open. The summary "
        "line shows the board as the wizard last planned it.", 0.62)
P("Marker board fields", "label")
table(["Field", "Board", "Meaning"], [
    ["Markers across / down", "ArUco, AprilTag", "Number of markers in each direction."],
    ["Marker size (mm)", "ArUco, AprilTag", "Side of one marker, its outer black border included."],
    ["Gap between markers (mm)", "ArUco, AprilTag", "White space between neighbouring markers."],
    ["ArUco dictionary / AprilTag family", "ArUco, AprilTag", "The marker set the board was printed with "
                                                              "(e.g. DICT_6X6_250, DICT_APRILTAG_36h11)."],
    ["Squares across / down", "ChArUco", "Number of squares (not corners) in each direction."],
    ["Square size / Marker size (mm)", "ChArUco", "Side of one square, and of the marker inside a white "
                                                  "square (smaller than the square)."],
    ["ChArUco dictionary", "ChArUco", "The marker set the board was printed with."],
    ["Legacy ChArUco layout", "ChArUco", "Only for boards made with OpenCV older than 4.6 that have an "
                                         "even number of rows. Boards saved from this tool never need it."],
], [1.7, 1, 2.6])
P("Printing a board", "label")
P("<b>Save board image</b> (at the bottom of the setup screen) writes the selected board, with the numbers "
  "you entered, as a PNG in the <b>boards</b> folder next to your sessions. The file carries its print "
  "size: print it at <b>100% / actual size</b>, not \"fit to page\". Then measure a printed square or "
  "marker with a ruler and enter what you measured — printers are rarely exact.")
box("IMPORTANT", "<b>The whole board must be visible.</b> A marker board view only counts when every "
    "marker (ArUco, AprilTag) or every corner (ChArUco) is detected. A board half out of frame, partly "
    "covered or with glare on a marker is shown as <i>Board NOT detected - expecting the whole "
    "…</i>, naming the board it is looking for. The checkerboard has always worked the same way.")
box("NOTE", "With a marker board the wizard skips the \"Which board\" step and only asks for the typical "
    "board distance and how the camera is used. In its summary, and in the coverage bars, a marker "
    "board is handled as a grid of all its corners: an ArUco or AprilTag board of 5×7 markers is a 10×14 "
    "grid of points; a ChArUco board of 7×5 squares is a 6×4 grid. The fields of the other board types "
    "are kept but ignored.")

section("Calibration Settings")
table(["Parameter", "Default", "Description"], [
    ["Pattern Size (Cols×Rows)", "set by wizard", "Inner corners of the checkerboard. Owned by the board "
                                                  "wizard. Worked out from the board for marker boards."],
    ["Square Size (mm)", "set by wizard", "Physical side length of one square. Sets the metric scale. "
                                          "Owned by the board wizard."],
    ["Min Images", "30", "Minimum accepted poses before CALIB becomes active. Set by the wizard; can be "
                         "adjusted."],
    ["Visualize Validation Orthogonality", "■ Enabled", "Displays a colour-coded overlay of undistorted "
                                                        "squares after validation."],
    ["Override Min Images if bars filled", "■ Disabled", "Allows CALIB as soon as all bars are full "
                                                         "(minimum 4). The board wizard sets this to True "
                                                         "when applying a preset or plan."],
], [1.7, 1, 2.6])

P("Distortion Model Selection Guide", "label")
table(["Model", "Coefficients", "Use when"], [
    ["Fisheye", "k1,k2,k3,k4 (4)", "Wide-angle or fisheye lenses with FOV &gt;~100°."],
    ["Pinhole", "k1,k2,p1,p2,k3 (5)", "Standard lenses with moderate distortion (FOV &lt;~90°)."],
    ["Rational Pinhole", "k1–k6,p1,p2 (8)", "Lenses with complex or high-order distortion."],
], [1.2, 1.3, 2.6])

section("Advanced Settings — Iterative Calibration")
table(["Parameter", "Default", "Description"], [
    ["Max Passes", "20", "Maximum calibration + outlier-rejection iterations."],
    ["Converge Delta", "0.0001", "Minimum RMS improvement to continue iterating."],
    ["OL Start", "2.5", "Initial outlier-rejection multiplier (× median error)."],
    ["OL Step", "0.2", "Amount to decrease the multiplier each pass."],
    ["OL Min", "1.2", "Minimum allowed outlier multiplier (floor)."],
    ["Min Inliers", "10", "Outlier rejection never cuts the set below this many images."],
], [1.3, 0.8, 3.2])

section("Advanced Settings — Coverage Thresholds")
table(["Parameter", "Default", "Description"], [
    ["Tilt Target °", "25.0", "Pitch/Yaw bars fill when board has been tilted this far both ways."],
    ["Distance Ratio", "2.0", "Dist bar fills when farthest/nearest distance reaches this ratio."],
    ["Grid Cols × Rows", "4×3", "Image is divided into this many cells; each needs Grid Min Views."],
    ["Views / Bin", "3", "Views needed in EVERY tilt and distance bin before those bars fill."],
    ["Tilt Bins", "4", "How many bins the ±Tilt Target range is split into."],
    ["Dist Bins", "3", "How many log-spaced distance bins span the range."],
    ["Grid Min Views", "2", "Distinct views that must cover each image cell."],
    ["Edge Target px", "40.0", "Corner must come within this many px of a border for it to count."],
    ["Focus Check Required", "■ Enabled", "Block capture until focus passes."],
    ["Focus Pass Merit", "60.0", "Minimum merit to pass (0–100). 60=acceptable, 85=sharp."],
    ["Novelty Min", "0.35", "Min L1 distance from all stored views to capture a new frame."],
    ["Max Images", "80", "Past this count, only bar-raising views are saved."],
    ["Max Motion px", "6.0", "Frames skipped while corners move more than this (motion blur guard)."],
], [1.3, 0.8, 3.2])

section("Advanced Settings — Validation Tolerances")
table(["Parameter", "Default", "Description"], [
    ["FOV Tol %", "10.0", "Max % deviation between calibrated focal length and theoretical from FOV."],
    ["Center Tol px", "90.0", "Max pixel deviation of cx/cy from image centre."],
    ["Angle Tol °", "5.0", "Max deviation from 90° for undistorted checkerboard square corners."],
], [1.3, 0.8, 3.2])

# =========================================================================
part("Part 4 — Coverage Strategies")
box("NOTE", "Coverage strategies (formerly called 'presets') are not a standalone dropdown. On the "
    "setup form, choose <b>Set up board…</b> → pick your board or range → pick how the camera is used.")
section("Available strategies")
table(["Strategy", "Typical views", "Use when"], [
    ["■ Mounted camera", "~26", "Camera is bolted down; board is carried to it. Modest distance and grid "
                                "demands. Edge Target 60 px."],
    ["■ Handheld camera", "~33", "Camera can be aimed and walked. Tightest — most tilt bins, widest "
                                 "distance spread. Best intrinsics the lens can give. Edge Target 40 px."],
    ["■ Quick check", "~13", "Deliberately weak. Enough to tell a broken camera from a working one. Do not "
                             "use in production. Only with your own board."],
], [1.3, 0.8, 3.2])
section("What a strategy changes")
table(["Setting", "Mounted camera", "Handheld camera", "Quick check"], [
    ["Tilt Target °", "25", "25", "20"],
    ["Tilt Bins", "4", "5", "3"],
    ["Views / Bin", "3", "3", "2"],
    ["Distance Ratio", "2.0", "2.5", "1.6"],
    ["Dist Bins", "3", "4", "2"],
    ["Grid Cols×Rows", "4×3", "5×4", "3×3"],
    ["Grid Min Views", "2", "3", "1"],
    ["Edge Target px", "60", "40", "computed (k=1.4)"],
    ["Max Images", "120", "150", "60"],
    ["Min Images", "26 (or 900 corners)", "33 (or 900 corners)", "13 (or 450 corners)"],
    ["Focus Pass Merit", "80", "80", "80"],
], [1.4, 1.2, 1.2, 1.2])
P("Min Images is the larger of the view count and the number of views your board needs to reach the "
  "corner count. For Quick check, Edge Target is computed:")
code("""focal_px    = (image_width / 2) / tan(HFOV / 2)
square_px   = square_size_mm x focal_px / working_distance_mm
edge_target = round(k x square_px / 5) x 5     (clamped 15-400 px)    k = 1.4""")
box("NOTE", "A strategy never changes solver settings (OL Start, Max Passes, etc.) or validation "
    "tolerances. Your solver and tolerance settings are always preserved.")

# =========================================================================
part("Part 5 — Technical Reference")
section("Mandatory Focus Check")
P("Every number calibration reports is computed from corner positions. A soft lens moves corners — "
  "quietly, with a plausible RMS — so a calibration that fits its own data perfectly can still be subtly "
  "wrong. The focus gate catches this before capture begins.")
P("The screen asks for the board at a distance worked out from your plan and board, and the line at the "
  "bottom of the video says <b>too far</b>, <b>too close</b> or <b>good, press MEASURE</b>. A measurement "
  "only counts once the board's corners span enough of the frame — the share the board covers at the far "
  "end of its planned band (10% when there is no plan) — and the <b>good</b> hint appears exactly when "
  "they do.")
table(["Parameter", "Default", "When to change"], [
    ["Focus Check Required", "■ Enabled", "Disable only if focus has already been verified externally."],
    ["Focus Pass Merit", "60.0", "Raise to 85 for a controlled bench setup; lower only if the lens "
                                 "genuinely cannot reach it."],
    ["Focus Sharp σ px", "0.60", "LSF sigma that maps to merit 100. Leave at default unless you have a "
                                 "reference lens."],
    ["Focus Soft σ px", "2.00", "LSF sigma that maps to merit 0. Merit is linear between the two "
                                "endpoints."],
], [1.4, 1, 2.9])
section("Image Folders")
table(["Folder", "Contents", "When cleared"], [
    ["output\\raw\\", "Every frame the collector accepted, numbered raw_0000.png upward.",
     "At the start of each session"],
    ["output\\inliers\\", "Only the frames that survived outlier rejection, renumbered inlier_0000.png.",
     "Wiped and rewritten on every CALIB run"],
], [1.2, 2.8, 1.4])
P("Inliers are copied, not moved. In Upload mode your source folder is never modified.")
section("Session Archive — output\\ → sessions\\")
code("""session ends
  |- archive_session()
       |- new_session_dir()          # sessions\\<YYYYMMDD_HHMMSS>\\
       |- copy output\\raw\\*          # -> <session>\\raw\\
       |- copy validation_frontoplanar.png   (if captured)
       |- copy camera_params.xml             (only if calibration passed)
       |- copy calibration_plan.txt          (if a plan was used)
       |- copy focus_gate.png                (the last focus measurement)""")
bullets([
    "<b>Folder name</b> is the finish timestamp, e.g. 20261206_101530. If two sessions finish in the same "
    "second a -1, -2 … suffix is added.",
    "<b>Only the keepers are archived.</b> inliers\\ and dataset.npz are not copied.",
    "<b>Nothing produced, nothing archived</b> — no empty folders if you quit before any frame.",
    "<b>Stream mode is never archived.</b>",
    "sessions\\ sits next to output\\, in the CameraCalibration folder beside CameraCalibration.exe.",
])

# =========================================================================
part("Part 6 — Camera Streamer Tool")
P("The quickest honest test of a calibration: point the camera at something with straight edges and see "
  "whether they come out straight.")
section("Setup screen")
table(["Field", "Notes"], [
    ["Camera", "Pick your camera from the dropdown, same as the calibration tool."],
    ["Resolution (W×H)", "Auto-filled from the calibration file when you pick one."],
    ["Calibration file", "Pre-filled automatically with the newest calibration found (it looks in "
                         "CameraCalibration\\output\\, the program's folder, the current folder and your "
                         "home folder). Selecting a file reads it and fills in the resolution and "
                         "distortion model, and reports the saved RMS. Use Browse… for a calibration "
                         "file anywhere else."],
    ["Distortion Model", "Auto-filled from the file. Only change it if you know why."],
    ["Pixel Format", "YUYV or MJPEG, as in the calibration tool."],
], [1.3, 4])
section("The calibration file format (camera_params.xml)")
P("Written as OpenCV FileStorage XML, in the layout the downstream software expects:")
code("""<?xml version="1.0"?>
<opencv_storage>
<calibration_Time>"2026-12-06"</calibration_Time>
<numFrames>28</numFrames>
<image_Height>1200</image_Height>
<image_Width>1600</image_Width>
<isvalidIntrensic>1</isvalidIntrensic>
<Intrinsic type_id="opencv-matrix">
<rows>3</rows> <cols>3</cols> <dt>d</dt>
<data>
    6.1985451741850660e+02 0.0000000000000000e+00 8.0675547566092770e+02
    0.0000000000000000e+00 6.2057033761039180e+02 6.3715714392393480e+02
    0.0000000000000000e+00 0.0000000000000000e+00 1.0000000000000000e+00
</data>
</Intrinsic>
<Distortion_Fisheye ...>      4 x 1       </Distortion_Fisheye>
<Distortion_Coefficient ...>  n x 1       </Distortion_Coefficient>
<Mean_Reprojection_Error>0.2195074977346518</Mean_Reprojection_Error>
<isvalidExtrensic>0</isvalidExtrensic>
<Extrensic ...>               4 x 4 zeros </Extrensic>
<Fisheye>1</Fisheye>
<Calibration_Model>fisheye</Calibration_Model>
<HFOV>105.0</HFOV>  <VFOV>89.0</VFOV>
<Zactual_mm>500.0</Zactual_mm>
<Zestimated_mm>490.42442934663706</Zestimated_mm>
<scalefactor>1.0195250686555724</scalefactor>
</opencv_storage>""")
bullets([
    "numFrames is the number of images the calibration was computed from (the inliers).",
    "Distortion_Coefficient holds the model's coefficients; Distortion_Fisheye repeats them for fisheye "
    "and is zeros otherwise, with Fisheye 1 or 0.",
    "Numbers are written exactly as OpenCV writes them, so the file reads back bit-for-bit.",
])
P("The streamer also reads YAML calibrations (OpenCV FileStorage YAML, ROS camera_info, plain or "
  "scalars-only YAML). Your file is never modified.")
section("Stream window controls")
table(["Key", "Action"], [
    ["q", "Quit"],
    ["s", "Save a snapshot pair to output\\snapshots\\"],
    ["g", "Toggle reference grid — straight yellow lines to judge rectification against"],
    ["- / +", "Zoom, 1.1× per press (range 0.2×–5×)"],
    ["0", "Reset zoom to 1.00×"],
], [0.8, 4.5])
box("NOTE", "The corrected view uses K_new = K (the calibration's own matrix). No "
    "getOptimalNewCameraMatrix — that would pick its own output scale, making the two panes different "
    "sizes and the comparison meaningless. Zoom scales fx and fy only; cx and cy are left alone, so it "
    "magnifies about the optical axis rather than drifting.")

# =========================================================================

def footer(canvas, doc):
    canvas.saveState()
    canvas.setFont("Helvetica", 8)
    canvas.setFillColor(colors.HexColor(FOOT))
    canvas.drawCentredString(A4[0] / 2, 22, f"Camera Calibration Guide  \u2014  Page {doc.page}")
    canvas.restoreState()


doc = SimpleDocTemplate(OUT, pagesize=A4, leftMargin=64, rightMargin=64, topMargin=56,
                        bottomMargin=48, title="Camera Calibration \u2014 Calibration Tool & Streamer Guide",
                        author="Addverb Technologies",
                        subject="Camera calibration and streaming guide")
doc.build(story, onFirstPage=footer, onLaterPages=footer)
print("wrote", os.path.abspath(OUT))
