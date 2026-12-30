"""Breeze-Dark friendly palettes and the application style sheet."""
from __future__ import annotations

from PyQt6.QtCore import QPointF, QRectF, Qt
from PyQt6.QtGui import QColor, QPainter, QPalette, QPen, QPixmap
from PyQt6.QtWidgets import QApplication

from .config import cache_dir

DARK = {
    "bg": "#202326",
    "panel": "#292c30",
    "base": "#141618",
    "alt": "#1d1f22",
    "border": "#31363b",
    "text": "#fcfcfc",
    "dim": "#a1a9b1",
    "accent": "#3daee9",
    "accent_text": "#08222e",
    "negative": "#da4453",
    "warning": "#f67400",
    "positive": "#27ae60",
    "hover": "#31363b",
    "header": "#2b2e32",
    "menu": "#25282b",
    "selection": "#204457",
}

LIGHT = {
    "bg": "#eff0f1",
    "panel": "#fcfcfc",
    "base": "#ffffff",
    "alt": "#f7f7f7",
    "border": "#bdc3c7",
    "text": "#232629",
    "dim": "#7b8387",
    "accent": "#3daee9",
            "accent_text": "#ffffff",
        "negative": "#da4453",
        "warning": "#f67400",
        "positive": "#1f9d55",
        "hover": "#e3e5e7",
        "header": "#e8eaec",
        "menu": "#ffffff",
        "selection": "#dcf0fb",
    }


def _is_dark(color: QColor) -> bool:
    return (color.red() * 299 + color.green() * 587 + color.blue() * 114) / 1000 < 128


def colors_from_palette(palette: QPalette) -> dict[str, str]:
    """Derive our palette keys from the desktop palette (Breeze Dark, adwaita…)."""
    window = palette.color(QPalette.ColorRole.Window)
    base = palette.color(QPalette.ColorRole.Base)
    button = palette.color(QPalette.ColorRole.Button)
    text = palette.color(QPalette.ColorRole.WindowText)
    highlight = palette.color(QPalette.ColorRole.Highlight)
    highlighted_text = palette.color(QPalette.ColorRole.HighlightedText)
    mid = palette.color(QPalette.ColorRole.Mid)
    dark_mode = _is_dark(window)
    dim = palette.color(QPalette.ColorRole.PlaceholderText)
    if dim == text or dim.lightness() == text.lightness():
        dim = text.lighter(140) if dark_mode else text.darker(140)
    return {
        "bg": window.name(),
        "panel": button.name(),
        "base": base.name(),
        "alt": palette.color(QPalette.ColorRole.AlternateBase).name(),
        "border": mid.name(),
        "text": text.name(),
        "dim": dim.name(),
        "accent": highlight.name(),
        "accent_text": highlighted_text.name(),
        "negative": DARK["negative"] if dark_mode else LIGHT["negative"],
        "warning": DARK["warning"] if dark_mode else LIGHT["warning"],
        "positive": DARK["positive"] if dark_mode else LIGHT["positive"],
        "hover": button.lighter(118).name() if dark_mode else button.darker(104).name(),
        "header": button.darker(105).name() if dark_mode else button.darker(103).name(),
        "menu": "#25282b" if dark_mode else "#ffffff",
        "selection": _selection_color(highlight.name(), base.name(), 0.30 if dark_mode else 0.18),
    }


def _selection_color(accent: str, base: str, ratio: float) -> str:
    """Opaque accent/base blend: subtle selection without compositing seams."""
    accent_color = QColor(accent)
    base_color = QColor(base)
    return QColor(
        round(base_color.red() + (accent_color.red() - base_color.red()) * ratio),
        round(base_color.green() + (accent_color.green() - base_color.green()) * ratio),
        round(base_color.blue() + (accent_color.blue() - base_color.blue()) * ratio),
    ).name()


