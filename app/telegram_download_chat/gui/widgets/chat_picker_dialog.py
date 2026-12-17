"""Dialog picker for browsing joined Telegram groups, channels, and chats."""

import asyncio
from pathlib import Path
from typing import Any, Dict, List, Optional

from PySide6.QtCore import Qt, QThread, Signal
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
)
from telethon import utils as tl_utils
from telethon.tl.types import Channel, Chat, User

from ...core.auth_utils import TelegramAuth
from ...paths import get_app_dir
from ..utils.config import ConfigManager


class FetchDialogsThread(QThread):
    """Background worker that fetches joined dialogs from Telegram safely."""

    dialogs_loaded = Signal(list)
    failed = Signal(str)

    def run(self):
        try:
            items = asyncio.run(self._fetch())
            self.dialogs_loaded.emit(items)
        except Exception as e:
            msg = str(e)
            if "database is locked" in msg.lower():
                msg = (
                    "当前有下载任务正在占用会话文件 (session.session)，"
                    "请先停止下载或等待下载完成后再读取群组列表。"
                )
            self.failed.emit(msg)

    async def _fetch(self) -> List[Dict[str, Any]]:
        config = ConfigManager()
        config.load()
        settings = config.get("settings", {}) or {}
        api_id = settings.get("api_id")
        api_hash = settings.get("api_hash")
        if not api_id or not api_hash or str(api_id) == "YOUR_API_ID":
            raise RuntimeError("请先在「账号与设置」中填写并保存 API ID 和 API Hash。")

        session_path = Path(
            config.get("session_path") or (get_app_dir() / "session.session")
        )
        if not session_path.exists():
            raise RuntimeError("尚未登录 Telegram 账号，请先在「账号与设置」中登录。")

        proxy_url = settings.get("proxy_url") or None
        auth = TelegramAuth(
            api_id=int(str(api_id).strip()),
            api_hash=str(api_hash).strip(),
            session_path=session_path,
            proxy_url=proxy_url,
        )
        items: List[Dict[str, Any]] = []
        try:
            await auth.initialize()
            if not auth.client or not auth.is_authenticated():
                raise RuntimeError("当前会话未登录或已失效，请重新登录。")

            async for dialog in auth.client.iter_dialogs():
                entity = dialog.entity
                if entity is None:
                    continue

                peer_id = tl_utils.get_peer_id(entity)
                target_id = str(peer_id)
                username = getattr(entity, "username", None) or ""
                extra_flags: List[str] = []

                if isinstance(entity, Channel):
                    if getattr(entity, "megagroup", False):
                        kind = "超级群"
                        group_cat = "group"
                    else:
                        kind = "频道"
                        group_cat = "group"
                    if getattr(entity, "noforwards", False):
                        extra_flags.append("🔒禁止转发(可抓)")
                    if getattr(entity, "restricted", False):
                        extra_flags.append("⚠受限")
                    title = getattr(entity, "title", None) or dialog.name or target_id
                elif isinstance(entity, Chat):
                    kind = "普通群"
                    group_cat = "group"
                    if getattr(entity, "noforwards", False):
                        extra_flags.append("🔒禁止转发(可抓)")
                    if getattr(entity, "deactivated", False):
                        extra_flags.append("已停用")
                    title = getattr(entity, "title", None) or dialog.name or target_id
                elif isinstance(entity, User):
                    if getattr(entity, "deleted", False):
                        kind = "已注销私聊"
                        group_cat = "private"
                    elif getattr(entity, "bot", False):
                        kind = "机器人"
                        group_cat = "private"
                    else:
                        kind = "私聊"
                        group_cat = "private"
                    title = dialog.name or username or target_id
                else:
                    kind = type(entity).__name__
                    group_cat = "group"
                    title = dialog.name or target_id

                items.append(
                    {
                        "title": str(title).strip() or target_id,
                        "target_id": target_id,
                        "kind": kind,
                        "group_cat": group_cat,
                        "username": f"@{username}" if username else "",
                        "flags": " ".join(extra_flags) if extra_flags else "正常",
                    }
                )
        finally:
            await auth.close()

        return items


