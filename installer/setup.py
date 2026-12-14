"""
installer/setup.py
==================

Camera Calibration setup: installs CameraCalibration.exe under a directory the
user chooses:

    <install dir>\\
        CameraCalibration\\CameraCalibration.exe   (+ hidden _internal\\)
        Uninstall.ps1                              (hidden)

The tool writes output\\, sessions\\ and logs\\ beside its .exe. Reinstalling
over an existing install replaces the program and keeps that data.

Built by build_installer.cmd into one setup .exe that carries payload.zip (the
PyInstaller one-folder build). No third-party installer tooling.

    setup.exe                                  wizard
    setup.exe --silent --dir "D:\\Tools"        no UI (for testing / deployment)
"""

from __future__ import annotations

import argparse
import ctypes
import os
import shutil
import subprocess
import sys
import tempfile
import zipfile

APP_NAME = "Camera Calibration"
APP_VERSION = "1.0.0"
PUBLISHER = "Addverb"
UNINSTALL_KEY = r"Software\Microsoft\Windows\CurrentVersion\Uninstall\CameraCalibration"
TOOLS = (("CameraCalibration", "Camera Calibration"),)
DATA_DIRS = ("output", "sessions", "logs")      # never removed by setup or uninstall
FILE_ATTRIBUTE_HIDDEN = 0x2
CREATE_NO_WINDOW = 0x08000000


def resource(name: str) -> str:
    base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base, name)


def default_dir() -> str:
    # Per-user and writable without admin, so each tool can keep its data
    # beside itself.
    return os.path.join(os.environ.get("LOCALAPPDATA", os.path.expanduser("~")),
                        "Programs", APP_NAME)


def writable(path: str) -> bool:
    try:
        os.makedirs(path, exist_ok=True)
        probe = os.path.join(path, ".setup_write_test")
        with open(probe, "w") as f:
            f.write("")
        os.remove(probe)
        return True
    except OSError:
        return False


def running_tools() -> list[str]:
    out = []
    for exe, _label in TOOLS:
        try:
            r = subprocess.run(["tasklist", "/FI", f"IMAGENAME eq {exe}.exe", "/NH"],
                               capture_output=True, text=True, creationflags=CREATE_NO_WINDOW)
            if f"{exe}.exe".lower() in r.stdout.lower():
                out.append(f"{exe}.exe")
        except OSError:
            pass
    return out


def hide(path: str) -> None:
    try:
        attrs = ctypes.windll.kernel32.GetFileAttributesW(path)
        if attrs != -1:
            ctypes.windll.kernel32.SetFileAttributesW(path, attrs | FILE_ATTRIBUTE_HIDDEN)
    except Exception:
        pass


def _powershell(script: str) -> None:
    subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive",
                    "-ExecutionPolicy", "Bypass", "-Command", script],
                   check=True, capture_output=True, creationflags=CREATE_NO_WINDOW)


def _ps_str(s: str) -> str:
    return "'" + s.replace("'", "''") + "'"


def start_menu_dir() -> str:
    return os.path.join(os.environ["APPDATA"], r"Microsoft\Windows\Start Menu\Programs", APP_NAME)


def desktop_dir() -> str:
    try:
        buf = ctypes.create_unicode_buffer(260)
        ctypes.windll.shell32.SHGetFolderPathW(None, 0x0010, None, 0, buf)   # CSIDL_DESKTOPDIRECTORY
        if buf.value:
            return buf.value
    except Exception:
        pass
    return os.path.join(os.path.expanduser("~"), "Desktop")