def build_palette(colors: dict[str, str]) -> QPalette:
    palette = QPalette()
    roles = {
        QPalette.ColorRole.Window: colors["bg"],
        QPalette.ColorRole.WindowText: colors["text"],
        QPalette.ColorRole.Base: colors["base"],
        QPalette.ColorRole.AlternateBase: colors["alt"],
        QPalette.ColorRole.ToolTipBase: colors["menu"],
        QPalette.ColorRole.ToolTipText: colors["text"],
        QPalette.ColorRole.Text: colors["text"],
        QPalette.ColorRole.Button: colors["panel"],
        QPalette.ColorRole.ButtonText: colors["text"],
        QPalette.ColorRole.BrightText: colors["negative"],
        QPalette.ColorRole.Link: colors["accent"],
        QPalette.ColorRole.Highlight: colors["accent"],
        QPalette.ColorRole.HighlightedText: colors["accent_text"],
        QPalette.ColorRole.PlaceholderText: colors["dim"],
        QPalette.ColorRole.Mid: colors["border"],
    }
    for role, value in roles.items():
        palette.setColor(role, QColor(value))
    palette.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.Text,
                     QColor(colors["dim"]))
    palette.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.ButtonText,
                     QColor(colors["dim"]))
    return palette


def _write_indicator(name: str, colors: dict[str, str], kind: str) -> str:
    """Draw check/radio marks Qt style sheets can reference by path."""
    target = cache_dir() / "theme"
    try:
        target.mkdir(parents=True, exist_ok=True)
    except OSError:
        return ""
    path = target / name
    size = 28
    pix = QPixmap(size, size)
    pix.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pix)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    color = QColor(colors["accent_text"])
    if kind == "check":
        pen = QPen(color, 3.4)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        painter.setPen(pen)
        painter.drawPolyline(QPointF(6, 15), QPointF(12, 21), QPointF(22, 7))  # type: ignore[arg-type]
    else:
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(color)
        painter.drawEllipse(QRectF(9, 9, 10, 10))
    painter.end()
    try:
        pix.save(str(path), "PNG")
    except Exception:
        return ""
    return str(path)


def _write_branch(name: str, colors: dict[str, str], kind: str) -> str:
    """Chevrons for expandable rows; without them Qt paints opaque squares."""
    target = cache_dir() / "theme"
    try:
        target.mkdir(parents=True, exist_ok=True)
    except OSError:
        return ""
    path = target / name
    pix = QPixmap(12, 12)
    pix.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pix)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    pen = QPen(QColor(colors["dim"]), 1.8)
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
    painter.setPen(pen)
    if kind == "closed":
        painter.drawPolyline(QPointF(4, 2.5), QPointF(8.5, 6), QPointF(4, 9.5))  # type: ignore[arg-type]
    else:
        painter.drawPolyline(QPointF(2.5, 4), QPointF(6, 8.5), QPointF(9.5, 4))  # type: ignore[arg-type]
    painter.end()
    try:
        pix.save(str(path), "PNG")
    except Exception:
        return ""
    return str(path)


