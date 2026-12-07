"""Quality picker for a yt-dlp link, applied before the download starts."""
from __future__ import annotations

from html import escape

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QHeaderView,
    QLabel,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
)

from ..engine_ytdlp import quality_selector
from ..net import format_size

#: yt-dlp codec strings are long and technical; show the family name instead.
_VIDEO_CODECS = {
    "avc1": "H.264", "avc3": "H.264", "h264": "H.264",
    "hev1": "HEVC", "hvc1": "HEVC", "h265": "HEVC",
    "vp09": "VP9", "vp9": "VP9", "vp8": "VP8",
    "av01": "AV1", "av1": "AV1",
}
_AUDIO_CODECS = {"mp4a": "AAC", "opus": "Opus", "vorbis": "Vorbis",
                 "ac-3": "AC-3", "ec-3": "E-AC-3", "flac": "FLAC"}
_PREFERRED_EXT = {"mp4": 0, "m4a": 1, "webm": 2}


def _codec_label(row: dict) -> str:
    video = str(row.get("vcodec") or "").split(".")[0].lower()
    audio = str(row.get("acodec") or "").split(".")[0].lower()
    parts: list[str] = []
    if video:
        parts.append(_VIDEO_CODECS.get(video, video.upper()))
    if audio:
        parts.append(_AUDIO_CODECS.get(audio, audio.upper()))
    label = " + ".join(parts)
    if row.get("hdr"):
        label = f"{label} {row['hdr']}".strip()
    return label


def _quality_label(row: dict) -> str:
    height = int(row.get("height") or 0)
    if height:
        label = f"{height}p"
    else:
        label = str(row.get("note") or "video")
    fps = int(round(float(row.get("fps") or 0)))
    if fps >= 50:
        label += f"{fps}"
    return label