UNINSTALL_PS1 = r'''# Camera Calibration uninstaller, written by setup. Removes the programs, the
# shortcuts and the Apps & features entry. output\, sessions\ and logs\ are kept.
param([switch]$Silent)
$ErrorActionPreference = 'SilentlyContinue'
Add-Type -AssemblyName System.Windows.Forms
$root = Split-Path -Parent $MyInvocation.MyCommand.Path
$tools = @(,@('CameraCalibration','Camera Calibration'))
$data = @('output','sessions','logs')

function Say($text, $buttons, $icon) {
    if ($Silent) { return 'Yes' }
    return [System.Windows.Forms.MessageBox]::Show($text, 'Uninstall Camera Calibration', $buttons, $icon)
}

if ((Say "Remove Camera Calibration from`n$root ?`n`nYour output, sessions and logs folders are kept." 'YesNo' 'Question') -ne 'Yes') { exit 1 }

$busy = @($tools | ForEach-Object { Get-Process -Name $_[0] -ErrorAction SilentlyContinue })
if ($busy) {
    Say "Close Camera Calibration first, then run the uninstaller again." 'OK' 'Warning' | Out-Null
    exit 2
}

foreach ($t in $tools) {
    $dir = Join-Path $root $t[0]
    Remove-Item -LiteralPath (Join-Path $dir ($t[0] + '.exe')) -Force
    Remove-Item -LiteralPath (Join-Path $dir '_internal') -Recurse -Force
    if ((Test-Path $dir) -and -not (Get-ChildItem -LiteralPath $dir -Force)) { Remove-Item -LiteralPath $dir -Force }
}
Remove-Item -LiteralPath '__START_MENU__' -Recurse -Force
foreach ($t in $tools) { Remove-Item -LiteralPath (Join-Path '__DESKTOP__' ($t[1] + '.lnk')) -Force }
Remove-Item -LiteralPath 'HKCU:\__UNINSTALL_KEY__' -Recurse -Force
Remove-Item -LiteralPath $MyInvocation.MyCommand.Path -Force
if (-not (Get-ChildItem -LiteralPath $root -Force)) { Remove-Item -LiteralPath $root -Force; $kept = $false } else { $kept = $true }

if ($kept) { Say "Camera Calibration was removed.`n`nYour data is still in:`n$root" 'OK' 'Information' | Out-Null }
else { Say "Camera Calibration was removed." 'OK' 'Information' | Out-Null }
exit 0
'''


class Installer:
    """The install itself, UI-free so --silent and the wizard share it."""

    def __init__(self, target: str, desktop: bool = True, start_menu: bool = True,
                 progress=None):
        self.target = os.path.abspath(target)
        self.desktop = desktop
        self.start_menu = start_menu
        self.progress = progress or (lambda frac, text: None)

    def run(self) -> None:
        busy = running_tools()
        if busy:
            raise RuntimeError(f"Close {' and '.join(busy)} first, then run setup again.")
        if not writable(self.target):
            raise PermissionError(f"Cannot write to {self.target}.")
        payload = resource("payload.zip")
        if not os.path.isfile(payload):
            raise FileNotFoundError("This setup is incomplete: payload.zip is missing.")

        # Replace the programs, keep the data.
        self.progress(0.0, "Removing the previous version...")
        for exe, _label in TOOLS:
            d = os.path.join(self.target, exe)
            for name in (f"{exe}.exe", "_internal"):
                p = os.path.join(d, name)
                if os.path.isdir(p):
                    shutil.rmtree(p)
                elif os.path.isfile(p):
                    os.remove(p)

        with zipfile.ZipFile(payload) as z:
            infos = z.infolist()
            total = sum(i.file_size for i in infos) or 1
            done = 0
            for i in infos:
                z.extract(i, self.target)
                done += i.file_size
                self.progress(0.02 + 0.9 * done / total,
                              f"Copying {i.filename.split('/')[0]} files...")

        for exe, _label in TOOLS:
            hide(os.path.join(self.target, exe, "_internal"))

        self.progress(0.94, "Creating shortcuts...")
        self._write_uninstaller()
        self._shortcuts()
        self._register()
        self.progress(1.0, "Done.")

    def _write_uninstaller(self) -> None:
        text = (UNINSTALL_PS1.replace("__START_MENU__", start_menu_dir())
                .replace("__DESKTOP__", desktop_dir())
                .replace("__UNINSTALL_KEY__", UNINSTALL_KEY))
        path = os.path.join(self.target, "Uninstall.ps1")
        if os.path.exists(path):
            ctypes.windll.kernel32.SetFileAttributesW(path, 0x80)    # normal, so it can be replaced
        with open(path, "w", encoding="utf-8-sig") as f:
            f.write(text)
        hide(path)

    def uninstall_command(self) -> str:
        return (f'powershell.exe -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden '
                f'-File "{os.path.join(self.target, "Uninstall.ps1")}"')

    def _shortcuts(self) -> None:
        links = []
        if self.start_menu:
            sm = start_menu_dir()
            os.makedirs(sm, exist_ok=True)
            for exe, label in TOOLS:
                links.append((os.path.join(sm, f"{label}.lnk"),
                              os.path.join(self.target, exe, f"{exe}.exe"), ""))
            links.append((os.path.join(sm, f"Uninstall {APP_NAME}.lnk"), "powershell.exe",
                          f'-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File '
                          f'"{os.path.join(self.target, "Uninstall.ps1")}"'))
        if self.desktop:
            for exe, label in TOOLS:
                links.append((os.path.join(desktop_dir(), f"{label}.lnk"),
                              os.path.join(self.target, exe, f"{exe}.exe"), ""))
        if not links:
            return
        lines = ["$sh = New-Object -ComObject WScript.Shell"]
        for lnk, target, args in links:
            icon = target if target.lower().endswith(".exe") and "powershell" not in target.lower() \
                else os.path.join(self.target, "CameraCalibration", "CameraCalibration.exe")
            workdir = os.path.dirname(target) if os.path.isabs(target) else self.target
            lines.append(f"$s = $sh.CreateShortcut({_ps_str(lnk)}); "
                         f"$s.TargetPath = {_ps_str(target)}; $s.Arguments = {_ps_str(args)}; "
                         f"$s.WorkingDirectory = {_ps_str(workdir)}; "
                         f"$s.IconLocation = {_ps_str(icon + ',0')}; $s.Save()")
        _powershell("\n".join(lines))

    def _register(self) -> None:
        import winreg
        size_kb = 0
        for dirpath, _dirs, files in os.walk(self.target):
            for fn in files:
                try:
                    size_kb += os.path.getsize(os.path.join(dirpath, fn)) // 1024
                except OSError:
                    pass
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, UNINSTALL_KEY) as k:
            for name, value in (("DisplayName", APP_NAME), ("DisplayVersion", APP_VERSION),
                                ("Publisher", PUBLISHER), ("InstallLocation", self.target),
                                ("DisplayIcon", os.path.join(self.target, "CameraCalibration",
                                                             "CameraCalibration.exe")),
                                ("UninstallString", self.uninstall_command())):
                winreg.SetValueEx(k, name, 0, winreg.REG_SZ, value)
            for name, value in (("NoModify", 1), ("NoRepair", 1), ("EstimatedSize", size_kb)):
                winreg.SetValueEx(k, name, 0, winreg.REG_DWORD, int(value))


