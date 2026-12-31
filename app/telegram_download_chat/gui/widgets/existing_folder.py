"""Select and inspect an existing group folder without changing the global download root."""

import os
import threading
from pathlib import Path

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QHBoxLayout, QLabel, QLineEdit, QPushButton, QWidget,
)

from telegram_download_chat.core.media import MEDIA_CATEGORY_ALIASES, scan_folder_summary


_CATEGORY_NAMES = {name for aliases in MEDIA_CATEGORY_ALIASES.values() for name in aliases}


def group_path(text: str) -> Path:
    """Validate the path text without touching a potentially slow network drive."""
    text = text.strip().strip('"')
    if not text:
        raise ValueError("请选择原下载目录中对应的群组文件夹。")
    root = Path(text).expanduser()
    if not root.is_absolute() or root == root.parent or '..' in root.parts:
        raise ValueError("请使用群组文件夹的完整路径，不能选择磁盘根目录。")
    return root


def check_folder(root: Path) -> None:
    if not root.is_dir():
        raise ValueError("群目录不存在或无法访问，请检查路径和网络连接。")
    with os.scandir(root) as entries:
        if root.name.casefold() in _CATEGORY_NAMES and not any(
            e.is_dir(follow_symlinks=False) for e in entries
        ):
            raise ValueError("选中了文件类型目录，请向上选择对应的群组文件夹。")


def export_path(root: Path, subchat: str) -> Path:
    # Keep the original exporter's messages.* intact, including its partials.
    stem = "tgdown_messages"
    if subchat:
        from telegram_download_chat.cli.commands import parse_subchat_id
        try:
            topic = parse_subchat_id(subchat)
            if topic <= 0:
                raise ValueError
        except ValueError as exc:
            raise ValueError("子话题请填写正整数 ID 或 https://t.me/c/群编号/话题编号。") from exc
        stem += f"_subchat_{topic}"
    return root / f"{stem}.json"


class FolderEdit(QLineEdit):
    """Use native Explorer folder drops as well as pasted Windows or UNC paths."""

    def dragEnterEvent(self, event):
        if event.mimeData().hasUrls():
            urls = event.mimeData().urls()
            if len(urls) == 1 and urls[0].isLocalFile():
                event.acceptProposedAction()
            return
        super().dragEnterEvent(event)

    def dropEvent(self, event):
        if event.mimeData().hasUrls():
            urls = event.mimeData().urls()
            if len(urls) == 1 and urls[0].isLocalFile():
                self.setText(os.path.normpath(urls[0].toLocalFile()))
                event.acceptProposedAction()
            return
        super().dropEvent(event)


class FolderPreview(QWidget):
    """Read-only local inventory. The download worker does the real matching."""

    scanned = Signal(int, object)

    def __init__(self, format_bytes, parent=None):
        super().__init__(parent)
        self._format_bytes = format_bytes
        self._generation = 0
        self._path = ""
        self._busy = False
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setInterval(450)
        self._timer.timeout.connect(self._start)
        self.scanned.connect(self._finish)
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        self.label = QLabel()
        self.label.setTextFormat(Qt.PlainText)
        self.label.setWordWrap(True)
        self.label.setToolTip("只统计非空文件。开始后再按话题、文件名或消息 ID 及大小核对。")
        row.addWidget(self.label, 1)
        self.refresh_btn = QPushButton("重新扫描")
        self.refresh_btn.clicked.connect(lambda: self.schedule(self._path, immediate=True))
        row.addWidget(self.refresh_btn)

    def schedule(self, path: str, *, immediate: bool = False):
        self._generation += 1
        self._timer.stop()
        self._path = path.strip()
        self.refresh_btn.setEnabled(False)
        self.label.setStyleSheet("color: #64748b; font-size: 12px;")
        if not self._path:
            self.label.setText("选择群组这一层，例如 D:\\下载\\示例群。请勿选到话题或 videos 文件夹。")
            return
        self.label.setText("正在统计本地文件…")
        self._timer.start(0 if immediate else 450)

    def _start(self):
        if self._busy or not self._path:
            return
        self._busy = True
        generation, path = self._generation, self._path

        def scan():
            try:
                root = group_path(path)
                check_folder(root)
                result = scan_folder_summary(root, max_depth=2)
            except (OSError, ValueError, RuntimeError) as exc:
                result = str(exc)
            try:
                self.scanned.emit(generation, result)
            except RuntimeError:
                pass  # Window closed during a scan.

        threading.Thread(target=scan, daemon=True).start()

    def _finish(self, generation: int, result):
        self._busy = False
        if generation != self._generation:
            if self._path and not self._timer.isActive():
                self._start()
            return
        self.refresh_btn.setEnabled(True)
        if isinstance(result, str):
            self.label.setStyleSheet("color: #c2410c; font-size: 12px;")
            self.label.setText(result)
            return
        self.label.setStyleSheet("color: #0f766e; font-size: 12px; font-weight: 600;")
        self.label.setText(
            f"本地 {result['total_files']:,} 个文件 · {self._format_bytes(result['total_bytes'])}    "
            f"图片 {result['images']:,}    视频 {result['videos']:,}    "
            f"音频 {result['audios']:,}    其他 {result['others']:,}"
        )
