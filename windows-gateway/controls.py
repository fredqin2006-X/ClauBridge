"""Shared Qt controls for the relay and the VPS workspace."""
from functools import lru_cache
from pathlib import Path
import sys

from PySide6.QtCore import Qt
from PySide6.QtGui import QIcon, QPainter, QPixmap
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QPushButton, QVBoxLayout

HERE = Path(__file__).resolve().parent
ICONS = HERE / 'icons' if getattr(sys, 'frozen', False) else HERE / 'node_modules/lucide-static/icons'
GREEN = '#087c68'
MUTED = '#637680'
RED = '#bc4343'


def stylesheet():
    return (HERE / 'style.qss').read_text(encoding='utf-8').replace('@icons', ICONS.as_posix())


@lru_cache(None)
def icon(name, color=MUTED):
    data = (ICONS / (name + '.svg')).read_bytes().replace(b'currentColor', color.encode())
    image = QPixmap(72, 72)
    image.fill(Qt.transparent)
    with QPainter(image) as painter:
        QSvgRenderer(data).render(painter)
    return QIcon(image)


def label(text='', style='', wrap=False):
    item = QLabel(str(text))
    item.setObjectName(style)
    item.setTextFormat(Qt.PlainText)
    item.setWordWrap(wrap)
    return item


def button(text='', symbol=None, action=None, style='', tip=None):
    obj = QPushButton(text)
    obj.setCursor(Qt.PointingHandCursor)
    obj.setObjectName(style)
    if symbol:
        obj.setIcon(icon(symbol, 'white' if style == 'main' else MUTED))
    if action:
        obj.clicked.connect(lambda: action())
    if tip:
        obj.setToolTip(tip)
        obj.setAccessibleName(tip)
    if not text:
        obj.setFixedSize(32, 32)
    return obj


def box(parent=None, vertical=True, gap=10, margin=0):
    layout = QVBoxLayout(parent) if vertical else QHBoxLayout(parent)
    layout.setContentsMargins(margin, margin, margin, margin)
    layout.setSpacing(gap)
    return layout


def row(layout, *widgets, gap=8):
    line = box(vertical=False, gap=gap)
    for widget in widgets:
        if widget is None:
            line.addStretch()
        elif isinstance(widget, (QHBoxLayout, QVBoxLayout)):
            line.addLayout(widget)
        else:
            line.addWidget(widget)
    layout.addLayout(line)
    return line


def rule(vertical=False):
    item = QFrame()
    item.setObjectName('divider' if vertical else 'line')
    return item