def stylesheet(colors: dict[str, str]) -> str:
    check = _write_indicator("check.png", colors, "check")
    dot = _write_indicator("dot.png", colors, "dot")
    branch_open = _write_branch("branch-open.png", colors, "open")
    branch_closed = _write_branch("branch-closed.png", colors, "closed")
    check_url = f"image: url({check});" if check else ""
    dot_url = f"image: url({dot});" if dot else ""
    branch_rules = ""
    if branch_open and branch_closed:
        branch_rules = f"""
QTreeView::branch {{ background: transparent; border-image: none; image: none; }}
QTreeView::branch:has-children:!has-siblings:closed,
QTreeView::branch:closed:has-children:has-siblings {{ image: url({branch_closed}); }}
QTreeView::branch:open:has-children:!has-siblings,
QTreeView::branch:open:has-children:has-siblings {{ image: url({branch_open}); }}
"""

    return f"""
* {{ outline: none; }}
QWidget {{ color: {colors['text']}; }}
QMainWindow, QDialog {{ background: {colors['bg']}; }}
QAbstractScrollArea {{ background: {colors['base']}; }}

QMenuBar {{ background: {colors['panel']}; border-bottom: 1px solid {colors['border']}; padding: 2px; }}
QMenuBar::item {{ background: transparent; padding: 5px 10px; border-radius: 4px; }}
QMenuBar::item:selected {{ background: {colors['accent']}; color: {colors['accent_text']}; }}
QMenu {{ background: {colors['menu']}; border: 1px solid {colors['border']}; padding: 5px; }}
QMenu::item {{ padding: 6px 30px 6px 28px; border-radius: 4px; }}
QMenu::item:selected {{ background: {colors['accent']}; color: {colors['accent_text']}; }}
QMenu::item:disabled {{ color: {colors['dim']}; }}
QMenu::separator {{ height: 1px; background: {colors['border']}; margin: 5px 10px; }}
QMenu::indicator {{ width: 14px; height: 14px; margin-left: 7px; }}

QToolBar {{ background: {colors['panel']}; border: none; border-bottom: 1px solid {colors['border']};
            spacing: 3px; padding: 5px 6px; }}
QToolBar::separator {{ background: {colors['border']}; width: 1px; margin: 5px 6px; }}
QToolButton {{ background: transparent; border: 1px solid transparent; border-radius: 5px; padding: 4px; }}
QToolButton:hover {{ background: {colors['hover']}; border-color: {colors['border']}; }}
QToolButton:pressed {{ background: {colors['base']}; }}
QToolButton:checked {{ background: {colors['hover']}; border-color: {colors['accent']}; }}

QTabWidget::pane {{ border: 1px solid {colors['border']}; background: {colors['bg']}; top: -1px; }}
QTabBar::tab {{ background: transparent; color: {colors['dim']}; padding: 7px 18px;
                border: 1px solid transparent; border-bottom: 2px solid transparent;
                margin-right: 2px; }}
QTabBar::tab:selected {{ color: {colors['text']}; border-bottom: 2px solid {colors['accent']};
                         background: {colors['bg']}; }}
QTabBar::tab:hover {{ color: {colors['text']}; }}
QTabBar::tab:disabled {{ color: {colors['border']}; }}

QTreeView, QTreeWidget, QTableWidget, QListWidget {{
    background: {colors['base']}; alternate-background-color: {colors['alt']};
    border: 1px solid {colors['border']}; border-radius: 4px;
    selection-background-color: {colors['selection']}; selection-color: {colors['text']};
    show-decoration-selected: 1; }}
QTreeView::item, QTableWidget::item, QListWidget::item {{ padding: 3px 5px; border: 0; }}
QTreeView::item:hover, QTableWidget::item:hover {{ background: {colors['hover']}; }}
QTreeView::item:selected, QTableWidget::item:selected {{ background: {colors['selection']};
                                                         color: {colors['text']}; }}
{branch_rules}
QHeaderView {{ background: {colors['header']}; }}
QHeaderView::section {{ background: {colors['header']}; color: {colors['dim']};
    padding: 6px 7px; border: none; border-right: 1px solid {colors['border']};
    border-bottom: 1px solid {colors['border']}; font-weight: 600; }}
QHeaderView::section:hover {{ color: {colors['text']}; }}
QTableCornerButton::section {{ background: {colors['header']}; border: none; }}

QLineEdit, QPlainTextEdit, QTextEdit, QSpinBox, QDoubleSpinBox, QComboBox, QTimeEdit, QDateEdit {{
    background: {colors['base']}; border: 1px solid {colors['border']}; border-radius: 4px;
    padding: 5px 7px; selection-background-color: {colors['accent']};
    selection-color: {colors['accent_text']}; }}
QLineEdit:focus, QPlainTextEdit:focus, QTextEdit:focus, QSpinBox:focus, QComboBox:focus {{
    border: 1px solid {colors['accent']}; }}
QLineEdit:disabled, QSpinBox:disabled, QComboBox:disabled {{ color: {colors['dim']}; }}
QComboBox::drop-down {{ border: none; width: 20px; }}
QComboBox::down-arrow {{ image: none; border-left: 4px solid transparent;
    border-right: 4px solid transparent; border-top: 5px solid {colors['dim']};
    width: 0; height: 0; margin-right: 6px; }}
QComboBox QAbstractItemView {{ background: {colors['menu']}; border: 1px solid {colors['border']};
    selection-background-color: {colors['accent']}; selection-color: {colors['accent_text']}; }}
QSpinBox::up-button, QSpinBox::down-button {{ background: transparent; width: 15px;
    border-left: 1px solid {colors['border']}; }}
QSpinBox::up-arrow {{ border-left: 3px solid transparent; border-right: 3px solid transparent;
    border-bottom: 4px solid {colors['dim']}; width: 0; height: 0; }}
QSpinBox::down-arrow {{ border-left: 3px solid transparent; border-right: 3px solid transparent;
    border-top: 4px solid {colors['dim']}; width: 0; height: 0; }}

QPushButton {{ background: {colors['panel']}; border: 1px solid {colors['border']};
    border-radius: 4px; padding: 6px 16px; }}
QPushButton:hover {{ background: {colors['hover']}; }}
QPushButton:pressed {{ background: {colors['base']}; }}
QPushButton:disabled {{ color: {colors['dim']}; border-color: {colors['border']}; }}
QPushButton:default {{ border: 1px solid {colors['accent']}; }}
QPushButton[accent="true"] {{ background: {colors['accent']}; color: {colors['accent_text']};
    border: 1px solid {colors['accent']}; font-weight: 600; }}
QPushButton[accent="true"]:hover {{ background: {colors['accent']}; }}
QPushButton[flat="true"] {{ background: transparent; border-color: transparent; }}
QPushButton[flat="true"]:hover {{ background: {colors['hover']}; }}
QPushButton[flat="true"]:checked {{ background: {colors['selection']};
    color: {colors['text']}; }}

QCheckBox, QRadioButton {{ spacing: 7px; }}
QCheckBox::indicator, QRadioButton::indicator {{ width: 15px; height: 15px;
    border: 1px solid {colors['border']}; background: {colors['base']}; }}
QCheckBox::indicator {{ border-radius: 3px; }}
QRadioButton::indicator {{ border-radius: 8px; }}
QCheckBox::indicator:hover, QRadioButton::indicator:hover {{ border-color: {colors['accent']}; }}
QCheckBox::indicator:checked {{ background: {colors['accent']}; border-color: {colors['accent']};
    {check_url} }}
QRadioButton::indicator:checked {{ background: {colors['accent']}; border-color: {colors['accent']};
    {dot_url} }}
QCheckBox::indicator:disabled, QRadioButton::indicator:disabled {{ border-color: {colors['border']}; }}

QProgressBar {{ background: {colors['base']}; border: 1px solid {colors['border']};
    border-radius: 3px; text-align: center; color: {colors['text']}; }}
QProgressBar::chunk {{ background: {colors['accent']}; border-radius: 2px; }}

QScrollBar:vertical {{ background: transparent; width: 12px; margin: 0; }}
QScrollBar::handle:vertical {{ background: {colors['border']}; min-height: 26px;
    border-radius: 5px; margin: 2px; }}
QScrollBar::handle:vertical:hover {{ background: {colors['dim']}; }}
QScrollBar:horizontal {{ background: transparent; height: 12px; margin: 0; }}
QScrollBar::handle:horizontal {{ background: {colors['border']}; min-width: 26px;
    border-radius: 5px; margin: 2px; }}
QScrollBar::handle:horizontal:hover {{ background: {colors['dim']}; }}
QScrollBar::add-line, QScrollBar::sub-line {{ width: 0; height: 0; }}
QScrollBar::add-page, QScrollBar::sub-page {{ background: transparent; }}

QStatusBar {{ background: {colors['panel']}; border-top: 1px solid {colors['border']}; }}
QStatusBar::item {{ border: none; }}
QStatusBar QLabel {{ color: {colors['dim']}; }}
QDockWidget {{ titlebar-close-icon: none; titlebar-normal-icon: none; }}
QDockWidget::title {{ background: {colors['header']}; padding: 6px 8px; border: 1px solid {colors['border']};
    border-bottom: none; }}
QSplitter::handle {{ background: {colors['border']}; }}
QSplitter::handle:horizontal {{ width: 3px; }}
QSplitter::handle:vertical {{ height: 3px; }}
QGroupBox {{ border: 1px solid {colors['border']}; border-radius: 5px; margin-top: 12px;
    padding-top: 10px; }}
QGroupBox::title {{ subcontrol-origin: margin; left: 12px; padding: 0 5px;
    color: {colors['dim']}; font-weight: 600; }}
QLabel[dim="true"] {{ color: {colors['dim']}; }}
QLabel[heading="true"] {{ font-size: 15px; font-weight: 600; }}
QLabel[accent="true"] {{ color: {colors['accent']}; }}
QToolTip {{ background: {colors['menu']}; color: {colors['text']};
    border: 1px solid {colors['border']}; padding: 5px; }}
QScrollArea, QScrollArea > QWidget > QWidget {{ background: transparent; }}
QFrame[role="footer"] {{ background: {colors['panel']}; border-top: 1px solid {colors['border']}; }}
QFrame[role="card"], QLabel[role="card"] {{ background: {colors['panel']};
    border: 1px solid {colors['border']}; border-radius: 5px; padding: 8px; }}
"""


