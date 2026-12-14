"""
Where the tool keeps its files.

output/, sessions/ and logs/ sit beside the program: beside the scripts when
run from source, beside CameraCalibration.exe when frozen. (Not beside the
frozen scripts themselves - those live in a temporary unpack folder that is
deleted on exit.)

If the .exe sits somewhere read-only, such as Program Files, the data falls
back to Documents\\<exe name> instead - Documents\\CameraCalibration or
Documents\\FocusCheck, so the two tools never share a working folder.
"""

import os
import sys

APP_NAME = "CameraCalibration"     # from source; frozen, the .exe's own name


def frozen() -> bool:
    return bool(getattr(sys, "frozen", False))


def resource_dir() -> str:
    """Read-only files shipped with the app (icons, the guide)."""
    if frozen():
        return getattr(sys, "_MEIPASS", os.path.dirname(sys.executable))
    return os.path.dirname(os.path.abspath(__file__))


def _writable(path: str) -> bool:
    try:
        os.makedirs(path, exist_ok=True)
        probe = os.path.join(path, ".write_test")
        with open(probe, "w") as f:
            f.write("")
        os.remove(probe)
        return True
    except OSError:
        return False


_data_dir = None


def data_dir() -> str:
    """Writable root holding output/, sessions/ and logs/."""
    global _data_dir
    if _data_dir is not None:
        return _data_dir
    if not frozen():
        _data_dir = os.path.dirname(os.path.abspath(__file__))
        return _data_dir
    here = os.path.dirname(os.path.abspath(sys.executable))
    if _writable(here):
        _data_dir = here
    else:
        docs = os.path.join(os.path.expanduser("~"), "Documents")
        name = os.path.splitext(os.path.basename(sys.executable))[0] or APP_NAME
        _data_dir = os.path.join(docs if os.path.isdir(docs) else os.path.expanduser("~"),
                                 name)
        os.makedirs(_data_dir, exist_ok=True)
    return _data_dir
