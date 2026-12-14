# PyInstaller spec for the Camera Calibration setup .exe. Run by build_installer.cmd,
# which first builds installer\payload.zip (the one-folder build).

block_cipher = None

a = Analysis(
    ["setup.py"],
    pathex=[],
    binaries=[],
    datas=[("payload.zip", "."), ("../assets/app.ico", ".")],
    hiddenimports=[],
    hookspath=[],
    runtime_hooks=[],
    # The wizard needs Qt widgets and the standard library only.
    excludes=["cv2", "numpy", "yaml", "tkinter", "_tkinter", "matplotlib", "pygrabber",
              "comtypes", "PySide6.QtNetwork", "PySide6.QtQml", "PySide6.QtQuick",
              "PySide6.QtSql", "PySide6.QtTest", "PySide6.QtOpenGL", "PySide6.QtPdf",
              "PySide6.QtSvg"],
    cipher=block_cipher,
    noarchive=False,
)
pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name="CameraCalibration_Setup_1.0.0",
    debug=False,
    strip=False,
    upx=False,
    runtime_tmpdir=None,
    console=False,
    icon="../assets/app.ico",
)
