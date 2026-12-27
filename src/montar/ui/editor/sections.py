# SPDX-License-Identifier: GPL-3.0-or-later
"""Réglages repliables du clip : un titre, un résumé (« 3 modifiés », « 80 % ») et le détail
seulement quand on l'ouvre. Rendus de couleur en vignettes du clip lui-même."""
from __future__ import annotations

from collections.abc import Sequence

from PyQt6.QtCore import QRectF, QSize, Qt, pyqtSignal
from PyQt6.QtGui import QColor, QImage, QPainter, QPainterPath, QPixmap
from PyQt6.QtWidgets import (
    QButtonGroup,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from montar.i18n import _
from montar.ui.theme import theme
from montar.ui.theme.icons import pixmap
from montar.ui.widgets import button, label


class _Header(QPushButton):
    """Titre d'un thème : icône, nom, résumé et chevron ; un clic l'ouvre ou le ferme."""

    def __init__(self, icon: str, title: str) -> None:
        super().__init__()
        self.setProperty("variant", "section")
        self.setCheckable(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAccessibleName(title)
        self.setFixedHeight(38)
        self._icon = icon
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)
        self._mark, self._chevron = QLabel(), QLabel()
        self.title = label(title)
        self.title.setStyleSheet("font-weight: 600;")
        self.summary = label("", "small")
        layout.addWidget(self._mark)
        layout.addWidget(self.title)
        layout.addStretch()
        layout.addWidget(self.summary)
        layout.addWidget(self._chevron)
        for w in (self._mark, self._chevron, self.title, self.summary):
            w.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.toggled.connect(self._paint)
        theme().changed.connect(self._paint)
        self._changed = False
        self._paint()

    def _paint(self, *_args) -> None:
        p = theme().palette
        self._mark.setPixmap(pixmap(self._icon, p.forest if self.isChecked() else p.text_muted,
                                    18))
        self._chevron.setPixmap(pixmap("chevron-down" if self.isChecked() else "chevron-right",
                                       p.text_muted, 16))
        self.summary.setStyleSheet(f"color: {p.forest if self._changed else p.text_muted};")

    def set_summary(self, text: str, changed: bool) -> None:
        self.summary.setText(text)
        self._changed = changed
        self._paint()


class Sections(QWidget):
    """Thèmes empilés ; ceux que l'on ouvre le restent d'un clip à l'autre."""

    def __init__(self, pages: Sequence[tuple[str, str, str, QWidget]], opened: str) -> None:
        super().__init__()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        self.headers: dict[str, _Header] = {}
        self._pages: dict[str, QWidget] = {}
        self._shown = [key for key, *_rest in pages]
        for key, title, icon, widget in pages:
            header = _Header(icon, title)
            header.toggled.connect(lambda _on, k=key: self._apply(k))
            widget.layout().setContentsMargins(0, 0, 0, 12)
            line = QFrame()
            line.setObjectName("Separator")
            line.setFixedHeight(1)
            for w in (header, widget, line):
                layout.addWidget(w)
            line.setProperty("key", key)
            self.headers[key], self._pages[key] = header, widget
            header.line = line  # type: ignore[attr-defined]
            widget.hide()
        layout.addStretch(1)
        self.headers[opened].setChecked(True)

    def _apply(self, key: str) -> None:
        on = key in self._shown
        self.headers[key].setVisible(on)
        self.headers[key].line.setVisible(on)
        self._pages[key].setVisible(on and self.headers[key].isChecked())

    def set_visible_tabs(self, keys: Sequence[str]) -> None:
        if list(keys) == self._shown:
            return
        self._shown = list(keys)
        for key in self.headers:
            self._apply(key)
        if not any(self.headers[k].isChecked() for k in keys):
            self.headers[keys[0]].setChecked(True)

    def show_tab(self, key: str) -> None:
        """Ouvre un thème et referme les autres."""
        for name, header in self.headers.items():
            header.setChecked(name == key)

    def is_open(self, key: str) -> bool:
        return key in self._shown and self.headers[key].isChecked()

    def set_summary(self, key: str, text: str, changed: bool = False) -> None:
        self.headers[key].set_summary(text, changed)


# rendus proposés d'abord, puis ceux de « Plus de rendus » : (filtre, nom court)
LOOKS = (("", "Aucun"), ("warm", "Chaud"), ("cold", "Froid"), ("vintage", "Film"),
         ("bw", "N. et blanc"), ("noir", "Noir"), ("sepia", "Sépia"), ("vivid", "Éclatant"),
         ("fade", "Délavé"))
FIRST_LOOKS = 4
_LOOK_SIZE = QSize(68, 40)
# voile posé sur la vignette pour évoquer le rendu : (couleur, mode, opacité)
_TINTS = {
    "warm": ("#FFA640", QPainter.CompositionMode.CompositionMode_SoftLight, 0.75),
    "cold": ("#3C78FF", QPainter.CompositionMode.CompositionMode_SoftLight, 0.75),
    "vintage": ("#C9A26B", QPainter.CompositionMode.CompositionMode_SourceOver, 0.32),
    "sepia": ("#C08A4A", QPainter.CompositionMode.CompositionMode_Overlay, 0.70),
    "noir": ("#606060", QPainter.CompositionMode.CompositionMode_ColorBurn, 0.45),
    "fade": ("#E8E8E8", QPainter.CompositionMode.CompositionMode_SourceOver, 0.35),
    "vivid": ("#808080", QPainter.CompositionMode.CompositionMode_ColorDodge, 0.25),
}


def look_image(image: QImage, key: str) -> QImage:
    """Vignette évoquant un filtre ; l'aperçu montre le rendu exact."""
    if key in ("bw", "noir", "sepia"):
        image = image.convertToFormat(QImage.Format.Format_Grayscale8)
    out = image.convertToFormat(QImage.Format.Format_ARGB32_Premultiplied)
    if key in _TINTS:
        color, mode, opacity = _TINTS[key]
        painter = QPainter(out)
        painter.setCompositionMode(mode)
        painter.setOpacity(opacity)
        painter.fillRect(out.rect(), QColor(color))
        painter.end()
    return out


class LookPicker(QWidget):
    """Rendus de couleur, chacun montré sur une image du clip."""

    picked = pyqtSignal(str)

    def __init__(self) -> None:
        super().__init__()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 2, 0, 4)
        layout.setSpacing(2)
        grid = QGridLayout()
        grid.setSpacing(4)
        layout.addLayout(grid)
        group = QButtonGroup(self)
        self.tiles: dict[str, QPushButton] = {}
        self._images: dict[str, QLabel] = {}
        for i, (key, name) in enumerate(LOOKS):
            tile = QPushButton()
            tile.setProperty("variant", "look")
            tile.setCheckable(True)
            tile.setCursor(Qt.CursorShape.PointingHandCursor)
            tile.setToolTip(_(name))
            tile.setAccessibleName(_(name))
            tile.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
            tile.setFixedHeight(_LOOK_SIZE.height() + 26)
            box = QVBoxLayout(tile)
            box.setContentsMargins(3, 3, 3, 2)
            box.setSpacing(2)
            image = QLabel()
            image.setAlignment(Qt.AlignmentFlag.AlignCenter)
            text = label(_(name), "small")
            text.setStyleSheet("font-size: 11px;")
            text.setAlignment(Qt.AlignmentFlag.AlignCenter)
            for w in (image, text):
                w.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
                box.addWidget(w)
            tile.clicked.connect(lambda _on=False, k=key: self.picked.emit(k))
            group.addButton(tile)
            grid.addWidget(tile, i // 4, i % 4)
            self.tiles[key], self._images[key] = tile, image
        for column in range(4):
            grid.setColumnStretch(column, 1)
        self.more = button(_("Plus de rendus"), "accent")
        self.more.clicked.connect(lambda: self._show_all(True))
        layout.addWidget(self.more, 0, Qt.AlignmentFlag.AlignLeft)
        self._source: str | None = "?"
        self._show_all(False)

    def _show_all(self, on: bool) -> None:
        for i, (key, _name) in enumerate(LOOKS):
            self.tiles[key].setVisible(on or i < FIRST_LOOKS)
        self.more.setVisible(not on)

    def set_current(self, key: str) -> None:
        self.tiles.get(key, self.tiles[""]).setChecked(True)
        if key in [k for k, _n in LOOKS[FIRST_LOOKS:]]:
            self._show_all(True)

    def set_image(self, path: str | None) -> None:
        """Image du clip montrée sous chaque rendu."""
        if path == self._source:
            return
        self._source = path
        image = QImage(path) if path else QImage()
        if image.isNull():
            image = QImage(136, 80, QImage.Format.Format_ARGB32_Premultiplied)
            image.fill(QColor("#7FA08F"))
        size = _LOOK_SIZE * 2
        image = image.scaled(size, Qt.AspectRatioMode.KeepAspectRatioByExpanding,
                             Qt.TransformationMode.SmoothTransformation)
        image = image.copy((image.width() - size.width()) // 2,
                           (image.height() - size.height()) // 2, size.width(), size.height())
        for key, view in self._images.items():
            view.setPixmap(_rounded(look_image(image, key)))


def _rounded(image: QImage) -> QPixmap:
    pm = QPixmap(image.size())
    pm.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pm)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    path = QPainterPath()
    path.addRoundedRect(QRectF(pm.rect()), 10, 10)
    painter.setClipPath(path)
    painter.drawImage(0, 0, image)
    painter.end()
    pm.setDevicePixelRatio(2.0)
    return pm