# =========================================================================
# The wizard
# =========================================================================

def run_wizard(preset_dir: str | None) -> int:
    from PySide6.QtCore import Qt, QThread, Signal
    from PySide6.QtGui import QIcon
    from PySide6.QtWidgets import (QApplication, QCheckBox, QFileDialog, QHBoxLayout,
                                   QLabel, QLineEdit, QMessageBox, QProgressBar,
                                   QPushButton, QStackedWidget, QVBoxLayout, QWidget)

    BG, PANEL, PANEL2, LINE = "#0f1115", "#171a21", "#1e222b", "#2a2f3a"
    FG, MUTED, ACCENT, ACCENT2, ERR = "#e6e9ef", "#9aa3b2", "#4CAF50", "#3F51B5", "#e05a5a"
    style = f"""
    * {{ font-family: "Segoe UI"; font-size: 10pt; color: {FG}; }}
    QWidget#root {{ background: {PANEL}; }}
    QLineEdit {{ background: {PANEL2}; border: 1px solid {LINE}; border-radius: 6px; padding: 7px 9px; }}
    QLineEdit:focus {{ border-color: {ACCENT2}; }}
    QPushButton {{ background: {PANEL2}; border: 1px solid {LINE}; border-radius: 6px; padding: 7px 18px; }}
    QPushButton:hover {{ border-color: #3a4150; }}
    QPushButton:disabled {{ color: #5a6170; }}
    QPushButton#primary {{ background: {ACCENT}; border-color: {ACCENT}; color: white; font-weight: 600; }}
    QPushButton#primary:hover {{ background: #57b95b; }}
    QPushButton#primary:disabled {{ background: {PANEL2}; border-color: {LINE}; color: #5a6170; }}
    QCheckBox::indicator {{ width: 15px; height: 15px; border: 1px solid {LINE}; border-radius: 3px; background: {PANEL2}; }}
    QCheckBox::indicator:checked {{ background: {ACCENT}; border-color: {ACCENT}; }}
    QProgressBar {{ background: {PANEL2}; border: 1px solid {LINE}; border-radius: 5px; height: 14px; text-align: center; }}
    QProgressBar::chunk {{ background: {ACCENT}; border-radius: 4px; }}
    """

    class Worker(QThread):
        step = Signal(float, str)
        failed = Signal(str, bool)          # message, needs admin

        def __init__(self, inst: Installer):
            super().__init__()
            self.inst = inst
            inst.progress = lambda f, t: self.step.emit(f, t)

        def run(self):
            try:
                self.inst.run()
            except PermissionError as e:
                self.failed.emit(str(e), True)
            except Exception as e:
                self.failed.emit(str(e), False)

    app = QApplication(sys.argv)
    app.setStyle("Fusion")
    app.setStyleSheet(style)
    icon = QIcon(resource("app.ico"))
    app.setWindowIcon(icon)

    win = QWidget()
    win.setObjectName("root")
    win.setWindowTitle(f"{APP_NAME} {APP_VERSION} Setup")
    win.setFixedSize(640, 440)
    outer = QVBoxLayout(win)
    outer.setContentsMargins(28, 24, 28, 20)

    def h(text, size=15):
        lb = QLabel(text)
        lb.setStyleSheet(f"font-size:{size}pt; font-weight:600;")
        return lb

    def p(text, color=MUTED):
        lb = QLabel(text)
        lb.setWordWrap(True)
        lb.setStyleSheet(f"color:{color};")
        return lb

    pages = QStackedWidget()
    outer.addWidget(pages, 1)

    # 1. welcome
    w1 = QWidget()
    l1 = QVBoxLayout(w1)
    l1.addWidget(h(f"Welcome to {APP_NAME}"))
    l1.addSpacing(6)
    l1.addWidget(p("This installs Camera Calibration: the camera calibration tool and the "
                   "camera streamer."))
    l1.addSpacing(10)
    l1.addWidget(p("It keeps its output, sessions and logs in its own folder. "
                   "Installing over an earlier version keeps that data."))
    l1.addStretch(1)
    pages.addWidget(w1)

    # 2. location + options
    w2 = QWidget()
    l2 = QVBoxLayout(w2)
    l2.addWidget(h("Choose the install folder"))
    l2.addSpacing(6)
    l2.addWidget(p("The program, and the sessions it records, go in this folder."))
    row = QHBoxLayout()
    path_edit = QLineEdit(preset_dir or default_dir())
    browse = QPushButton("Browse\u2026")
    row.addWidget(path_edit, 1)
    row.addWidget(browse)
    l2.addLayout(row)
    layout_note = p("")
    l2.addWidget(layout_note)
    l2.addSpacing(8)
    cb_desktop = QCheckBox("Create a desktop shortcut")
    cb_desktop.setChecked(True)
    cb_start = QCheckBox("Create Start menu shortcuts")
    cb_start.setChecked(True)
    l2.addWidget(cb_desktop)
    l2.addWidget(cb_start)
    l2.addStretch(1)
    try:
        need_mb = sum(i.file_size for i in zipfile.ZipFile(resource("payload.zip")).infolist()) / 1e6
    except Exception:
        need_mb = 0
    l2.addWidget(p(f"Space required: about {need_mb:.0f} MB" if need_mb else ""))
    pages.addWidget(w2)

    def update_note():
        d = path_edit.text().strip()
        existing = any(os.path.isfile(os.path.join(d, e, f"{e}.exe")) for e, _ in TOOLS)
        text = f"Installs to:\n{d}\\CameraCalibration\\"
        if existing:
            text += "\nAn earlier install is here. It will be updated; its sessions are kept."
        layout_note.setText(text)

    path_edit.textChanged.connect(update_note)
    update_note()

    def pick():
        d = QFileDialog.getExistingDirectory(win, "Install folder", path_edit.text())
        if d:
            d = os.path.normpath(d)
            # Picking an empty parent such as D:\ means "put it here", so add our name.
            if not os.path.basename(d) or (os.path.isdir(d) and os.listdir(d)
                                           and not os.path.isdir(os.path.join(d, "CameraCalibration"))):
                d = os.path.join(d, APP_NAME)
            path_edit.setText(d)

    browse.clicked.connect(pick)

    # 3. installing
    w3 = QWidget()
    l3 = QVBoxLayout(w3)
    l3.addWidget(h("Installing"))
    l3.addSpacing(10)
    status = p("Preparing...")
    bar = QProgressBar()
    bar.setRange(0, 1000)
    bar.setTextVisible(False)
    l3.addWidget(status)
    l3.addWidget(bar)
    l3.addStretch(1)
    pages.addWidget(w3)

    # 4. finished
    w4 = QWidget()
    l4 = QVBoxLayout(w4)
    l4.addWidget(h("Setup is complete"))
    l4.addSpacing(6)
    done_text = p("", FG)
    l4.addWidget(done_text)
    l4.addSpacing(8)
    cb_launch = QCheckBox("Start Camera Calibration")
    cb_open = QCheckBox("Open the install folder")
    for cb in (cb_launch, cb_open):
        l4.addWidget(cb)
    l4.addStretch(1)
    pages.addWidget(w4)

    # buttons
    btns = QHBoxLayout()
    b_cancel = QPushButton("Cancel")
    b_back = QPushButton("< Back")
    b_next = QPushButton("Next >")
    b_next.setObjectName("primary")
    btns.addWidget(b_cancel)
    btns.addStretch(1)
    btns.addWidget(b_back)
    btns.addWidget(b_next)
    outer.addLayout(btns)

    state = {"worker": None, "target": None}

    def show(i):
        pages.setCurrentIndex(i)
        b_back.setVisible(i == 1)
        b_cancel.setVisible(i in (0, 1))
        b_next.setEnabled(i != 2)
        b_next.setText({1: "Install", 3: "Finish"}.get(i, "Next >"))

    def relaunch_as_admin(target):
        exe = sys.executable
        args = f'--dir "{target}"'
        if not getattr(sys, "frozen", False):
            args = f'"{os.path.abspath(__file__)}" ' + args
        r = ctypes.windll.shell32.ShellExecuteW(None, "runas", exe, args, None, 1)
        if r > 32:
            app.quit()

    def failed(msg, needs_admin):
        show(1)
        if needs_admin:
            ans = QMessageBox.question(
                win, "Folder needs administrator rights",
                f"{msg}\n\nRestart setup as administrator to install there? "
                f"(Or choose a folder you can write to, such as the default.)\n\n"
                f"Note: a folder you need admin rights for is also one the programs "
                f"cannot save sessions in, so they will use Documents instead.")
            if ans == QMessageBox.Yes:
                relaunch_as_admin(state["target"])
        else:
            QMessageBox.warning(win, "Setup could not finish", msg)

    def installed():
        t = state["target"]
        done_text.setText(f"{APP_NAME} is installed in\n{t}")
        cb_launch.setChecked(True)
        show(3)

    def start_install():
        target = os.path.abspath(os.path.expandvars(path_edit.text().strip()))
        if not path_edit.text().strip():
            QMessageBox.warning(win, "Choose a folder", "Enter or browse to an install folder.")
            return
        state["target"] = target
        inst = Installer(target, cb_desktop.isChecked(), cb_start.isChecked())
        worker = Worker(inst)
        worker.step.connect(lambda f, t: (bar.setValue(int(f * 1000)), status.setText(t)))
        worker.failed.connect(failed)
        worker.finished.connect(lambda: pages.currentIndex() == 2 and installed())
        state["worker"] = worker
        show(2)
        worker.start()

    def next_clicked():
        i = pages.currentIndex()
        if i == 0:
            show(1)
        elif i == 1:
            start_install()
        elif i == 3:
            t = state["target"]
            if cb_launch.isChecked():
                os.startfile(os.path.join(t, "CameraCalibration", "CameraCalibration.exe"))
            if cb_open.isChecked():
                os.startfile(t)
            app.quit()

    b_next.clicked.connect(next_clicked)
    b_back.clicked.connect(lambda: show(0))
    b_cancel.clicked.connect(app.quit)
    show(1 if preset_dir else 0)
    win.show()
    if preset_dir:                      # relaunched as admin: carry straight on
        start_install()
    return app.exec()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", help="install folder")
    ap.add_argument("--silent", action="store_true", help="install without the wizard")
    ap.add_argument("--no-shortcuts", action="store_true")
    args = ap.parse_args()
    if args.silent:
        target = args.dir or default_dir()
        try:
            Installer(target, not args.no_shortcuts, not args.no_shortcuts).run()
        except Exception as e:
            log = os.path.join(tempfile.gettempdir(), "CameraCalibration_setup.log")
            with open(log, "w", encoding="utf-8") as f:
                f.write(f"{type(e).__name__}: {e}\n")
            return 1
        return 0
    return run_wizard(args.dir)


if __name__ == "__main__":
    sys.exit(main())
