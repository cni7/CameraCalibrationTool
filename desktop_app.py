"""
desktop_app.py
==============

The Windows desktop front end. Replaces display_server.py + static/index.html:
the same screens, drawn with Qt in a local window instead of a browser.

    python desktop_app.py            # runs the real tool
    python desktop_app.py --demo     # synthetic frames, no camera

Architecture
------------
    main thread       : Qt event loop (this window)
    "pipeline" thread : calibration_tool.main(), the blocking loop
    ui_bridge.bridge  : the only thing the two share

The window is the bridge's client. A timer polls bridge.snapshot() for frames
and bridge.read_control() for control messages (dialogs, forms, choosers,
toasts, log lines, coverage state, results), and answers with post_key(),
post_mouse() and resolve() - exactly what the WebSocket used to carry.
"""

from __future__ import annotations

import argparse
import html
import os
import sys
import threading
import time
import traceback

import numpy as np
from PySide6.QtCore import Qt, QTimer, QRectF, QPointF, QSize
from PySide6.QtGui import (QColor, QFont, QFontDatabase, QGuiApplication, QIcon,
                           QImage, QKeyEvent, QPainter, QPainterPath, QPen, QPixmap)
from PySide6.QtWidgets import (QApplication, QCheckBox, QComboBox, QDialog,
                               QDockWidget, QFileDialog, QFrame, QGraphicsOpacityEffect, QGridLayout,
                               QHBoxLayout, QLabel, QLineEdit, QMainWindow,
                               QPushButton, QScrollArea, QSizePolicy, QTextEdit,
                               QVBoxLayout, QWidget)

from ui_bridge import bridge

APP_TITLE = "Camera Calibration"
FOCUS_TITLE = "Focus Check"

# ---------------------------------------------------------------- palette
# Same tokens the browser UI used, so the look carries over.
BG, PANEL, PANEL2, LINE = "#0f1115", "#171a21", "#1e222b", "#2a2f3a"
FG, MUTED, ACCENT, ACCENT2 = "#e6e9ef", "#9aa3b2", "#4CAF50", "#3F51B5"
WARN, ERR, GOOD = "#e0a63a", "#e05a5a", "#7ee08a"
MONO = "Consolas"

STYLE = f"""
* {{ font-family: "Segoe UI"; font-size: 10pt; color: {FG}; }}
QMainWindow, QWidget#root {{ background: {BG}; }}
QWidget#header {{ background: {PANEL}; border-bottom: 1px solid {LINE}; }}
QLabel#appTitle {{ font-size: 11.5pt; font-weight: 600; }}
QLabel.pill, QLabel[pill="true"] {{
    background: {PANEL2}; border: 1px solid {LINE}; border-radius: 11px;
    padding: 3px 11px; color: {MUTED}; font-size: 9pt; }}
QWidget#stage {{ background: #0b0d11; }}
QDockWidget {{ color: {MUTED}; titlebar-close-icon: none; }}
QDockWidget::title {{ background: {PANEL}; padding: 8px 12px; text-align: left;
    border-bottom: 1px solid {LINE}; }}
QWidget.panelBody, QWidget[panelBody="true"] {{ background: {PANEL}; }}
QScrollArea {{ border: none; background: transparent; }}
QScrollArea > QWidget > QWidget {{ background: transparent; }}
QScrollBar:vertical {{ background: {PANEL}; width: 10px; margin: 0; }}
QScrollBar::handle:vertical {{ background: {LINE}; border-radius: 5px; min-height: 30px; }}
QScrollBar::add-line, QScrollBar::sub-line {{ height: 0; }}
QTextEdit {{ background: {PANEL}; border: 1px solid {LINE}; border-radius: 8px;
    font-family: {MONO}; font-size: 9.5pt; color: {MUTED}; padding: 8px; }}
QLineEdit, QComboBox {{
    background: {PANEL2}; border: 1px solid {LINE}; border-radius: 6px;
    padding: 6px 9px; selection-background-color: {ACCENT2}; }}
QLineEdit:focus, QComboBox:focus {{ border-color: {ACCENT2}; }}
QComboBox::drop-down {{ border: none; width: 22px; }}
QComboBox QAbstractItemView {{ background: {PANEL2}; border: 1px solid {LINE};
    selection-background-color: {ACCENT2}; }}
QPushButton {{
    background: {PANEL2}; border: 1px solid {LINE}; border-radius: 6px;
    padding: 7px 16px; }}
QPushButton:hover {{ border-color: #3a4150; }}
QPushButton:pressed {{ background: {LINE}; }}
QPushButton[primary="true"] {{ background: {ACCENT}; border-color: {ACCENT};
    color: white; font-weight: 600; }}
QPushButton[primary="true"]:hover {{ background: #57b95b; }}
QPushButton[choice="true"] {{ text-align: left; padding: 14px 18px; }}
QCheckBox::indicator {{ width: 15px; height: 15px; border: 1px solid {LINE};
    border-radius: 3px; background: {PANEL2}; }}
QCheckBox::indicator:checked {{ background: {ACCENT}; border-color: {ACCENT}; }}
QDialog {{ background: {PANEL}; }}
QToolTip {{ background: {PANEL2}; color: {FG}; border: 1px solid {LINE}; }}
QStatusBar {{ background: {PANEL}; border-top: 1px solid {LINE}; color: {MUTED};
    font-family: {MONO}; font-size: 8.5pt; }}
"""


def esc(s) -> str:
    return html.escape("" if s is None else str(s))


def line_class(l: str) -> str:
    """Colour a pipeline line the way the browser console did."""
    if "❌" in l:
        return ERR
    if "✅" in l:
        return GOOD
    if "MOST LIKELY CAUSE" in l or "Specific failures" in l or "[!]" in l:
        return WARN
    s = l.lstrip()
    if s.startswith(("---", "[", "Pass ", "Final ")):
        return FG
    return MUTED


def report_html(lines) -> str:
    out = []
    for l in lines or []:
        c = MUTED
        if "❌" in l:
            c = ERR
        elif "✅" in l:
            c = GOOD
        elif ("MOST LIKELY CAUSE" in l or "Specific failures" in l
              or l.lstrip().startswith(("[!]", "- "))):
            c = WARN
        out.append(f'<span style="color:{c}">{esc(l)}</span>')
    return "<br>".join(out)


def pct(x) -> int:
    try:
        return int(round(100 * max(0.0, min(1.0, float(x or 0)))))
    except (TypeError, ValueError):
        return 0


def _label(text="", color=MUTED, size=None, bold=False, mono=False, wrap=False) -> QLabel:
    lb = QLabel(text)
    css = f"color:{color};"
    if size:
        css += f"font-size:{size}pt;"
    if bold:
        css += "font-weight:600;"
    if mono:
        css += f"font-family:{MONO};"
    lb.setStyleSheet(css)
    lb.setWordWrap(wrap)
    return lb


def _pill(text="") -> QLabel:
    lb = QLabel(text)
    lb.setProperty("pill", True)
    return lb


def _button(text, primary=False) -> QPushButton:
    b = QPushButton(text)
    if primary:
        # Inline rather than a [primary] selector: a dialog's default button
        # gets Fusion's own default-button frame, which wins over the sheet.
        b.setStyleSheet(f"QPushButton{{background:{ACCENT}; border:1px solid {ACCENT};"
                        f"color:white; font-weight:600;}}"
                        f"QPushButton:hover{{background:#57b95b;}}")
    b.setCursor(Qt.PointingHandCursor)
    return b


def _section_title(text) -> QLabel:
    lb = QLabel(text.upper())
    lb.setStyleSheet(f"color:{MUTED}; font-size:8pt; letter-spacing:1.5px;"
                     f"margin-top:10px;")
    return lb


# =========================================================================
# Video
# =========================================================================

