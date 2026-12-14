@echo off
rem Build CameraCalibration.exe into this folder (it writes output\, sessions\
rem and logs\ beside itself). Close any running copy first.
cd /d "%~dp0"
".venv\Scripts\python.exe" -m PyInstaller --noconfirm --log-level WARN --distpath . --workpath build\CameraCalibration CameraCalibration.spec
if errorlevel 1 (
    echo.
    echo Build failed. Is CameraCalibration.exe still running?
    pause
    exit /b 1
)
echo Built %~dp0CameraCalibration.exe
