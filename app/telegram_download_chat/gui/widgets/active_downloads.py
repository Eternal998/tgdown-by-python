"""Live per-file download progress table widget."""

from typing import Any, Dict, List, Optional

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QAbstractItemView,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QProgressBar,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)


def _fmt_size(num_bytes: int) -> str:
    val = max(0.0, float(num_bytes or 0))
    for unit in ("B", "KB", "MB", "GB"):
        if val < 1024.0 or unit == "GB":
            if unit in ("B", "KB"):
                return f"{val:.0f} {unit}"
            return f"{val:.1f} {unit}"
        val /= 1024.0
    return f"{val:.1f} GB"


class ActiveDownloadsWidget(QWidget):
    """Displays per-file download progress bars and recent completed files."""

    MAX_RECENT_FINISHED = 8

    def __init__(self, parent=None):
        super().__init__(parent)
        self._active: List[Dict[str, Any]] = []
        self._finished: List[Dict[str, Any]] = []
        self._setup_ui()

    def _setup_ui(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(4)

        header = QHBoxLayout()
        header.setContentsMargins(2, 0, 2, 0)
        self.summary_label = QLabel("当前活跃下载: 0 个文件")
        self.summary_label.setStyleSheet("font-weight: bold;")
        header.addWidget(self.summary_label)
        header.addStretch()
        layout.addLayout(header)

        self.table = QTableWidget(0, 4)
        self.table.setHorizontalHeaderLabels(["文件名", "下载进度", "大小", "状态"])
        self.table.verticalHeader().setVisible(False)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setAlternatingRowColors(True)
        self.table.setShowGrid(False)
        self.table.setFocusPolicy(Qt.NoFocus)

        hh = self.table.horizontalHeader()
        hh.setSectionResizeMode(0, QHeaderView.Stretch)
        hh.setSectionResizeMode(1, QHeaderView.Fixed)
        hh.setSectionResizeMode(2, QHeaderView.Fixed)
        hh.setSectionResizeMode(3, QHeaderView.Fixed)
        self.table.setColumnWidth(1, 170)
        self.table.setColumnWidth(2, 155)
        self.table.setColumnWidth(3, 110)

        layout.addWidget(self.table, 1)

    def clear(self):
        self._active = []
        self._finished = []
        self.table.setRowCount(0)
        self.summary_label.setText("当前活跃下载: 0 个文件")

    def mark_all_stopped(self):
        self._active = []
        self._render()

    def update_state(
        self,
        active_files: Optional[List[Dict[str, Any]]],
        finished_file: Optional[Dict[str, Any]] = None,
    ):
        if active_files is not None:
            self._active = list(active_files)
        if finished_file:
            fid = str(finished_file.get("id") or "")
            # Remove from active snapshot immediately if still present
            if fid:
                self._active = [a for a in self._active if str(a.get("id") or "") != fid]
            self._finished.insert(0, finished_file)
            if len(self._finished) > self.MAX_RECENT_FINISHED:
                self._finished = self._finished[: self.MAX_RECENT_FINISHED]
        self._render()

    def _render(self):
        rows: List[Dict[str, Any]] = []
        for item in self._active:
            rows.append({**item, "_done": False})
        for item in self._finished:
            rows.append({**item, "_done": True})

        self.summary_label.setText(
            f"正在传输: {len(self._active)} 个文件"
            + (f"  |  最近完成: {len(self._finished)} 个" if self._finished else "")
        )

        self.table.setRowCount(len(rows))
        for r_idx, row in enumerate(rows):
            self.table.setRowHeight(r_idx, 28)
            is_done = bool(row.get("_done"))
            name = str(row.get("name") or "")
            total = int(row.get("total") or 0)
            current = total if is_done and row.get("ok", True) else int(row.get("current") or 0)

            # Col 0: filename
            name_item = QTableWidgetItem(name)
            name_item.setToolTip(name)
            if is_done:
                name_item.setForeground(QColor("#94a3b8"))
            self.table.setItem(r_idx, 0, name_item)

            # Col 1: progress bar
            bar = QProgressBar()
            bar.setTextVisible(True)
            bar.setFixedHeight(18)
            if total > 0:
                pct = min(100.0, max(0.0, current / total * 100.0))
                bar.setRange(0, 1000)
                bar.setValue(int(pct * 10))
                bar.setFormat(f"{pct:.1f}%")
            else:
                bar.setRange(0, 0)
                bar.setFormat("...")

            if is_done:
                ok = row.get("ok", True)
                chunk_color = "#16a34a" if ok else "#dc2626"
                if not ok:
                    bar.setRange(0, 100)
                    bar.setValue(0)
                    bar.setFormat("失败")
            else:
                chunk_color = "#0ea5e9"
            bar.setStyleSheet(
                f"""
                QProgressBar {{
                    border: 1px solid #334155;
                    border-radius: 4px;
                    text-align: center;
                    background-color: #1e293b;
                    color: #f8fafc;
                    font-size: 11px;
                    font-weight: bold;
                }}
                QProgressBar::chunk {{
                    background-color: {chunk_color};
                    border-radius: 3px;
                }}
                """
            )
            self.table.setCellWidget(r_idx, 1, bar)

            # Col 2: size string
            if total > 0:
                size_str = (
                    _fmt_size(total)
                    if is_done
                    else f"{_fmt_size(current)} / {_fmt_size(total)}"
                )
            else:
                size_str = _fmt_size(current) if current > 0 else "计算中"
            size_item = QTableWidgetItem(size_str)
            size_item.setTextAlignment(Qt.AlignCenter)
            if is_done:
                size_item.setForeground(QColor("#94a3b8"))
            self.table.setItem(r_idx, 2, size_item)

            # Col 3: mode / status
            if is_done:
                status_text = "✓ 已完成" if row.get("ok", True) else "✗ 失败"
                status_color = "#16a34a" if row.get("ok", True) else "#ef4444"
            else:
                status_text = str(row.get("mode") or "下载中")
                status_color = "#38bdf8" if "多线程" in status_text else "#f59e0b"
            status_item = QTableWidgetItem(status_text)
            status_item.setTextAlignment(Qt.AlignCenter)
            status_item.setForeground(QColor(status_color))
            self.table.setItem(r_idx, 3, status_item)
