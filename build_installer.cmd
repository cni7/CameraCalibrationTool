@echo off
rem Build the Camera Calibration installer: installer\CameraCalibration_Setup_1.0.0.exe
rem
rem   1. one-folder build of the tool    -> installer\payload\CameraCalibration\
rem   2. zip it                          -> installer\payload.zip
rem   3. the setup wizard around the zip -> installer\CameraCalibration_Setup_1.0.0.exe
cd /d "%~dp0"
set PYI=".venv\Scripts\python.exe" -m PyInstaller --noconfirm --log-level WARN

if exist installer\payload rmdir /s /q installer\payload
set ONEDIR=1
%PYI% --distpath installer\payload --workpath build\onedir_CameraCalibration CameraCalibration.spec || goto :fail
set ONEDIR=

echo Zipping the payload...
".venv\Scripts\python.exe" -c "import shutil; shutil.make_archive(r'installer\payload', 'zip', r'installer\payload')" || goto :fail

pushd installer
"..\.venv\Scripts\python.exe" -m PyInstaller --noconfirm --log-level WARN --distpath . --workpath ..\build\setup Setup.spec || (popd & goto :fail)
popd
echo Built %~dp0installer\CameraCalibration_Setup_1.0.0.exe
exit /b 0

:fail
echo.
echo Installer build failed.
pause
exit /b 1