class QualityDialog(QDialog):
    """Choose one video quality, the audio stream, and the output container."""

    def __init__(self, title: str, formats: list[dict],
                 current: dict | None = None, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Select quality")
        self.resize(680, 470)
        self._formats = [dict(row) for row in formats if isinstance(row, dict)]
        self._current = current if isinstance(current, dict) else {}
        self._video_rows = [row for row in self._formats
                            if not row.get("audio_only") and row.get("id")]
        self._video_rows.sort(key=lambda row: (
            -int(row.get("height") or 0),
            -float(row.get("fps") or 0),
            _PREFERRED_EXT.get(str(row.get("ext") or ""), 9),
            -float(row.get("tbr") or 0),
        ))
        self._audio_rows = sorted(
            (row for row in self._formats if row.get("audio_only") and row.get("id")),
            key=lambda row: (-float(row.get("abr") or 0),
                             _PREFERRED_EXT.get(str(row.get("ext") or ""), 9)),
        )

        layout = QVBoxLayout(self)
        intro = QLabel(
            f"<b>{escape(title)}</b><br>"
            "Pick the video quality to download. Separate video and audio "
            "streams (and split HLS/DASH parts) are assembled into one file."
        )
        intro.setWordWrap(True)
        layout.addWidget(intro)

        self.table = QTableWidget(0, 5)
        self.table.setHorizontalHeaderLabels(
            ["Quality", "Container", "Codec", "FPS", "Size"])
        self.table.verticalHeader().setVisible(False)
        self.table.setSelectionBehavior(
            QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(
            QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.cellDoubleClicked.connect(lambda *_: self.accept())
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        for column in (1, 2, 3, 4):
            header.setSectionResizeMode(column, QHeaderView.ResizeMode.ResizeToContents)
        layout.addWidget(self.table, 1)
        self._fill_table()

        audio_row = QComboBox()
        audio_row.addItem("Audio: best (M4A preferred)", "best-m4a")
        audio_row.addItem("Audio: best available", "best")
        for row in self._audio_rows:
            bitrate = int(round(float(row.get("abr") or 0)))
            ext = str(row.get("ext") or "audio")
            label = f"Audio: {ext} {bitrate} kbps".replace("  ", " ")
            audio_row.addItem(label, str(row["id"]))
        audio_row.setToolTip(
            "The picked video stream is downloaded alone when it already "
            "carries audio; otherwise this audio stream is merged into it.")
        layout.addWidget(audio_row)
        self.audio_box = audio_row

        container_row = QComboBox()
        container_row.addItem("Container: MP4 — one merged file", "mp4")
        container_row.addItem("Container: source (WebM/MKV possible)", "auto")
        container_row.setToolTip(
            "MP4 keeps a single playable file for H.264, VP9/AV1 and "
            "AAC/Opus. The source option keeps whatever container the "
            "streams merge into instead of forcing MP4.")
        layout.addWidget(container_row)
        self.container_box = container_row

        note = QLabel(
            "The pick is stored with the link, so a paused or retried "
            "download uses the same quality.")
        note.setWordWrap(True)
        note.setProperty("dim", True)
        layout.addWidget(note)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok
            | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

        requested = str(self._current.get("video_id") or "")
        index = 0
        for row_index in range(1, self.table.rowCount()):
            item = self.table.item(row_index, 0)
            if item is not None and item.data(Qt.ItemDataRole.UserRole) == requested:
                index = row_index
                break
        self.table.selectRow(index)
        container = str(self._current.get("container") or "mp4")
        if not container:
            container = "auto"
        container_index = self.container_box.findData(container)
        self.container_box.setCurrentIndex(max(0, container_index))
        audio = str(self._current.get("audio") or "best-m4a")
        audio_index = self.audio_box.findData(audio)
        self.audio_box.setCurrentIndex(max(0, audio_index))

    # ------------------------------------------------------------------ build
    def _fill_table(self) -> None:
        rows = [None] + self._video_rows
        self.table.setRowCount(len(rows))
        for index, row in enumerate(rows):
            if row is None:
                values = ["Best available", "auto", "—", "", ""]
                tooltip = "Let yt-dlp pick the highest quality it can merge."
            else:
                fps = int(round(float(row.get("fps") or 0)))
                values = [
                    _quality_label(row),
                    str(row.get("ext") or ""),
                    _codec_label(row),
                    f"{fps}" if fps else "",
                    format_size(int(row.get("size") or 0)) if row.get("size") else "",
                ]
                tooltip = (f"format {row.get('id')}: {row.get('ext')} "
                           f"{_codec_label(row)} {_quality_label(row)}")
            for column, value in enumerate(values):
                item = QTableWidgetItem(value)
                item.setToolTip(tooltip)
                if column == 0 and row is not None:
                    item.setData(Qt.ItemDataRole.UserRole, str(row.get("id") or ""))
                self.table.setItem(index, column, item)

    # ------------------------------------------------------------------ result
    def _selected_row(self) -> dict | None:
        selected = self.table.currentRow()
        if selected <= 0 or selected > len(self._video_rows):
            return None
        return self._video_rows[selected - 1]

    def _audio_size(self, audio: str) -> int:
        for row in self._audio_rows:
            if str(row.get("id")) == audio:
                return int(row.get("size") or 0)
        return 0

    def choice(self) -> dict:
        row = self._selected_row()
        container = str(self.container_box.currentData() or "auto")
        forced = container in ("mp4", "mkv", "webm")
        # ``source`` deliberately has no forced extension; the job keeps the
        # container the streams already use and the visible name stays intact.
        ext = container if forced else ""
        audio = str(self.audio_box.currentData() or "best-m4a")
        size = 0
        if row is None:
            selector = quality_selector("", audio)
            label = "best"
            video_id = ""
        elif row.get("acodec"):
            # This rendition already carries sound; adding an audio stream
            # would produce a duplicate track.
            selector = quality_selector(str(row["id"]), "muxed")
            label = _quality_label(row)
            video_id = str(row["id"])
            audio = "muxed"
            size = int(row.get("size") or 0)
        else:
            selector = quality_selector(str(row["id"]), audio)
            label = _quality_label(row)
            video_id = str(row["id"])
            size = int(row.get("size") or 0) + self._audio_size(audio)
        return {
            "format": selector,
            "container": container,
            "ext": ext,
            "label": f"{label} · {ext or 'source'}",
            "video_id": video_id,
            "audio": audio,
            "size": size,
        }


__all__ = ["QualityDialog", "quality_selector"]