class VideoView(QWidget):
    """One pipeline 'window': the latest frame, letterboxed, clickable."""

    def __init__(self, name: str, parent=None):
        super().__init__(parent)
        self.name = name
        self.image: QImage | None = None
        self._buf = None                  # keeps the numpy data alive for QImage
        self.native = (0, 0)
        self.setMinimumSize(320, 240)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.setFocusPolicy(Qt.StrongFocus)
        self.setCursor(Qt.CrossCursor)

    def set_frame(self, bgr: np.ndarray, w: int, h: int):
        bgr = np.ascontiguousarray(bgr)
        fh, fw = bgr.shape[:2]
        self._buf = bgr
        self.image = QImage(bgr.data, fw, fh, bgr.strides[0], QImage.Format_BGR888)
        self.native = (w, h)
        self.update()

    def _target(self) -> QRectF:
        if self.image is None:
            return QRectF()
        iw, ih = self.image.width(), self.image.height()
        W, H = self.width() - 2, self.height() - 2
        s = min(W / iw, H / ih)
        tw, th = iw * s, ih * s
        return QRectF((self.width() - tw) / 2, (self.height() - th) / 2, tw, th)

    def paintEvent(self, _ev):
        p = QPainter(self)
        p.fillRect(self.rect(), QColor("#0b0d11"))
        if self.image is None:
            p.setPen(QColor(MUTED))
            p.drawText(self.rect(), Qt.AlignCenter, "Waiting for frames…")
            return
        p.setRenderHint(QPainter.SmoothPixmapTransform, True)
        r = self._target()
        p.drawImage(r, self.image)
        p.setPen(QPen(QColor(LINE), 1))
        p.drawRect(r.adjusted(-0.5, -0.5, 0.5, 0.5))

    def mousePressEvent(self, ev):
        r = self._target()
        if r.isEmpty() or not r.contains(ev.position()):
            return
        self.setFocus()
        u = (ev.position().x() - r.left()) / r.width()
        v = (ev.position().y() - r.top()) / r.height()
        # 1 = cv2.EVENT_LBUTTONDOWN, 2 = cv2.EVENT_RBUTTONDOWN
        bridge.post_mouse(self.name, u, v, 2 if ev.button() == Qt.RightButton else 1)


# =========================================================================
# Side panels
# =========================================================================

class Bar(QWidget):
    """A thin horizontal bar: blue while filling, green when full."""

    def __init__(self, height=12, parent=None):
        super().__init__(parent)
        self.value = 0
        self.setFixedHeight(height)
        self.setMinimumWidth(60)

    def set_value(self, v: int):
        if v != self.value:
            self.value = v
            self.update()

    def paintEvent(self, _ev):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        r = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        path = QPainterPath()
        path.addRoundedRect(r, 3, 3)
        p.fillPath(path, QColor(PANEL2))
        p.setPen(QPen(QColor(LINE), 1))
        p.drawPath(path)
        if self.value > 0:
            fill = QRectF(r.left(), r.top(), r.width() * self.value / 100.0, r.height())
            fp = QPainterPath()
            fp.addRoundedRect(fill, 3, 3)
            p.fillPath(fp, QColor(ACCENT if self.value >= 100 else ACCENT2))


class BarRow(QWidget):
    def __init__(self, label_width=46, bar_height=12, small=False, parent=None):
        super().__init__(parent)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 2, 0, 2)
        lay.setSpacing(8)
        self.name = _label("", FG if not small else MUTED, 8.5 if small else 9.5, mono=small)
        self.name.setFixedWidth(label_width)
        self.bar = Bar(bar_height)
        self.val = _label("", FG, 8.5 if small else 9, mono=True)
        self.val.setFixedWidth(40)
        self.val.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        lay.addWidget(self.name)
        lay.addWidget(self.bar, 1)
        lay.addWidget(self.val)

    def set(self, name: str, v: int):
        self.name.setText(name)
        self.bar.set_value(v)
        colour = ACCENT if v >= 100 else (ERR if v == 0 else FG)
        self.val.setStyleSheet(f"color:{colour}; font-family:{MONO}; font-size:8.5pt;")
        self.val.setText(f"{v}%")


class BarList(QWidget):
    """A list of BarRows that is updated in place rather than rebuilt."""

    def __init__(self, label_width=46, bar_height=12, small=False, parent=None):
        super().__init__(parent)
        self.lay = QVBoxLayout(self)
        self.lay.setContentsMargins(0, 0, 0, 0)
        self.lay.setSpacing(1)
        self.rows: list[BarRow] = []
        self.args = (label_width, bar_height, small)
        self.empty = _label("no views yet", MUTED, 8.5)
        self.lay.addWidget(self.empty)

    def set(self, items: list[tuple[str, int]]):
        while len(self.rows) < len(items):
            row = BarRow(*self.args)
            self.rows.append(row)
            self.lay.addWidget(row)
        for i, row in enumerate(self.rows):
            if i < len(items):
                row.set(*items[i])
                row.show()
            else:
                row.hide()
        self.empty.setVisible(not items)


class KV(QWidget):
    def __init__(self, key: str, parent=None):
        super().__init__(parent)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 2, 0, 2)
        self.k = _label(key, MUTED, 9)
        self.v = _label("-", FG, 9, mono=True)
        self.v.setTextFormat(Qt.RichText)
        self.v.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        lay.addWidget(self.k)
        lay.addStretch(1)
        lay.addWidget(self.v)

    def set(self, html_text: str):
        self.v.setText(html_text)


class LiveCell(QFrame):
    def __init__(self, key: str, parent=None):
        super().__init__(parent)
        self.setStyleSheet(f"QFrame{{background:{PANEL2}; border:1px solid {LINE};"
                           f"border-radius:7px;}} QLabel{{border:none;background:transparent;}}")
        lay = QVBoxLayout(self)
        lay.setContentsMargins(8, 6, 8, 6)
        lay.setSpacing(0)
        k = _label(key, MUTED, 7.5)
        k.setAlignment(Qt.AlignCenter)
        self.v = _label("--", FG, 15, mono=True)
        self.v.setAlignment(Qt.AlignCenter)
        lay.addWidget(k)
        lay.addWidget(self.v)


class CoveragePanel(QWidget):
    ORDER = ["Grid", "Edge", "Dist", "Pitch", "Yaw"]

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setProperty("panelBody", True)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(14, 10, 14, 14)
        self.bars = BarList(label_width=46, bar_height=14)
        self.bars.empty.setText("waiting…")
        lay.addWidget(self.bars)
        line = QFrame()
        line.setFixedHeight(1)
        line.setStyleSheet(f"background:{LINE};")
        lay.addSpacing(6)
        lay.addWidget(line)
        row = QHBoxLayout()
        self.collected = _label("", MUTED, 9.5)
        self.collected.setTextFormat(Qt.RichText)
        self.badge = _label("collecting", MUTED, 8)
        row.addWidget(self.collected)
        row.addStretch(1)
        row.addWidget(self.badge)
        lay.addLayout(row)

    def render(self, s: dict):
        p = s.get("progress") or {}
        self.bars.set([(k, pct(p[k])) for k in self.ORDER if k in p])
        # Red until the minimum image count is reached, then green.
        n, need = s.get("collected", 0), s.get("min_images")
        short = isinstance(need, (int, float)) and n < need
        colour = ERR if short else (GOOD if need is not None else FG)
        self.collected.setText(f"<span style='color:{colour}'>Collected <b>{n}</b> / "
                               f"{'-' if need is None else need}</span>")
        ready = bool(s.get("ready"))
        self.badge.setText("ready" if ready else "collecting")
        self.badge.setStyleSheet(
            f"padding:2px 8px; border-radius:9px; font-size:8pt;"
            + (f"color:{GOOD}; background:#12301a; border:1px solid #2c5c36;" if ready else
               f"color:{MUTED}; background:{PANEL2}; border:1px solid {LINE};"))


