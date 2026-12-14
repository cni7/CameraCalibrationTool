"""
Draw assets/app.ico: a checkerboard tile behind a camera lens.

    python tools/make_icon.py
"""
import os
import sys

from PySide6.QtCore import QRectF, Qt
from PySide6.QtGui import QColor, QGuiApplication, QImage, QPainter, QPainterPath, QPen

HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(HERE, "..", "assets", "app.ico")


def draw(size: int) -> QImage:
    img = QImage(size, size, QImage.Format_ARGB32)
    img.fill(Qt.transparent)
    p = QPainter(img)
    p.setRenderHint(QPainter.Antialiasing, True)
    s = size / 256.0

    tile = QPainterPath()
    tile.addRoundedRect(QRectF(8 * s, 8 * s, 240 * s, 240 * s), 52 * s, 52 * s)
    p.fillPath(tile, QColor("#171a21"))
    p.setClipPath(tile)
    cell = 240 * s / 6
    for r in range(6):
        for c in range(6):
            if (r + c) % 2 == 0:
                p.fillRect(QRectF(8 * s + c * cell, 8 * s + r * cell, cell, cell), QColor("#262b36"))
    p.setClipping(False)

    cx = cy = 128 * s
    for rad, col in ((86, "#3F51B5"), (66, "#0f1115"), (50, "#4CAF50"), (26, "#0f1115")):
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(col))
        p.drawEllipse(QRectF(cx - rad * s, cy - rad * s, 2 * rad * s, 2 * rad * s))
    p.setBrush(QColor(255, 255, 255, 200))
    p.drawEllipse(QRectF(cx - 40 * s, cy - 40 * s, 16 * s, 16 * s))
    p.setPen(QPen(QColor("#e6e9ef"), max(1.0, 6 * s)))
    p.setBrush(Qt.NoBrush)
    p.drawEllipse(QRectF(cx - 86 * s, cy - 86 * s, 172 * s, 172 * s))
    p.end()
    return img


if __name__ == "__main__":
    app = QGuiApplication(sys.argv)
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    # Qt's ICO writer stores one image per file, so write the largest; Windows
    # scales it down for the taskbar and title bar.
    ok = draw(256).save(OUT, "ICO")
    draw(256).save(os.path.join(os.path.dirname(OUT), "app.png"))
    print("wrote" if ok else "FAILED", os.path.abspath(OUT))