_SYSTEM: dict[str, object] = {}


def _remember_system_style(app: QApplication) -> None:
    if "palette" not in _SYSTEM:
        _SYSTEM["palette"] = QPalette(app.palette())
        try:
            _SYSTEM["style"] = app.style().name()
        except Exception:
            _SYSTEM["style"] = ""


def apply_theme(app: QApplication, mode: str = "auto") -> dict[str, str]:
    """Apply palette + stylesheet; return the colour map for custom painting."""
    _remember_system_style(app)
    if mode == "dark":
        colors = dict(DARK)
        app.setStyle("Fusion")
        app.setPalette(build_palette(colors))
    elif mode == "light":
        colors = dict(LIGHT)
        app.setStyle("Fusion")
        app.setPalette(build_palette(colors))
    else:
        style = str(_SYSTEM.get("style") or "")
        if style:
            try:
                app.setStyle(style)
            except Exception:
                pass
        palette = _SYSTEM.get("palette")
        if isinstance(palette, QPalette):
            app.setPalette(palette)
        colors = colors_from_palette(app.palette())
    app.setStyleSheet(stylesheet(colors))
    return colors


def state_color(colors: dict[str, str], state: str) -> str:
    from .models import State

    return {
        State.ACTIVE: colors["accent"],
        State.FINISHED: colors["positive"],
        State.SKIPPED: colors["positive"],
        State.UNVERIFIED: colors["warning"],
        State.CHALLENGE: colors["warning"],
        State.FAILED: colors["negative"],
        State.OFFLINE: colors["negative"],
        State.PAUSED: colors["warning"],
        State.EXTRACTING: colors["accent"],
        State.QUEUED: colors["dim"],
    }.get(state, colors["dim"])


def state_icon_name(state: str) -> str:
    from .models import State

    return {
        State.ACTIVE: "download",
        State.FINISHED: "check",
        State.SKIPPED: "check",
        State.UNVERIFIED: "check",
        State.CHALLENGE: "captcha",
        State.FAILED: "error",
        State.OFFLINE: "error",
        State.PAUSED: "pause",
        State.EXTRACTING: "archive",
        State.QUEUED: "schedule",
    }.get(state, "download")


__all__ = ["DARK", "LIGHT", "apply_theme", "build_palette", "colors_from_palette",
           "state_color", "state_icon_name", "stylesheet"]