class ChatPickerDialog(QDialog):
    """Modal dialog to search and pick any joined group, channel, or chat."""

    def __init__(self, parent=None, cached_items: Optional[List[Dict[str, Any]]] = None):
        super().__init__(parent)
        self.setWindowTitle("选择账号已加入的群组 / 频道")
        self.resize(760, 500)
        self._items: List[Dict[str, Any]] = list(cached_items or [])
        self._selected_target: Optional[str] = None
        self._selected_title: Optional[str] = None
        self._worker: Optional[FetchDialogsThread] = None
        self._setup_ui()

        if self._items:
            self._render_table()
            self.status_label.setText(f"已加载缓存列表共 {len(self._items)} 个对话（点「刷新列表」可同步最新）")
        else:
            self._refresh_from_telegram()

    def selected_target(self) -> Optional[str]:
        return self._selected_target

    def selected_title(self) -> Optional[str]:
        return self._selected_title

    def items(self) -> List[Dict[str, Any]]:
        return list(self._items)

    def _setup_ui(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 10, 10, 10)
        layout.setSpacing(8)

        # Top filter bar
        top_row = QHBoxLayout()
        top_row.setSpacing(8)

        self.search_edit = QLineEdit()
        self.search_edit.setClearButtonEnabled(True)
        self.search_edit.setPlaceholderText("搜索群名、@用户名或数字 ID...")
        self.search_edit.textChanged.connect(self._render_table)

        self.cat_combo = QComboBox()
        self.cat_combo.addItem("仅群组与频道", "group")
        self.cat_combo.addItem("全部对话（含私聊）", "all")
        self.cat_combo.addItem("仅私聊 / 已注销", "private")
        self.cat_combo.currentIndexChanged.connect(self._render_table)

        self.refresh_btn = QPushButton("🔄 刷新列表")
        self.refresh_btn.clicked.connect(self._refresh_from_telegram)

        top_row.addWidget(self.search_edit, 1)
        top_row.addWidget(self.cat_combo)
        top_row.addWidget(self.refresh_btn)
        layout.addLayout(top_row)

        # Table
        self.table = QTableWidget(0, 5)
        self.table.setHorizontalHeaderLabels(["名称", "类型", "抓取出入口 ID", "用户名", "状态"])
        self.table.verticalHeader().setVisible(False)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setAlternatingRowColors(True)
        self.table.itemDoubleClicked.connect(self._accept_selected)

        hh = self.table.horizontalHeader()
        hh.setSectionResizeMode(0, QHeaderView.Stretch)
        hh.setSectionResizeMode(1, QHeaderView.Fixed)
        hh.setSectionResizeMode(2, QHeaderView.Fixed)
        hh.setSectionResizeMode(3, QHeaderView.Fixed)
        hh.setSectionResizeMode(4, QHeaderView.Fixed)
        self.table.setColumnWidth(1, 90)
        self.table.setColumnWidth(2, 130)
        self.table.setColumnWidth(3, 130)
        self.table.setColumnWidth(4, 125)
        layout.addWidget(self.table, 1)

        # Bottom bar
        bottom_row = QHBoxLayout()
        self.status_label = QLabel("准备就绪")
        self.status_label.setStyleSheet("color: #64748b;")
        bottom_row.addWidget(self.status_label, 1)

        self.ok_btn = QPushButton("选择此群组/频道")
        self.ok_btn.setDefault(True)
        self.ok_btn.setStyleSheet(
            "QPushButton { background-color: #4CAF50; color: white; font-weight: bold; padding: 6px 14px; border-radius: 4px; }"
        )
        self.ok_btn.clicked.connect(self._accept_selected)

        cancel_btn = QPushButton("取消")
        cancel_btn.clicked.connect(self.reject)

        bottom_row.addWidget(self.ok_btn)
        bottom_row.addWidget(cancel_btn)
        layout.addLayout(bottom_row)

    def _refresh_from_telegram(self):
        if self._worker and self._worker.isRunning():
            return
        self.refresh_btn.setEnabled(False)
        self.ok_btn.setEnabled(False)
        self.status_label.setText("正在从 Telegram 读取你的群组和频道列表，请稍候...")

        self._worker = FetchDialogsThread(self)
        self._worker.dialogs_loaded.connect(self._on_loaded)
        self._worker.failed.connect(self._on_failed)
        self._worker.start()

    def _on_loaded(self, items: List[Dict[str, Any]]):
        self._items = items
        self.refresh_btn.setEnabled(True)
        self.ok_btn.setEnabled(True)
        self.status_label.setText(
            f"共读取到 {len(items)} 个对话（双击任意行即可直接填入）"
        )
        self._render_table()

    def _on_failed(self, err: str):
        self.refresh_btn.setEnabled(True)
        self.ok_btn.setEnabled(True)
        self.status_label.setText(f"读取失败: {err}")

    def _render_table(self):
        keyword = self.search_edit.text().strip().lower()
        cat_filter = self.cat_combo.currentData()

        filtered = []
        for item in self._items:
            if cat_filter != "all" and item.get("group_cat") != cat_filter:
                continue
            if keyword:
                hay = (
                    f"{item.get('title','')} {item.get('target_id','')} "
                    f"{item.get('username','')} {item.get('kind','')}"
                ).lower()
                if keyword not in hay:
                    continue
            filtered.append(item)

        self.table.setRowCount(len(filtered))
        for row_idx, item in enumerate(filtered):
            self.table.setRowHeight(row_idx, 28)

            title_item = QTableWidgetItem(item["title"])
            title_item.setData(Qt.UserRole, item["target_id"])
            title_item.setToolTip(item["title"])

            kind_item = QTableWidgetItem(item["kind"])
            kind_item.setTextAlignment(Qt.AlignCenter)

            id_item = QTableWidgetItem(item["target_id"])
            id_item.setTextAlignment(Qt.AlignCenter)

            user_item = QTableWidgetItem(item["username"] or "-")
            user_item.setTextAlignment(Qt.AlignCenter)

            flags_text = item["flags"]
            flag_item = QTableWidgetItem(flags_text)
            flag_item.setTextAlignment(Qt.AlignCenter)
            if "禁止转发" in flags_text:
                flag_item.setForeground(QColor("#d97706"))
            elif "受限" in flags_text or "停用" in flags_text:
                flag_item.setForeground(QColor("#dc2626"))
            else:
                flag_item.setForeground(QColor("#16a34a"))

            self.table.setItem(row_idx, 0, title_item)
            self.table.setItem(row_idx, 1, kind_item)
            self.table.setItem(row_idx, 2, id_item)
            self.table.setItem(row_idx, 3, user_item)
            self.table.setItem(row_idx, 4, flag_item)

    def _accept_selected(self):
        row = self.table.currentRow()
        if row < 0:
            if self.table.rowCount() > 0:
                row = 0
            else:
                return
        item = self.table.item(row, 0)
        if item:
            self._selected_target = item.data(Qt.UserRole)
            self._selected_title = item.text()
            self.accept()

    def closeEvent(self, event):
        if self._worker and self._worker.isRunning():
            self._worker.wait(2000)
        super().closeEvent(event)
