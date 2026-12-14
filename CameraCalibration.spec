# PyInstaller spec for the single-file Windows build.
#
#   build.cmd
#   (= .venv\Scripts\pyinstaller --noconfirm --distpath . --workpath build CameraCalibration.spec)
#
# Output: CameraCalibration.exe in this folder, next to the output\, sessions\
# and logs\ folders it writes.

block_cipher = None

a = Analysis(
    ["desktop_app.py"],
    pathex=[],
    binaries=[],
    datas=[("assets/app.ico", "assets"), ("assets/app.png", "assets")],
    hiddenimports=[
        # Imported lazily inside functions, so the analysis can miss them.
        "calibration_tool", "setup_forms", "calib_planner", "focus_estimator",
        "win_camera", "app_paths",
        "pygrabber.dshow_graph", "comtypes", "comtypes.client",
    ],
    hookspath=[],
    runtime_hooks=[],
    # tkinter is only behind an optional import for the unused legacy GUI.
    excludes=["tkinter", "_tkinter", "matplotlib", "IPython", "pytest", "unittest.mock",
              "PySide6.QtNetwork", "PySide6.QtQml", "PySide6.QtQuick", "PySide6.QtSql",
              "PySide6.QtTest", "PySide6.QtOpenGL", "PySide6.QtPdf", "PySide6.QtSvg"],
    cipher=block_cipher,
    noarchive=False,
)
pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)

# ONEDIR=1 (set by build_installer.cmd): an .exe plus an _internal\ folder
# of dependencies, which the installer marks hidden. Starts faster than the
# single file, which unpacks itself to a temp folder on every launch.
import os
if os.environ.get("ONEDIR") == "1":
    exe = EXE(
        pyz,
        a.scripts,
        [],
        exclude_binaries=True,
        name="CameraCalibration",
        debug=False,
        strip=False,
        upx=False,
        console=False,
        icon="assets/app.ico",
    )
    coll = COLLECT(exe, a.binaries, a.datas, strip=False, upx=False, name="CameraCalibration")
else:
    exe = EXE(
        pyz,
        a.scripts,
        a.binaries,
        a.datas,
        [],
        name="CameraCalibration",
        debug=False,
        strip=False,
        upx=False,
        runtime_tmpdir=None,
        console=False,
        icon="assets/app.ico",
    )
