# Camera Calibration

[![Build](https://github.com/cni7/CameraCalibrationTool/actions/workflows/build.yml/badge.svg)](https://github.com/cni7/CameraCalibrationTool/actions/workflows/build.yml)

Windows desktop tool for camera intrinsic calibration (checkerboard, ArUco, ChArUco or AprilTag
board), with a Camera Streamer. The full user guide is
[Camera_CalibrationTool_Guide.pdf](Camera_CalibrationTool_Guide.pdf).

## Download

Take `CameraCalibration_Setup_<version>.exe` from the
[latest release](https://github.com/cni7/CameraCalibrationTool/releases/latest), check it against
its `.sha256` file, and run it. No admin rights are needed for the default install folder.

## How it is built

GitHub Actions ([.github/workflows/build.yml](.github/workflows/build.yml)) runs on a Windows
machine for every push and pull request:

1. installs the pinned packages from `requirements-build.txt` into `.venv`
2. runs `tools/selftest.py` (every module imports; all four board types are detected)
3. `build.cmd` → `CameraCalibration.exe` (PyInstaller, one file)
4. `build_installer.cmd` → `installer/CameraCalibration_Setup_<version>.exe`
5. `tools/make_guide_pdf.py` → the PDF guide

The results, with SHA-256 checksums, are attached to the run under **Artifacts**.

## Making a release

1. Set the version in `installer/Setup.spec` (`name="CameraCalibration_Setup_X.Y.Z"`) and in
   `build_installer.cmd`, commit and push.
2. Tag that commit and push the tag:

   ```
   git tag vX.Y.Z
   git push origin vX.Y.Z
   ```

The workflow builds again and publishes a GitHub release `vX.Y.Z` with the installer, the
standalone exe, the PDF and their checksums. It refuses a tag that does not match the version in
`installer/Setup.spec`.

## Building locally

```
python -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements-build.txt
build.cmd             & rem CameraCalibration.exe
build_installer.cmd   & rem installer\CameraCalibration_Setup_<version>.exe
.venv\Scripts\python.exe tools\make_guide_pdf.py
```