class MetricsPanel(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setProperty("panelBody", True)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(14, 10, 14, 14)
        lay.setSpacing(2)

        live = QHBoxLayout()
        live.setSpacing(8)
        self.c_pitch, self.c_yaw, self.c_dist = LiveCell("PITCH"), LiveCell("YAW"), LiveCell("DIST")
        for c in (self.c_pitch, self.c_yaw, self.c_dist):
            live.addWidget(c)
        lay.addLayout(live)
        self.status = _label("", MUTED, 9)
        self.status.setAlignment(Qt.AlignCenter)
        lay.addSpacing(6)
        lay.addWidget(self.status)

        self.board_title = _section_title("Board")
        self.k_pattern, self.k_square, self.k_print = KV("pattern"), KV("square"), KV("print size")
        for w in (self.board_title, self.k_pattern, self.k_square, self.k_print):
            lay.addWidget(w)

        self.t_pitch = _section_title("Pitch bins")
        self.b_pitch = BarList(74, 10, small=True)
        self.t_yaw = _section_title("Yaw bins")
        self.b_yaw = BarList(74, 10, small=True)
        self.t_dist = _section_title("Distance bins")
        self.b_dist = BarList(74, 10, small=True)
        for w in (self.t_pitch, self.b_pitch, self.t_yaw, self.b_yaw, self.t_dist, self.b_dist):
            lay.addWidget(w)

        lay.addWidget(_section_title("Grid & edges"))
        self.k_slots, self.k_short = KV("view-slots"), KV("cells short")
        self.k_gaps, self.k_target = KV("edge gaps px"), KV("edge target")
        for w in (self.k_slots, self.k_short, self.k_gaps, self.k_target):
            lay.addWidget(w)
        lay.addStretch(1)

    def render(self, s: dict):
        L = s.get("live") or {}

        def sgn(x, suf=""):
            if x is None:
                return "--"
            return ("+" if x > 0 else "") + f"{x:.0f}{suf}"

        self.c_pitch.v.setText(sgn(L.get("pitch"), "°"))
        self.c_yaw.v.setText(sgn(L.get("yaw"), "°"))
        d = L.get("dist_m")
        self.c_dist.v.setText("--" if d is None else f"{d:.2f} m")

        if not s.get("detected"):
            self.status.setText("NO BOARD")
            self.status.setStyleSheet(self._status_css(MUTED, LINE))
            self.status.show()
        elif s.get("hold_still"):
            self.status.setText("HOLD STILL")
            self.status.setStyleSheet(self._status_css(WARN, "#5a4520"))
            self.status.show()
        else:
            self.status.hide()

        bd = s.get("board") or {}
        has_board = bool(bd.get("cols"))
        for w in (self.board_title, self.k_pattern, self.k_square, self.k_print):
            w.setVisible(has_board)
        if has_board:
            pm = bd.get("print_mm") or [0, 0]
            self.k_pattern.set(f"{bd['cols']}×{bd['rows']} inner corners")
            self.k_square.set(f"{bd.get('square_mm', 0):g} mm")
            self.k_print.set(f"{round(pm[0])} × {round(pm[1])} mm")

        b = s.get("bins") or {}
        need = b.get("need", "-")
        for title, lst, key, name in ((self.t_pitch, self.b_pitch, "pitch", "Pitch bins"),
                                      (self.t_yaw, self.b_yaw, "yaw", "Yaw bins"),
                                      (self.t_dist, self.b_dist, "dist", "Distance bins")):
            title.setText(f"{name.upper()} · NEED {need} VIEWS")
            lst.set([(str(x.get("label", "")), pct(x.get("pct"))) for x in (b.get(key) or [])])

        g, e = s.get("grid") or {}, s.get("edge") or {}
        self.k_slots.set(f"{g.get('slots', '-')} / {g.get('total', '-')}")
        short = g.get("short")
        short_txt = (f"<span style='color:{ERR}'>{short}</span>" if short
                     else f"<span style='color:{ACCENT}'>0</span>")
        self.k_short.set(f"{short_txt} of {g.get('cells', '-')}")
        gaps, target = e.get("gaps") or [], e.get("target") or 0
        parts = []
        for i, n in enumerate("LRTB"):
            x = gaps[i] if i < len(gaps) else None
            if x is None:
                parts.append(f"{n}--")
            else:
                c = ACCENT if x <= target else ERR
                parts.append(f"<span style='color:{c}'>{n}{round(x)}</span>")
        self.k_gaps.set(" ".join(parts))
        self.k_target.set(f"{e.get('target', '-')} px")

    @staticmethod
    def _status_css(color, border):
        return (f"color:{color}; background:{PANEL2}; border:1px solid {border};"
                f"border-radius:6px; padding:5px; font-size:9pt; letter-spacing:1px;")


# =========================================================================
# Modal screens: forms, choosers, small dialogs
# =========================================================================

class Card(QDialog):
    """A styled dialog with a title, a scrollable body and a footer row."""

    def __init__(self, parent, title: str, subtitle: str = "", width=680,
                 cancellable=True):
        super().__init__(parent)
        self.setWindowTitle(title or APP_TITLE)
        self.setModal(True)
        self.cancellable = cancellable
        self.answered = False
        self.on_answer = None
        self.setMinimumWidth(width)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        hd = QWidget()
        hl = QVBoxLayout(hd)
        hl.setContentsMargins(24, 20, 24, 6)
        t = _label(title, FG, 14, bold=True, wrap=True)
        hl.addWidget(t)
        if subtitle:
            st = _label(subtitle, MUTED, 9.5, wrap=True)
            st.setTextInteractionFlags(Qt.TextSelectableByMouse)
            hl.addWidget(st)
        outer.addWidget(hd)

        self.body = QWidget()
        self.body_lay = QVBoxLayout(self.body)
        self.body_lay.setContentsMargins(24, 12, 24, 8)
        self.body_lay.setSpacing(10)
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setWidget(self.body)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        outer.addWidget(self.scroll, 1)

        ft = QWidget()
        ft.setStyleSheet(f"background:{PANEL}; border-top:1px solid {LINE};")
        self.foot = QHBoxLayout(ft)
        self.foot.setContentsMargins(24, 12, 24, 16)
        self.foot.setSpacing(10)
        outer.addWidget(ft)

    def fit_height(self):
        """Grow to the content, up to most of the screen; the body scrolls past that."""
        self.body.adjustSize()
        screen = QGuiApplication.primaryScreen().availableGeometry()
        want = self.body.sizeHint().height() + 170
        self.resize(self.width(), max(220, min(int(screen.height() * 0.88), want)))

    def answer(self, value):
        if self.answered:
            return
        self.answered = True
        if self.on_answer:
            self.on_answer(value)
        self.accept()

    def reject(self):
        # Escape. A screen without a cancel button has no "no" answer, so a
        # stray Escape must not dismiss it and strand the pipeline.
        if self.cancellable:
            self.answer(None)

    def closeEvent(self, ev):
        # The title-bar X. On a screen with a cancel button that is "cancel";
        # on one without (the Camera Tools chooser) the only way out is to
        # quit, which is what the operator expects X to do there.
        if self.answered or self.cancellable:
            if not self.answered:
                self.answer(None)
            return super().closeEvent(ev)
        ev.ignore()
        QTimer.singleShot(0, self.parent().close)


def _parse_int(t: str):
    t = t.strip()
    if not t:
        return None
    try:
        return int(t)
    except ValueError:
        try:
            f = float(t)
            return int(f) if f.is_integer() else None
        except ValueError:
            return None


def _parse_float(t: str):
    t = t.strip().replace(",", ".")
    if not t:
        return None
    try:
        return float(t)
    except ValueError:
        return None


def _fmt_default(v) -> str:
    if v is None:
        return ""
    if isinstance(v, float):
        return f"{v:g}" if abs(v) >= 1e-4 or v == 0 else repr(v)
    return str(v)


# Which collapsible sections the operator left open, per form, so a form
# re-shown after a validation error does not fold away what they were editing.
_OPEN_SECTIONS: dict[str, bool] = {}


class FormCard(Card):
    def __init__(self, parent, m: dict):
        super().__init__(parent, m.get("title", ""), m.get("subtitle", ""),
                         cancellable=bool(m.get("cancel")))
        self.m = m
        self.inputs: dict[str, tuple[str, QWidget]] = {}
        self._lay = self.body_lay          # where the next field goes
        self._dependents: list[tuple[QWidget, str]] = []

        for f in m.get("fields") or []:
            self._add_field(f)
        self.body_lay.addStretch(1)

        # "enabled_by": a field greyed out until its bool field is ticked.
        for box, key in self._dependents:
            src = self.inputs.get(key)
            if src and src[0] == "bool":
                cb = src[1]
                box.setEnabled(cb.isChecked())
                cb.toggled.connect(box.setEnabled)

        if m.get("cancel"):
            b = _button(m["cancel"])
            b.clicked.connect(lambda: self.answer(None))
            self.foot.addWidget(b)
        self.foot.addStretch(1)
        for x in m.get("extra") or []:
            if x.get("options"):
                cb = QComboBox()
                cb.addItems([str(o) for o in x["options"]])
                cb.setToolTip(x.get("label") or x["key"])
                cb.setMinimumWidth(160)
                key = x["key"]
                cb.currentIndexChanged.connect(
                    lambda i, cb=cb, key=key: i > 0 and self.answer(
                        {**self.values(), key: cb.currentText(), "__action": key}))
                self.foot.addWidget(cb)
            else:
                b = _button(x.get("label") or x["key"])
                b.clicked.connect(lambda _=False, k=x["key"]: self.answer(
                    {**self.values(), "__action": k}))
                self.foot.addWidget(b)
        ok = _button(m.get("submit") or "Submit", primary=True)
        ok.setDefault(True)
        ok.clicked.connect(lambda: self.answer(self.values()))
        self.foot.addWidget(ok)
        self.fit_height()

    def _add_field(self, f: dict):
        t, key = f.get("type", "text"), f.get("key", "")
        lbl, hint = f.get("label") or key, f.get("hint")

        if t == "section":
            css = (f"color:{FG}; font-size:8.5pt; font-weight:700; letter-spacing:1.6px;"
                   f"background:{PANEL2}; border:none; border-left:3px solid {ACCENT2};"
                   f"padding:8px 12px; margin-top:12px; text-align:left;")
            if not f.get("collapsible"):
                w = QLabel(str(lbl).upper())
                w.setStyleSheet(css)
                self.body_lay.addWidget(w)
                self._lay = self.body_lay
                return
            # A section that folds: its fields live in a container that is
            # hidden until the header is clicked.
            mem = f"{self.m.get('title', '')}/{key}"
            is_open = _OPEN_SECTIONS.get(mem, bool(f.get("expanded")))
            body = QWidget()
            lay = QVBoxLayout(body)
            lay.setContentsMargins(0, 4, 0, 0)
            lay.setSpacing(10)
            body.setVisible(is_open)
            head = QPushButton()
            head.setCursor(Qt.PointingHandCursor)
            head.setStyleSheet(f"QPushButton{{{css}}} QPushButton:hover{{color:white;}}")

            def label(opened):
                return f"{'▾' if opened else '▸'}  {str(lbl).upper()}"

            def toggle(_=False):
                opened = not body.isVisible()
                body.setVisible(opened)
                head.setText(label(opened))
                _OPEN_SECTIONS[mem] = opened
                self.fit_height()

            head.setText(label(is_open))
            head.clicked.connect(toggle)
            self.body_lay.addWidget(head)
            self.body_lay.addWidget(body)
            self._lay = lay
            return
        if t == "note":
            w = _label(lbl, FG, 9, mono=True, wrap=True)
            w.setTextInteractionFlags(Qt.TextSelectableByMouse)
            w.setStyleSheet(w.styleSheet() + f"background:{PANEL2}; border:1px solid {LINE};"
                                             f"border-radius:6px; padding:10px 13px;")
            self._lay.addWidget(w)
            return

        box = QWidget()
        bl = QVBoxLayout(box)
        bl.setContentsMargins(0, 0, 0, 0)
        bl.setSpacing(4)

        if t == "action":
            b = _button(lbl)
            b.clicked.connect(lambda _=False, k=key: self.answer({**self.values(), "__action": k}))
            bl.addWidget(b)
        elif t == "bool":
            cb = QCheckBox(lbl)
            cb.setChecked(bool(f.get("default")))
            bl.addWidget(cb)
            self.inputs[key] = (t, cb)
        else:
            bl.addWidget(_label(lbl, MUTED, 9))
            if t == "choice":
                cb = QComboBox()
                opts = [str(o) for o in f.get("options") or []]
                cb.addItems(opts)
                if str(f.get("default")) in opts:
                    cb.setCurrentText(str(f.get("default")))
                bl.addWidget(cb)
                self.inputs[key] = (t, cb)
            elif t in ("file", "folder"):
                row = QHBoxLayout()
                le = QLineEdit(_fmt_default(f.get("default")))
                br = _button("Browse…")
                br.clicked.connect(lambda _=False, le=le, t=t, f=f: self._browse(le, t, f))
                row.addWidget(le, 1)
                row.addWidget(br)
                bl.addLayout(row)
                self.inputs[key] = (t, le)
            else:
                le = QLineEdit(_fmt_default(f.get("default")))
                bl.addWidget(le)
                self.inputs[key] = (t, le)
        if hint:
            bl.addWidget(_label(hint, MUTED, 8.5, wrap=True))
        if f.get("enabled_by"):
            self._dependents.append((box, f["enabled_by"]))
        self._lay.addWidget(box)

    def _browse(self, le: QLineEdit, mode: str, f: dict):
        start = le.text().strip()
        if start and not os.path.isdir(start):
            start = os.path.dirname(start)
        if mode == "folder":
            p = QFileDialog.getExistingDirectory(self, f.get("label") or "Select a folder", start)
        else:
            p, _ = QFileDialog.getOpenFileName(self, f.get("label") or "Select a file", start,
                                               _file_filter(f.get("extensions")))
        if p:
            le.setText(os.path.normpath(p))

    def values(self) -> dict:
        out = {}
        for key, (t, w) in self.inputs.items():
            if t == "bool":
                out[key] = w.isChecked()
            elif t == "choice":
                out[key] = w.currentText()
            elif t == "int":
                out[key] = _parse_int(w.text())
            elif t == "float":
                out[key] = _parse_float(w.text())
            else:
                out[key] = w.text()
        return out


def _file_filter(exts) -> str:
    exts = [e if e.startswith(".") else "." + e for e in (exts or [])]
    if not exts:
        return "All files (*)"
    pats = " ".join("*" + e for e in exts)
    return f"Supported ({pats});;All files (*)"


class ChooserCard(Card):
    def __init__(self, parent, m: dict):
        super().__init__(parent, m.get("title", ""), m.get("subtitle", ""),
                         width=620, cancellable=bool(m.get("cancel")))
        for o in m.get("options") or []:
            b = QPushButton()
            b.setProperty("choice", True)
            b.setCursor(Qt.PointingHandCursor)
            colour = o.get("color") or ACCENT2
            b.setStyleSheet(f"QPushButton{{border-left:4px solid {colour}; text-align:left;"
                            f"padding:0;}} QPushButton:hover{{border-color:{ACCENT2};"
                            f"border-left:4px solid {colour};}}")
            inner = QVBoxLayout(b)
            inner.setContentsMargins(18, 14, 18, 14)
            inner.setSpacing(3)
            t = _label(o.get("label", ""), FG, 12, bold=True)
            t.setAttribute(Qt.WA_TransparentForMouseEvents)
            inner.addWidget(t)
            if o.get("description"):
                d = _label(o["description"], MUTED, 9, wrap=True)
                d.setAttribute(Qt.WA_TransparentForMouseEvents)
                inner.addWidget(d)
            b.setMinimumHeight(inner.sizeHint().height() + 6)
            if o.get("disabled"):
                # Shown but not clickable (e.g. a camera location this robot
                # model does not have): greyed out, no hover, no answer.
                b.setEnabled(False)
                b.setCursor(Qt.ForbiddenCursor)
                b.setStyleSheet(f"QPushButton{{border-left:4px solid {LINE}; text-align:left;"
                                f"padding:0;}}")
                fade = QGraphicsOpacityEffect(b)
                fade.setOpacity(0.35)
                b.setGraphicsEffect(fade)
            b.clicked.connect(lambda _=False, k=o.get("key"): self.answer(k))
            self.body_lay.addWidget(b)
        self.body_lay.addStretch(1)
        self.foot.addStretch(1)
        if m.get("cancel"):
            c = _button(m["cancel"])
            c.clicked.connect(lambda: self.answer(None))
            self.foot.addWidget(c)
        self.fit_height()


class AskCard(Card):
    """float / string / confirm."""

    def __init__(self, parent, m: dict):
        super().__init__(parent, m.get("title", ""), m.get("prompt", ""), width=480)
        self.m = m
        self.edit = None
        self.err = _label("", ERR, 8.5)
        if m.get("kind") != "confirm":
            self.edit = QLineEdit(_fmt_default(m.get("initial")))
            self.edit.returnPressed.connect(self._ok)
            self.body_lay.addWidget(self.edit)
            self.body_lay.addWidget(self.err)
        self.foot.addStretch(1)
        c = _button("Cancel")
        c.clicked.connect(self.reject)
        ok = _button("Yes" if m.get("kind") == "confirm" else "OK", primary=True)
        ok.setDefault(True)
        ok.clicked.connect(self._ok)
        self.foot.addWidget(c)
        self.foot.addWidget(ok)
        self.scroll.setMaximumHeight(110 if self.edit else 10)
        self.adjustSize()
        if self.edit:
            self.edit.setFocus()
            self.edit.selectAll()

    def reject(self):
        self.answer(False if self.m.get("kind") == "confirm" else None)

    def _ok(self):
        k = self.m.get("kind")
        if k == "confirm":
            return self.answer(True)
        raw = self.edit.text().strip()
        if not raw:
            self.err.setText("Required.")
            return self.edit.setFocus()
        if k == "float":
            v = _parse_float(raw)
            lo, hi = self.m.get("min"), self.m.get("max")
            if v is None:
                return self.err.setText("Enter a number.")
            if lo is not None and v < lo:
                return self.err.setText(f"Must be at least {lo:g}.")
            if hi is not None and v > hi:
                return self.err.setText(f"Must be at most {hi:g}.")
            return self.answer(v)
        self.answer(raw)


# =========================================================================
# Results
# =========================================================================

def _dnames(n):
    if n == 4:
        return ["k1", "k2", "k3", "k4"]                         # fisheye
    if n == 5:
        return ["k1", "k2", "p1", "p2", "k3"]                   # pinhole
    if n == 8:
        return ["k1", "k2", "p1", "p2", "k3", "k4", "k5", "k6"]  # rational
    return [f"d{i + 1}" for i in range(n)]


def _num(x, d):
    if x is None:
        return "--"
    try:
        return f"{float(x):.{d}f}"
    except (TypeError, ValueError):
        return "--"


class ResultsDialog(QDialog):
    """The finished-calibration / validation / focus panel. Non-modal."""

    def __init__(self, parent, r: dict):
        super().__init__(parent)
        self.setModal(False)
        kind = r.get("kind")
        title = ("Focus estimate" if kind == "focus" else
                 "Validation result" if kind == "validation" else "Calibration result")
        self.setWindowTitle(title)
        self.setMinimumWidth(820)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        hd = QWidget()
        hd.setStyleSheet(f"border-bottom:1px solid {LINE};")
        hl = QHBoxLayout(hd)
        hl.setContentsMargins(22, 18, 22, 14)
        txt = QVBoxLayout()
        txt.addWidget(_label(title, FG, 13, bold=True))
        hlbl = _label(r.get("headline", ""), MUTED, 9.5, wrap=True)
        hlbl.setStyleSheet(hlbl.styleSheet() + "border:none;")
        txt.addWidget(hlbl)
        hl.addLayout(txt, 1)

        if kind == "focus":
            band = r.get("status")
            verdict = r.get("verdict") or ""
        else:
            band = "ok" if r.get("status") == "ok" else "fail"
            verdict = "PASS" if band == "ok" else "FAIL"
        css = {"ok": f"background:#12301a; color:{GOOD}; border:1px solid #2c5c36;",
               "warn": "background:#5a4412; color:#ffd479; border:1px solid #8a6a1e;"}.get(
            band, "background:#341616; color:#ef8d8d; border:1px solid #6b2d2d;")
        vb = QLabel(verdict)
        vb.setStyleSheet(css + "border-radius:11px; padding:4px 12px; font-weight:700;"
                               "font-size:8.5pt; letter-spacing:1px;")
        hl.addWidget(vb, 0, Qt.AlignTop)
        outer.addWidget(hd)

        body = QWidget()
        self.bl = QVBoxLayout(body)
        self.bl.setContentsMargins(22, 14, 22, 14)
        self.bl.setSpacing(6)
        sc = QScrollArea()
        sc.setWidgetResizable(True)
        sc.setWidget(body)
        outer.addWidget(sc, 1)

        if kind == "focus":
            self._focus(r)
        else:
            self._calib(r)

        ft = QWidget()
        ft.setStyleSheet(f"border-top:1px solid {LINE};")
        fl = QHBoxLayout(ft)
        fl.setContentsMargins(22, 12, 22, 16)
        fl.addStretch(1)
        yaml_path = r.get("yaml")
        if yaml_path:
            cp = _button("Copy XML path")
            cp.clicked.connect(lambda: (QGuiApplication.clipboard().setText(yaml_path),
                                        cp.setText("Copied")))
            fl.addWidget(cp)
            of = _button("Open folder")
            of.clicked.connect(lambda: _open_path(os.path.dirname(yaml_path)))
            fl.addWidget(of)
        close = _button("Close", primary=True)
        close.clicked.connect(self.close)
        fl.addWidget(close)
        outer.addWidget(ft)

        screen = QGuiApplication.primaryScreen().availableGeometry()
        body.adjustSize()
        self.resize(880, min(int(screen.height() * 0.85), body.sizeHint().height() + 180))

    def _stats(self, items):
        grid = QGridLayout()
        grid.setSpacing(10)
        items = [(k, v) for k, v in items if v is not None]
        for i, (k, v) in enumerate(items):
            f = QFrame()
            f.setStyleSheet(f"QFrame{{background:{PANEL2}; border:1px solid {LINE};"
                            f"border-radius:7px;}} QLabel{{border:none; background:transparent;}}")
            fl = QVBoxLayout(f)
            fl.setContentsMargins(12, 8, 12, 8)
            fl.setSpacing(2)
            fl.addWidget(_label(k, MUTED, 7.5))
            vl = _label(str(v), FG, 11, mono=True)
            vl.setTextInteractionFlags(Qt.TextSelectableByMouse)
            fl.addWidget(vl)
            grid.addWidget(f, i // 4, i % 4)
        self.bl.addLayout(grid)

    def _report(self, lines):
        te = QTextEdit()
        te.setReadOnly(True)
        te.setHtml(f"<div style='font-family:{MONO}; font-size:9pt; color:{MUTED}'>"
                   f"{report_html(lines)}</div>")
        te.setMinimumHeight(240)
        self.bl.addWidget(te)

    def _chips(self, items):
        lb = QLabel("  ".join(
            f"<span style='background:{PANEL2}; font-family:{MONO};'>&nbsp;{h}&nbsp;</span>"
            for h in items) or "not available")
        lb.setTextFormat(Qt.RichText)
        lb.setWordWrap(True)
        lb.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.bl.addWidget(lb)

    def _calib(self, r):
        size = r.get("size")
        self._stats([("MODEL", r.get("model") or "--"),
                     ("RESOLUTION", "×".join(map(str, size)) if size else "--"),
                     ("RMS px", _num(r.get("rms"), 4)),
                     ("INLIERS", f"{r.get('inliers', '--')} / {r.get('captured', '--')}")])
        self.bl.addWidget(_section_title("Camera matrix K"))
        K = r.get("K")
        if K:
            mat = QLabel("<table cellspacing='0' cellpadding='3'>" + "".join(
                "<tr>" + "".join(
                    f"<td align='right' style='padding:2px 14px; color:"
                    f"{MUTED if float(v) in (0.0, 1.0) else FG}'>{float(v):.4f}</td>"
                    for v in row) + "</tr>" for row in K) + "</table>")
            mat.setTextFormat(Qt.RichText)
            mat.setTextInteractionFlags(Qt.TextSelectableByMouse)
            mat.setStyleSheet(f"font-family:{MONO}; font-size:10pt; background:{PANEL2};"
                              f"border:1px solid {LINE}; border-radius:7px; padding:8px;")
            mat.setSizePolicy(QSizePolicy.Maximum, QSizePolicy.Fixed)
            self.bl.addWidget(mat)
        else:
            self.bl.addWidget(_label("not available"))
        D = r.get("D") or []
        names = _dnames(len(D))
        self.bl.addWidget(_section_title(f"Distortion coefficients D · {len(D)}"))
        self._chips([f"<span style='color:{MUTED}'>{names[i]}</span> {float(x):.6f}"
                     for i, x in enumerate(D)])
        v = r.get("validation")
        if v:
            self.bl.addWidget(_section_title("Depth validation"))
            self._stats([("Z ACTUAL mm", _num(v.get("z_actual"), 1)),
                         ("Z ESTIMATED mm", _num(v.get("z_estimated"), 1)),
                         ("SCALE", _num(v.get("scale"), 4)),
                         ("SAVED", "yes" if r.get("yaml") else "no")])
        self.bl.addWidget(_section_title("Report"))
        self._report(r.get("report"))

    def _focus(self, r):
        def px(x, n=2):
            return None if x is None else _num(x, n)

        self._stats([("MERIT / 100", px(r.get("merit"), 0)),
                     ("LSF SIGMA px", px(r.get("sigma"))),
                     ("MTF50 cyc/px", px(r.get("mtf50"), 3)),
                     ("EDGES USED", f"{r.get('n_used')} / {r.get('n_total')}")])
        if r.get("sigma") is not None:
            self.bl.addWidget(_section_title("Spread and scale"))
            self._stats([("10-90% SIGMA", f"{px(r.get('sigma_p10'))} - {px(r.get('sigma_p90'))}"),
                         ("% OF NYQUIST", px(r.get("nyquist_pct"), 0)),
                         ("SHARP / SOFT", f"{px(r.get('sigma_sharp'))} / {px(r.get('sigma_soft'))}"),
                         ("SENSOR FLOOR", px(r.get("pixel_floor")))])
        if r.get("sigma_h") is not None or r.get("sigma_centre") is not None:
            self.bl.addWidget(_section_title("Across the field"))
            dr = r.get("depth_ratio")
            self._stats([("H EDGES px", px(r.get("sigma_h"))),
                         ("V EDGES px", px(r.get("sigma_v"))),
                         ("CENTRE px", px(r.get("sigma_centre"))),
                         ("OUTER px", px(r.get("sigma_outer"))),
                         ("DRIFT px/1000px", px(r.get("tilt_grad"))),
                         ("DRIFT TOWARD", None if r.get("tilt_dir") is None
                          else px(r.get("tilt_dir"), 0) + "°"),
                         ("BOARD COVER %", px(r.get("board_cover"), 1)),
                         ("OBLIQUITY", None if dr is None else
                          f"{px(dr)}x {'ok' if r.get('spatial_ok') else 'TOO OBLIQUE'}")])
        if r.get("warnings"):
            self.bl.addWidget(_section_title("Notes"))
            self._chips([esc(w) for w in r["warnings"]])
        if r.get("rejects"):
            self.bl.addWidget(_section_title("Edges rejected"))
            self._chips([f"<span style='color:{MUTED}'>{x.get('count')}</span> {esc(x.get('reason'))}"
                         for x in r["rejects"]])
        self.bl.addWidget(_section_title("Report"))
        self._report(r.get("report"))


def _open_path(path: str):
    try:
        os.startfile(path)                     # Windows
    except Exception:
        pass


# =========================================================================
# Toasts
# =========================================================================

class Toast(QFrame):
    def __init__(self, parent, kind: str, title: str, text: str):
        super().__init__(parent)
        colour = {"warning": WARN, "error": ERR}.get(kind, ACCENT2)
        self.setStyleSheet(f"QFrame{{background:{PANEL}; border:1px solid {LINE};"
                           f"border-left:3px solid {colour}; border-radius:7px;}}"
                           f"QLabel{{border:none; background:transparent;}}")
        lay = QVBoxLayout(self)
        lay.setContentsMargins(14, 10, 14, 10)
        lay.setSpacing(2)
        lay.addWidget(_label(title, FG, 9.5, bold=True, wrap=True))
        if text:
            lay.addWidget(_label(text, MUTED, 9, wrap=True))
        self.setFixedWidth(380)
        self.adjustSize()
        QTimer.singleShot(9000 if kind == "error" else 7000, self._gone)

    def mousePressEvent(self, _ev):
        self._gone()

    def _gone(self):
        p = self.parent()
        self.deleteLater()
        if p is not None and hasattr(p, "_drop_toast"):
            p._drop_toast(self)


# =========================================================================
# Main window
# =========================================================================

KEYS_HELP = ("<b>q</b> quit &nbsp; <b>c</b> calibrate &nbsp; <b>v</b> validate &nbsp; "
             "<b>s</b> snapshot &nbsp; <b>g</b> grid &nbsp; <b>+</b>/<b>-</b> zoom")
FOCUS_KEYS_HELP = "<b>f</b> measure &nbsp; <b>p</b> finish after a pass &nbsp; <b>q</b> stop"


class VerdictBanner(QFrame):
    """
    The focus tool's PASS / FAIL, big enough to read from the bench. The word
    only: the numbers and the reason are in session_log.txt.
    """

    def __init__(self, parent=None):
        super().__init__(parent)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(22, 10, 22, 10)
        self.word = QLabel("")
        self.word.setAlignment(Qt.AlignCenter)
        self.word.setStyleSheet("font-size:34pt; font-weight:800; letter-spacing:6px;"
                                "border:none; background:transparent;")
        lay.addWidget(self.word, 1)
        self.hide()

    def show_verdict(self, m: dict):
        passed = m.get("passed")
        if passed is None:
            self.hide()
            return
        colour, bg, border = ((GOOD, "#12301a", "#2c5c36") if passed else
                              ("#ef8d8d", "#341616", "#6b2d2d"))
        self.setStyleSheet(f"VerdictBanner{{background:{bg}; border:1px solid {border};"
                           f"border-radius:10px;}}")
        self.word.setText("PASS" if passed else "FAIL")
        self.word.setStyleSheet(self.word.styleSheet() + f"color:{colour};")
        self.show()


class MainWindow(QMainWindow):
    def __init__(self, pipeline_thread: threading.Thread | None, mode: str = "calibration"):
        super().__init__()
        self.pipeline = pipeline_thread
        self.mode = mode
        self.title = FOCUS_TITLE if mode == "focus" else APP_TITLE
        self.setWindowTitle(self.title)
        self.resize(1440, 900)
        self.cursor = bridge.control_cursor()
        self.views: dict[str, VideoView] = {}
        self.sent_seq: dict[str, int] = {}
        self.frames, self.fps_t = 0, time.monotonic()
        self.modal: Card | None = None
        self.queued: list[dict] = []
        self.toasts: list[Toast] = []
        self.results: ResultsDialog | None = None
        self.n_lines = 0
        self._next_wired = False
        self._build()

        self.timer = QTimer(self)
        self.timer.timeout.connect(self.poll)
        self.timer.start(15)

    # ---------------------------------------------------------- layout
    def _build(self):
        root = QWidget()
        root.setObjectName("root")
        rl = QVBoxLayout(root)
        rl.setContentsMargins(0, 0, 0, 0)
        rl.setSpacing(0)

        header = QWidget()
        header.setObjectName("header")
        hl = QHBoxLayout(header)
        hl.setContentsMargins(16, 9, 16, 9)
        hl.setSpacing(12)
        t = QLabel(self.title)
        t.setObjectName("appTitle")
        hl.addWidget(t)
        self.status_pill = _pill("●  running")
        hl.addWidget(self.status_pill)
        hl.addStretch(1)
        self.fps_pill = _pill("– fps")
        self.res_pill = _pill("–")
        hl.addWidget(self.fps_pill)
        hl.addWidget(self.res_pill)
        rl.addWidget(header)

        stage = QWidget()
        stage.setObjectName("stage")
        sl = QVBoxLayout(stage)
        sl.setContentsMargins(16, 16, 16, 12)
        sl.setSpacing(10)

        self.console = QTextEdit()
        self.console.setReadOnly(True)
        self.console.document().setMaximumBlockCount(1500)
        self.console.setHtml(f"<span style='color:{MUTED}'>Waiting for the pipeline…</span>")
        self.console_box = QWidget()
        cl = QVBoxLayout(self.console_box)
        cl.setContentsMargins(0, 0, 0, 0)
        ch = QHBoxLayout()
        ch.addWidget(_section_title("Processing"))
        ch.addStretch(1)
        self.console_n = _label("", MUTED, 8, mono=True)
        ch.addWidget(self.console_n)
        cl.addLayout(ch)
        cl.addWidget(self.console, 1)
        sl.addWidget(self.console_box, 1)

        self.verdict = VerdictBanner()
        sl.addWidget(self.verdict)

        self.video_row = QHBoxLayout()
        self.video_row.setSpacing(10)
        self.video_host = QWidget()
        self.video_host.setLayout(self.video_row)
        self.video_host.hide()
        sl.addWidget(self.video_host, 1)

        # Session finished: Home / Quit. Outside the results dialog on purpose,
        # so closing the results never hides the only way to the next session.
        self.nextbar = QFrame()
        self.nextbar.setStyleSheet(f"QFrame{{background:{PANEL}; border:1px solid {LINE};"
                                   f"border-radius:22px;}} QLabel{{border:none;}}")
        nl = QHBoxLayout(self.nextbar)
        nl.setContentsMargins(20, 8, 10, 8)
        nl.setSpacing(12)
        msg = _label(f"<b style='color:{FG}'>Session finished.</b> Start another?", MUTED, 10)
        msg.setTextFormat(Qt.RichText)
        nl.addWidget(msg)
        self.nquit = _button("Quit tool")
        self.nhome = _button("Home — new session", primary=True)
        nl.addWidget(self.nquit)
        nl.addWidget(self.nhome)
        self.nextbar.hide()
        nb_row = QHBoxLayout()
        nb_row.addStretch(1)
        nb_row.addWidget(self.nextbar)
        nb_row.addStretch(1)
        sl.addLayout(nb_row)
        rl.addWidget(stage, 1)
        self.setCentralWidget(root)

        # Side panels as dock widgets: dockable on either side, or floated
        # over the video - what the browser's detach buttons did.
        self.cov = CoveragePanel()
        self.met = MetricsPanel()
        d1 = QDockWidget("COVERAGE", self)
        d1.setWidget(self.cov)
        d2 = QDockWidget("METRICS", self)
        sc = QScrollArea()
        sc.setWidgetResizable(True)
        sc.setWidget(self.met)
        sc.setStyleSheet(f"background:{PANEL};")
        d2.setWidget(sc)
        for d in (d1, d2):
            d.setFeatures(QDockWidget.DockWidgetMovable | QDockWidget.DockWidgetFloatable)
            d.setMinimumWidth(360)
            self.addDockWidget(Qt.RightDockWidgetArea, d)
            # Coverage and pose mean nothing to a focus check.
            d.setVisible(self.mode != "focus")

        sb = self.statusBar()
        self.ticker = QLabel("")
        self.ticker.setStyleSheet(f"color:{MUTED}; font-family:{MONO}; font-size:8.5pt;")
        sb.addWidget(self.ticker, 1)
        # The ticker scrolls the pipeline's report - in the focus tool that is
        # the measurement detail, which lives in session_log.txt instead.
        self.ticker.setVisible(self.mode != "focus")
        keys = QLabel(FOCUS_KEYS_HELP if self.mode == "focus" else KEYS_HELP)
        keys.setTextFormat(Qt.RichText)
        keys.setStyleSheet(f"color:{MUTED}; font-family:'Segoe UI'; font-size:8.5pt;")
        sb.addPermanentWidget(keys)

    # ---------------------------------------------------------- polling
    def poll(self):
        msgs, self.cursor = bridge.read_control(self.cursor)
        for m in msgs:
            try:
                self.handle(m)
            except Exception:
                traceback.print_exc()

        for name, seq, frame, w, h in bridge.snapshot():
            if self.sent_seq.get(name) == seq:
                continue
            self.sent_seq[name] = seq
            v = self._view(name)
            v.set_frame(frame, w, h)
            self.res_pill.setText(f"{w}×{h}")
            self.frames += 1

        now = time.monotonic()
        if now - self.fps_t > 1.0:
            self.fps_pill.setText(f"{self.frames / (now - self.fps_t):.1f} fps")
            self.frames, self.fps_t = 0, now

        if self.pipeline is not None and not self.pipeline.is_alive():
            self.pipeline = None
            self.timer.stop()
            self.close()

    def _view(self, name: str) -> VideoView:
        v = self.views.get(name)
        if v is None:
            v = VideoView(name)
            self.views[name] = v
            self.video_row.addWidget(v, 1)
            self._update_stage()
            v.setFocus()
        return v

    def _update_stage(self):
        has = bool(self.views)
        self.video_host.setVisible(has)
        self.console_box.setVisible(not has)

    def handle(self, m: dict):
        t = m.get("type")
        if t == "log":
            self.log(m.get("text", ""))
        elif t == "state":
            s = m.get("state") or {}
            self.cov.render(s)
            self.met.render(s)
        elif t == "result":
            self.show_result(m.get("result"))
        elif t == "await_next":
            self.show_nextbar(m.get("id"))
        elif t == "toast":
            self.toast(m.get("kind"), m.get("title"), m.get("text"))
        elif t in ("dialog", "form", "choose"):
            self.queued.append(m)
            self._next_modal()
        elif t == "window_open":
            self._view(m.get("name", ""))
        elif t == "window_close":
            v = self.views.pop(m.get("name", ""), None)
            self.sent_seq.pop(m.get("name", ""), None)
            if v is not None:
                v.setParent(None)
                v.deleteLater()
            self._update_stage()
        elif t == "verdict":
            self.verdict.show_verdict(m)
        elif t == "session_end":
            self.status_pill.setText("●  session ended")
            self.log("— session ended —")

    # ---------------------------------------------------------- console
    def log(self, text: str):
        self.ticker.setText(text)
        if self.n_lines == 0:
            self.console.clear()
        self.n_lines += 1
        self.console.append(f"<span style='color:{line_class(text)}; white-space:pre-wrap'>"
                            f"{esc(text)}</span>")
        self.console_n.setText(f"{self.n_lines} line{'s' if self.n_lines != 1 else ''}")

    # ---------------------------------------------------------- modals
    def _next_modal(self):
        if self.modal is not None or not self.queued:
            return
        m = self.queued.pop(0)
        rid = m.get("id")
        t = m.get("type")

        if t == "dialog" and m.get("kind") in ("openfile", "directory"):
            # Native pickers block in their own loop; defer so the poll that
            # delivered this message finishes first.
            QTimer.singleShot(0, lambda: self._native_pick(m))
            self.modal = True          # placeholder: holds the queue
            return

        if t == "form":
            card = FormCard(self, m)
        elif t == "choose":
            card = ChooserCard(self, m)
        else:
            card = AskCard(self, m)

        def done(value, rid=rid):
            bridge.resolve(rid, value)
            self.modal = None
            QTimer.singleShot(0, self._next_modal)

        card.on_answer = done
        self.modal = card
        card.open()

    def _native_pick(self, m: dict):
        start = m.get("start") or ""
        if m.get("kind") == "directory":
            p = QFileDialog.getExistingDirectory(self, m.get("title") or "Select a folder", start)
        else:
            p, _ = QFileDialog.getOpenFileName(self, m.get("title") or "Select a file", start,
                                               _file_filter(m.get("extensions")))
        bridge.resolve(m.get("id"), os.path.normpath(p) if p else None)
        self.modal = None
        self._next_modal()

    # ---------------------------------------------------------- results
    def show_result(self, r):
        if self.results is not None:
            self.results.close()
            self.results = None
        if not r:
            return
        self.results = ResultsDialog(self, r)
        self.results.show()

    def show_nextbar(self, rid):
        if not rid:
            self.nextbar.hide()
            return
        if self._next_wired:
            self.nhome.clicked.disconnect()
            self.nquit.clicked.disconnect()
        self._next_wired = True

        def answer(v):
            bridge.resolve(rid, v)
            self.nextbar.hide()
            if v == "quit":
                self.status_pill.setText("●  tool closed")

        self.nhome.clicked.connect(lambda: answer("home"))
        self.nquit.clicked.connect(lambda: answer("quit"))
        self.nextbar.show()

    # ---------------------------------------------------------- toasts
    def toast(self, kind, title, text):
        t = Toast(self, kind or "info", title or "", text or "")
        self.toasts.append(t)
        t.show()
        t.raise_()
        self._place_toasts()

    def _drop_toast(self, t):
        if t in self.toasts:
            self.toasts.remove(t)
        self._place_toasts()

    def _place_toasts(self):
        y = self.height() - 40
        for t in reversed(self.toasts):
            y -= t.height()
            t.move(self.width() - t.width() - 20, y)
            y -= 8

    def resizeEvent(self, ev):
        super().resizeEvent(ev)
        self._place_toasts()

    # ---------------------------------------------------------- keys
    def keyPressEvent(self, ev: QKeyEvent):
        if self.modal is not None:
            return
        if isinstance(QApplication.focusWidget(), (QLineEdit, QComboBox)):
            return super().keyPressEvent(ev)
        code = None
        if ev.key() == Qt.Key_Escape:
            code = 27
        elif ev.key() in (Qt.Key_Return, Qt.Key_Enter):
            code = 13
        elif len(ev.text()) == 1 and ev.text().isprintable():
            code = ord(ev.text())
        if code is not None:
            bridge.post_key(code)
            ev.accept()
        else:
            super().keyPressEvent(ev)

    def closeEvent(self, ev):
        bridge.close()
        super().closeEvent(ev)
        # Qt quits when the LAST window closes, and an open dialog or results
        # panel counts as one - so closing this window alone could leave the
        # process running behind an orphaned dialog.
        QApplication.quit()


# =========================================================================
# Entry points
# =========================================================================

def demo_pipeline():
    """
    Synthetic frames + a clickable button + a dialog + a form, so the window
    can be checked without a camera or calibration_tool.
    """
    import cv2

    bridge.mirror_stdout()
    choice = bridge.choose("Camera Tools (demo)", "Pick anything - this is the demo pipeline.",
                           [{"key": "a", "label": "Demo video",
                             "description": "Moving gradient with a clickable button.",
                             "color": ACCENT},
                            {"key": "b", "label": "Same thing",
                             "description": "Both options run the same demo.",
                             "color": "#2196F3"}])
    if choice is None:
        return
    v = bridge.ask_form({"title": "Demo setup", "subtitle": "Every field type the setup screens use.",
                         "fields": [{"key": "s", "type": "section", "label": "Camera"},
                                    {"key": "dev", "label": "Camera", "type": "choice",
                                     "options": ["0: Demo camera"], "default": "0: Demo camera"},
                                    {"key": "w", "label": "Width", "type": "int", "default": 960},
                                    {"key": "sq", "label": "Square (mm)", "type": "float", "default": 40.0,
                                     "hint": "A hint line under the field."},
                                    {"key": "n", "type": "note", "label": "A note block, in mono."},
                                    {"key": "g", "label": "Draw grid", "type": "bool", "default": True},
                                    {"key": "f", "label": "Folder", "type": "folder", "default": ""}],
                         "submit": "Start", "cancel": "← Back"})
    if v is None:
        return
    print(f"form returned: {v}")

    W, H = 960, 540
    name = "Demo"
    state = {"clicks": 0, "quit": False, "button": (int(W * 0.72), int(H * 0.82), 200, 56)}

    def on_mouse(event, x, y, flags, param):
        if event != cv2.EVENT_LBUTTONDOWN:
            return
        bx, by, bw, bh = state["button"]
        if bx <= x <= bx + bw and by <= y <= by + bh:
            state["clicks"] += 1
            print(f"button clicked at ({x},{y}) -- total {state['clicks']}")
            z = bridge.ask_float("Enter Actual Depth (Zactual)",
                                 "Enter the ACTUAL measured depth in mm:", minvalue=0.0001)
            print(f"dialog returned: {z}")
            bridge.show_message("info", "Depth entered", f"Zactual = {z}")
        else:
            print(f"click at native ({x},{y})")

    bridge.named_window(name)
    bridge.set_mouse_callback(name, on_mouse, None)
    print("Demo pipeline started. Click the button, or press 'q'.")

    t0 = time.time()
    while not state["quit"]:
        frame = np.zeros((H, W, 3), np.uint8)
        t = time.time() - t0
        xs = np.linspace(0, 255, W, dtype=np.float32)
        frame[:, :, 0] = np.uint8((xs + t * 60) % 255)
        frame[:, :, 2] = np.uint8((xs[::-1] + t * 30) % 255)
        cv2.putText(frame, f"t = {t:6.2f}s   clicks = {state['clicks']}",
                    (24, 48), cv2.FONT_HERSHEY_SIMPLEX, 1.0, (255, 255, 255), 2)
        bx, by, bw, bh = state["button"]
        cv2.rectangle(frame, (bx, by), (bx + bw, by + bh), (76, 175, 80), -1)
        cv2.putText(frame, "CALIB", (bx + 46, by + 38),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.8, (255, 255, 255), 2)
        bridge.imshow(name, frame)
        k = (t * 0.1) % 1.0
        bridge.publish_state({"progress": {"Grid": k, "Edge": min(1, k * 1.5), "Dist": 1.0,
                                           "Pitch": k / 2, "Yaw": 0.3},
                              "collected": int(k * 30), "min_images": 30, "ready": k > 0.9,
                              "detected": True, "hold_still": k > 0.5,
                              "live": {"pitch": 12.0 * np.sin(t), "yaw": -8.0, "dist_m": 0.61},
                              "board": {"cols": 6, "rows": 4, "square_mm": 40.0,
                                        "print_mm": [280, 200]},
                              "bins": {"need": 3,
                                       "pitch": [{"label": "-30..-10", "pct": k},
                                                 {"label": "-10..10", "pct": 1.0}],
                                       "yaw": [{"label": "-30..-10", "pct": 0.0}],
                                       "dist": [{"label": "0.2-0.3m", "pct": 0.66}]},
                              "grid": {"slots": 20, "total": 45, "short": 4, "cells": 15},
                              "edge": {"gaps": [12, 80, 30, 41], "target": 40}})
        key = bridge.wait_key(30) & 0xFF
        if key == ord('q'):
            print("'q' received -- stopping demo")
            state["quit"] = True
        elif key == ord('r'):
            bridge.publish_result({"kind": "calibration", "status": "ok",
                                   "headline": "Demo result", "model": "fisheye",
                                   "size": [1600, 1200], "rms": 0.3341, "inliers": 50,
                                   "captured": 52,
                                   "K": [[622.56, 0, 791.2], [0, 625.42, 674.5], [0, 0, 1]],
                                   "D": [0.042, 0.0196, -0.0034, -0.0005],
                                   "validation": {"z_actual": 500, "z_estimated": 502.1,
                                                  "scale": 0.9958},
                                   "yaml": os.path.abspath(__file__),
                                   "report": ["--- Pass 1", "✅ converged", "[!] a hint",
                                              "❌ a failure"]})

    bridge.destroy_all_windows()
    bridge.ask_home()


def real_pipeline():
    """Run calibration_tool.main() on the worker thread."""
    bridge.mirror_stdout()      # send every print() to the window's console too
    from win_camera import list_devices
    cams = list_devices()
    print(f"[camera] {len(cams)} camera(s) found" + (": " + ", ".join(cams) if cams else ""))
    import calibration_tool
    calibration_tool.main()


def _log_to_file(name: str = "last_run.log"):
    """
    A windowed .exe has no usable stdout (None, or a stub, depending on the
    PyInstaller version), so the console would only ever exist in the window.
    Keep a copy on disk, where it can be sent along with a bug report.
    """
    from app_paths import data_dir, frozen
    if not frozen():
        return
    try:
        logs = os.path.join(data_dir(), "logs")
        os.makedirs(logs, exist_ok=True)
        f = open(os.path.join(logs, name), "w", encoding="utf-8", buffering=1)
    except OSError:
        return
    sys.stdout = sys.stderr = f


def _icon() -> QIcon:
    from app_paths import resource_dir
    p = os.path.join(resource_dir(), "assets", "app.ico")
    return QIcon(p) if os.path.isfile(p) else QIcon()


def main(mode: str = "calibration"):
    ap = argparse.ArgumentParser()
    ap.add_argument("--demo", action="store_true",
                    help="synthetic frames, no camera and no calibration_tool import")
    args = ap.parse_args()
    _log_to_file()      # beside the .exe: FocusCheck.exe has its own folder

    if sys.platform == "win32":
        try:
            import ctypes
            # Own taskbar icon, not python.exe's.
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(
                "Addverb.FocusCheck" if mode == "focus" else "Addverb.CameraCalibration")
        except Exception:
            pass

    app = QApplication(sys.argv)
    app.setApplicationName(FOCUS_TITLE if mode == "focus" else APP_TITLE)
    app.setStyle("Fusion")
    app.setStyleSheet(STYLE)
    app.setWindowIcon(_icon())

    entry = demo_pipeline if args.demo else real_pipeline

    def runner():
        try:
            entry()
        except Exception:
            traceback.print_exc()
            bridge.log("[pipeline crashed]")
            for line in traceback.format_exc().splitlines():
                bridge.log(line)
            bridge.show_message("error", "The pipeline crashed",
                                "See the console for the traceback.")
            # Keep the window up so the traceback can be read.
            while not bridge._closed.is_set():
                time.sleep(0.5)
        finally:
            bridge.log("[pipeline finished]")

    win = MainWindow(None, mode)
    th = threading.Thread(target=runner, name="pipeline", daemon=True)
    win.pipeline = th
    win.show()
    th.start()
    code = app.exec()
    bridge.close()
    sys.exit(code)


if __name__ == "__main__":
    main()
