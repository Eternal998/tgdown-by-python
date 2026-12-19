"""Download tab for the Telegram Download Chat GUI."""

import logging
from pathlib import Path
import threading
from typing import Any, Dict

from PySide6.QtCore import QDate, QPropertyAnimation, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDateEdit,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from telegram_download_chat.paths import get_downloads_dir

CHAT_HINT_ITEMS = [
    ("收藏夹 (Saved Messages)", "me"),
    ("用户或公开群组/频道", "@username 或 t.me/xxx 链接"),
    ("私有群组 / 频道 ID", "123456（频道/超级群通常为 -100...）"),
    ("整个聊天分组", "folder:Work"),
]


def _format_bytes(size: int) -> str:
    """Format byte count into human-readable B / KB / MB / GB string."""
    val = max(0.0, float(size or 0))
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if val < 1024.0 or unit == "TB":
            if unit in ("B", "KB"):
                return f"{val:.0f} {unit}"
            return f"{val:.2f} {unit}"
        val /= 1024.0
    return f"{val:.2f} TB"


def _chat_hint_tooltip() -> str:
    """Plain-text hint for the Chat field tooltip."""
    lines = ["可输入的目标格式："]
    lines += [f"• {label} — {example}" for label, example in CHAT_HINT_ITEMS]
    return "\n".join(lines)


class DownloadTab(QWidget):
    """Download tab for the Telegram Download Chat GUI."""

    download_started = Signal(list, str)  # cmd_args, output_dir
    download_stopped = Signal()
    completion_checked = Signal(int, dict)  # seq, verdict dict

    def __init__(self, parent=None):
        super().__init__(parent)
        self._loading_settings = False
        self._debug_enabled = False
        self._stt_enabled = False
        self._filter_expanded = False
        self._cached_dialogs = []
        self._id_to_name: Dict[str, str] = {}
        self._name_to_id: Dict[str, str] = {}
        self._bound_chat_id: str = ""
        self._bound_chat_name: str = ""
        self._completion_seq = 0
        self._hot_save_timer = QTimer(self)
        self._hot_save_timer.setSingleShot(True)
        self._hot_save_timer.setInterval(300)
        self._hot_save_timer.timeout.connect(self._save_hot_settings)

        self._form_save_timer = QTimer(self)
        self._form_save_timer.setSingleShot(True)
        self._form_save_timer.setInterval(400)
        self._form_save_timer.timeout.connect(self._save_settings)

        self._completion_timer = QTimer(self)
        self._completion_timer.setSingleShot(True)
        self._completion_timer.setInterval(200)
        self._completion_timer.timeout.connect(self.refresh_completion_status)

        self.completion_checked.connect(self._on_completion_checked)
        self._setup_ui()
        self._connect_signals()
        self._load_settings()

    def _is_date_set(self, date_edit: QDateEdit) -> bool:
        return date_edit.date() > date_edit.minimumDate()

    def _setup_ui(self):
        outer_layout = QVBoxLayout(self)
        outer_layout.setContentsMargins(6, 6, 6, 6)
        outer_layout.setSpacing(8)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.NoFrame)

        content = QWidget()
        layout = QVBoxLayout(content)
        layout.setContentsMargins(2, 2, 6, 2)
        layout.setSpacing(10)

        self._setup_target_and_path_group(layout)
        self._setup_options_and_speed_group(layout)
        self._setup_filter_group(layout)
        layout.addStretch()

        scroll.setWidget(content)
        outer_layout.addWidget(scroll, 1)

        self._setup_buttons(outer_layout)

    def _setup_target_and_path_group(self, parent_layout: QVBoxLayout):
        group = QGroupBox("目标频道与保存路径")
        form = QFormLayout(group)
        form.setContentsMargins(10, 12, 10, 10)
        form.setSpacing(8)

        self.chat_edit = QLineEdit()
        self.chat_edit.setClearButtonEnabled(True)
        font = self.chat_edit.font()
        font.setPointSize(max(11, font.pointSize() + 2))
        self.chat_edit.setFont(font)
        self.chat_edit.setPlaceholderText("显示群组名称，或手动输入 @用户名 / 链接 / ID")
        self.chat_edit.setToolTip(_chat_hint_tooltip())
        self.chat_edit.setMinimumHeight(34)

        self.chat_history_combo = QComboBox()
        self.chat_history_combo.setMinimumWidth(150)
        self.chat_history_combo.setMaximumWidth(220)
        self.chat_history_combo.setToolTip("快速选择历史抓取过的频道/群组")

        self.pick_chat_btn = QPushButton("🔄 获取群组列表")
        self.pick_chat_btn.setToolTip("从当前已登录 Telegram 账号读取所有已加入的群组/频道（含私有群与锁定群）")
        self.pick_chat_btn.clicked.connect(self._open_chat_picker)

        chat_row = QHBoxLayout()
        chat_row.setSpacing(6)
        chat_row.addWidget(self.chat_edit, 1)
        chat_row.addWidget(self.chat_history_combo)
        chat_row.addWidget(self.pick_chat_btn)
        form.addRow("频道 / 群组:", chat_row)

        self.selected_chat_info_label = QLabel("未选择目标")
        self.selected_chat_info_label.setStyleSheet("color: #64748b; font-size: 12px;")
        form.addRow("", self.selected_chat_info_label)

        self.completion_status_label = QLabel("⏳ 等待选择目标…")
        self.completion_status_label.setWordWrap(True)
        self.completion_status_label.setStyleSheet("color: #64748b; font-size: 12px;")

        self.check_completion_btn = QPushButton("🔍 核验完成度")
        self.check_completion_btn.setMaximumWidth(115)
        self.check_completion_btn.setToolTip(
            "检查当前聊天的本地下载目录、消息、断点 (.part) 及所有已勾选项是否完整下载完毕"
        )
        self.check_completion_btn.clicked.connect(
            lambda: self.refresh_completion_status(force=True)
        )

        comp_row = QHBoxLayout()
        comp_row.setSpacing(6)
        comp_row.addWidget(self.completion_status_label, 1)
        comp_row.addWidget(self.check_completion_btn, 0, Qt.AlignTop)
        form.addRow("完成状态:", comp_row)

        self.download_dir_edit = QLineEdit()
        self.download_dir_edit.setPlaceholderText(str(get_downloads_dir()))
        self.download_dir_edit.setToolTip("所有聊天记录、评论和媒体文件的默认保存目录")
        btn_dir = QPushButton("更改目录…")
        btn_dir.clicked.connect(self._browse_download_dir)
        btn_open_dir = QPushButton("打开目录")
        btn_open_dir.clicked.connect(self._open_current_download_dir)

        dir_row = QHBoxLayout()
        dir_row.setSpacing(6)
        dir_row.addWidget(self.download_dir_edit, 1)
        dir_row.addWidget(btn_dir)
        dir_row.addWidget(btn_open_dir)
        form.addRow("保存目录:", dir_row)

        parent_layout.addWidget(group)

    def _setup_options_and_speed_group(self, parent_layout: QVBoxLayout):
        group = QGroupBox("下载内容与速度优化")
        vbox = QVBoxLayout(group)
        vbox.setContentsMargins(10, 12, 10, 10)
        vbox.setSpacing(8)

        grid = QGridLayout()
        grid.setHorizontalSpacing(18)
        grid.setVerticalSpacing(6)

        self.media_chk = QCheckBox("下载媒体文件 (图片/视频/音频/文档)")
        self.comments_chk = QCheckBox("抓取频道评论区")
        self.html_chk = QCheckBox("导出 HTML 交互网页")
        self.pdf_chk = QCheckBox("导出 PDF 文档")
        self.overwrite_chk = QCheckBox("覆盖已存在文件")

        self.comments_limit_combo = QComboBox()
        self.comments_limit_combo.addItem("不限制", None)
        for preset in (10, 50, 100, 500, 1000):
            self.comments_limit_combo.addItem(f"最多 {preset} 条/帖", preset)
        self.comments_limit_combo.setMaximumWidth(140)
        self.comments_limit_combo.setEnabled(False)
        self.comments_chk.toggled.connect(self.comments_limit_combo.setEnabled)

        comments_row = QHBoxLayout()
        comments_row.setContentsMargins(0, 0, 0, 0)
        comments_row.setSpacing(6)
        comments_row.addWidget(self.comments_chk)
        comments_row.addWidget(self.comments_limit_combo)
        comments_row.addStretch()

        grid.addWidget(self.media_chk, 0, 0)
        grid.addLayout(comments_row, 0, 1)
        grid.addWidget(self.html_chk, 1, 0)
        grid.addWidget(self.pdf_chk, 1, 1)
        grid.addWidget(self.overwrite_chk, 2, 0)

        from ..utils.styles import style_checkboxes

        style_checkboxes(
            [
                self.overwrite_chk,
                self.media_chk,
                self.html_chk,
                self.pdf_chk,
                self.comments_chk,
            ],
            self,
        )
        vbox.addLayout(grid)

        speed_row = QHBoxLayout()
        speed_row.setSpacing(10)

        self.media_concurrency_spin = QSpinBox()
        self.media_concurrency_spin.setRange(1, 16)
        self.media_concurrency_spin.setValue(8)
        self.media_concurrency_spin.setToolTip("同时下载的媒体文件数（支持下载中热切换）")

        self.parallel_conn_spin = QSpinBox()
        self.parallel_conn_spin.setRange(1, 16)
        self.parallel_conn_spin.setValue(4)
        self.parallel_conn_spin.setToolTip("单文件分片并行连接数（支持下载中热切换，遇限流自动降级并会稳定后自动恢复）")

        self.parallel_threshold_spin = QDoubleSpinBox()
        self.parallel_threshold_spin.setRange(0.0, 50.0)
        self.parallel_threshold_spin.setSingleStep(0.5)
        self.parallel_threshold_spin.setDecimals(1)
        self.parallel_threshold_spin.setValue(0.5)
        self.parallel_threshold_spin.setSuffix(" MB")
        self.parallel_threshold_spin.setToolTip("超过该大小启用多线程加速（支持下载中热切换）")

        speed_row.addWidget(QLabel("并发文件数:"))
        speed_row.addWidget(self.media_concurrency_spin)
        speed_row.addSpacing(6)
        speed_row.addWidget(QLabel("单文件连接数:"))
        speed_row.addWidget(self.parallel_conn_spin)
        speed_row.addSpacing(6)
        speed_row.addWidget(QLabel("多线程阈值:"))
        speed_row.addWidget(self.parallel_threshold_spin)
        speed_row.addStretch()

        vbox.addLayout(speed_row)

        order_row = QHBoxLayout()
        order_row.setSpacing(10)

        self.download_order_combo = QComboBox()
        self.download_order_combo.addItem("先图片/文档，后视频（推荐）", "images_first")
        self.download_order_combo.addItem("从小到大（按文件体积优先）", "small_first")
        self.download_order_combo.addItem("先视频，后图片", "videos_first")
        self.download_order_combo.addItem("按消息原本顺序", "default")
        self.download_order_combo.setToolTip("支持下载中随时热切换下一批文件的下载顺序")

        self.hot_status_label = QLabel("💡 以上速度与顺序参数支持下载中实时热切换")
        self.hot_status_label.setStyleSheet("color: #64748b; font-size: 12px;")

        order_row.addWidget(QLabel("下载先后顺序:"))
        order_row.addWidget(self.download_order_combo)
        order_row.addSpacing(8)
        order_row.addWidget(self.hot_status_label)
        order_row.addStretch()

        vbox.addLayout(order_row)
        parent_layout.addWidget(group)

    def _setup_filter_group(self, parent_layout: QVBoxLayout):
        container = QWidget()
        v = QVBoxLayout(container)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(4)

        self.filter_toggle_btn = QToolButton()
        self.filter_toggle_btn.setText("▶ 范围、日期与高级筛选（点击展开）")
        self.filter_toggle_btn.setAutoRaise(True)
        self.filter_toggle_btn.setCursor(Qt.PointingHandCursor)
        self.filter_toggle_btn.setStyleSheet("QToolButton { font-weight: bold; border: none; }")
        self.filter_toggle_btn.clicked.connect(self._toggle_filter_section)
        v.addWidget(self.filter_toggle_btn, 0, Qt.AlignLeft)

        self.settings_widget = QGroupBox()
        self.settings_widget.setVisible(False)
        settings_form = QFormLayout(self.settings_widget)
        settings_form.setContentsMargins(10, 10, 10, 10)
        settings_form.setSpacing(6)

        self.last_days_spin = QSpinBox()
        self.last_days_spin.setRange(0, 3650)
        self.last_days_spin.setSpecialValueText("不限")
        self.last_days_spin.setMaximumWidth(120)

        days_row = QHBoxLayout()
        days_row.setSpacing(6)
        days_row.addWidget(self.last_days_spin)
        for label, val in [("全部", 0), ("近7天", 7), ("近30天", 30), ("近90天", 90)]:
            btn = QPushButton(label)
            btn.setMaximumWidth(64)
            btn.clicked.connect(lambda _=False, v_days=val: self.last_days_spin.setValue(v_days))
            days_row.addWidget(btn)
        days_row.addStretch()
        settings_form.addRow("最近天数:", days_row)

        self.limit_spin = QSpinBox()
        self.limit_spin.setRange(0, 1000000)
        self.limit_spin.setSpecialValueText("不限")
        self.limit_spin.setMaximumWidth(160)
        settings_form.addRow("消息数量上限:", self.limit_spin)

        self.until_edit = QDateEdit()
        self.until_edit.setCalendarPopup(True)
        self.until_edit.setDisplayFormat("yyyy-MM-dd")
        self.until_edit.setSpecialValueText(" ")
        self.until_edit.setMinimumDate(QDate(1900, 1, 1))
        self.until_edit.setDate(self.until_edit.minimumDate())
        self.until_edit.setMaximumWidth(140)

        self.from_edit = QDateEdit()
        self.from_edit.setCalendarPopup(True)
        self.from_edit.setDisplayFormat("yyyy-MM-dd")
        self.from_edit.setSpecialValueText(" ")
        self.from_edit.setMinimumDate(QDate(1900, 1, 1))
        self.from_edit.setDate(self.from_edit.minimumDate())
        self.from_edit.setMaximumWidth(140)

        clear_dates_btn = QPushButton("清除日期")
        clear_dates_btn.clicked.connect(self._clear_dates)

        dates_layout = QHBoxLayout()
        dates_layout.addWidget(QLabel("开始:"))
        dates_layout.addWidget(self.until_edit)
        dates_layout.addSpacing(8)
        dates_layout.addWidget(QLabel("结束:"))
        dates_layout.addWidget(self.from_edit)
        dates_layout.addSpacing(8)
        dates_layout.addWidget(clear_dates_btn)
        dates_layout.addStretch()
        settings_form.addRow("日期范围:", dates_layout)

        self.sort_combo = QComboBox()
        self.sort_combo.addItem("正序 (从旧到新)", "asc")
        self.sort_combo.addItem("倒序 (从新到旧)", "desc")
        self.sort_combo.setMaximumWidth(160)

        self.split_combo = QComboBox()
        self.split_combo.addItem("不拆分文件", None)
        self.split_combo.addItem("按月拆分", "month")
        self.split_combo.addItem("按年拆分", "year")
        self.split_combo.addItem("按话题拆分 (仅论坛话题群)", "topics")
        self.split_combo.setMaximumWidth(180)

        sort_split_row = QHBoxLayout()
        sort_split_row.addWidget(self.sort_combo)
        sort_split_row.addSpacing(12)
        sort_split_row.addWidget(QLabel("拆分方式:"))
        sort_split_row.addWidget(self.split_combo)
        sort_split_row.addStretch()
        settings_form.addRow("排序方式:", sort_split_row)

        self.output_edit = QLineEdit()
        self.output_edit.setClearButtonEnabled(True)
        self.output_edit.setPlaceholderText("留空则按频道名自动保存到上方目录")
        btn_out = QPushButton("选择文件…")
        btn_out.clicked.connect(self._browse_output)
        out_row = QHBoxLayout()
        out_row.addWidget(self.output_edit, 1)
        out_row.addWidget(btn_out)
        settings_form.addRow("指定输出文件:", out_row)

        self.subchat_edit = QLineEdit()
        self.subchat_edit.setClearButtonEnabled(True)
        self.subchat_edit.setPlaceholderText("留空下载主聊天；填话题/子群 URL 或 ID")
        settings_form.addRow("子话题 (Subchat):", self.subchat_edit)

        self.user_edit = QLineEdit()
        self.user_edit.setClearButtonEnabled(True)
        self.user_edit.setPlaceholderText("仅下载指定发言人：@username 或 user_id")
        settings_form.addRow("按用户筛选:", self.user_edit)

        v.addWidget(self.settings_widget)
        parent_layout.addWidget(container)

    def _clear_dates(self):
        self.until_edit.setDate(self.until_edit.minimumDate())
        self.from_edit.setDate(self.from_edit.minimumDate())

    def _toggle_filter_section(self):
        self._apply_filter_expanded(not self._filter_expanded)
        self._schedule_form_save()

    def _apply_filter_expanded(self, visible: bool):
        self._filter_expanded = bool(visible)
        self.settings_widget.setVisible(self._filter_expanded)
        self.filter_toggle_btn.setText(
            "▼ 范围、日期与高级筛选" if self._filter_expanded else "▶ 范围、日期与高级筛选（点击展开）"
        )

    def _setup_buttons(self, parent_layout):
        btn_layout = QHBoxLayout()
        btn_layout.setSpacing(10)

        self.start_btn = QPushButton("▶ 开始下载")
        self.start_btn.setFixedHeight(38)
        self.start_btn.setCursor(Qt.PointingHandCursor)
        self.start_btn.setStyleSheet("""
            QPushButton {
                background-color: #4CAF50;
                color: white;
                border: none;
                border-radius: 4px;
                font-weight: bold;
                padding: 8px 18px;
                min-width: 120px;
            }
            QPushButton:disabled {
                background-color: #666666;
                color: #aaaaaa;
            }
            QPushButton:hover:enabled {
                background-color: #45a049;
            }
            QPushButton:pressed:enabled {
                background-color: #3d8b40;
            }
        """)
        btn_layout.addWidget(self.start_btn)

        self.loading_label = QLabel("")
        self.loading_label.setFixedSize(24, 24)
        self.loading_label.setAlignment(Qt.AlignCenter)
        self.loading_label.hide()
        btn_layout.addWidget(self.loading_label)

        self.stop_btn = QPushButton("■ 停止")
        self.stop_btn.setFixedHeight(38)
        self.stop_btn.setCursor(Qt.PointingHandCursor)
        self.stop_btn.setEnabled(False)
        self.stop_btn.setToolTip("立即停止下载并保留半截文件进度（下次可续传）")
        self.stop_btn.setStyleSheet("""
            QPushButton {
                background-color: #f44336;
                color: white;
                border: none;
                border-radius: 4px;
                font-weight: bold;
                padding: 8px 16px;
                min-width: 85px;
            }
            QPushButton:disabled {
                background-color: #666666;
                color: #aaaaaa;
            }
            QPushButton:hover:enabled {
                background-color: #d32f2f;
            }
            QPushButton:pressed:enabled {
                background-color: #b71c1c;
            }
        """)
        btn_layout.addWidget(self.stop_btn)

        btn_layout.addStretch()

        button_container = QWidget()
        button_container.setLayout(btn_layout)
        parent_layout.addWidget(button_container)

        # Dual progress panel: total size (bytes) + task/file count
        self.progress_panel = QGroupBox("下载进度")
        progress_form = QFormLayout(self.progress_panel)
        progress_form.setContentsMargins(10, 10, 10, 8)
        progress_form.setSpacing(6)

        self.bytes_progress_bar = QProgressBar()
        self.bytes_progress_bar.setTextVisible(True)
        self.bytes_progress_bar.setRange(0, 1000)
        self.bytes_progress_bar.setValue(0)
        self.bytes_progress_bar.setFixedHeight(22)
        self.bytes_progress_bar.setFormat("0 B / 0 B (0.0%)")
        self.bytes_progress_bar.setStyleSheet("""
            QProgressBar {
                border: 1px solid #334155;
                border-radius: 5px;
                text-align: center;
                background-color: #1e293b;
                color: #f8fafc;
                font-weight: bold;
            }
            QProgressBar::chunk {
                background-color: #0ea5e9;
                border-radius: 4px;
            }
        """)
        progress_form.addRow("总大小:", self.bytes_progress_bar)

        self.progress = QProgressBar()
        self.progress.setTextVisible(True)
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        self.progress.setFixedHeight(22)
        self.progress.setFormat("待机")

        from ..utils.styles import style_progress_bar

        style_progress_bar(self.progress)

        self.progress_animation = QPropertyAnimation(self.progress, b"value")
        self.progress_animation.setDuration(2000)
        self.progress_animation.setStartValue(0)
        self.progress_animation.setEndValue(100)
        self.progress_animation.setLoopCount(-1)

        progress_form.addRow("文件/消息:", self.progress)
        parent_layout.addWidget(self.progress_panel)

    def _connect_signals(self):
        self.start_btn.clicked.connect(self.start_download)
        self.stop_btn.clicked.connect(self.stop_download)
        self.chat_edit.returnPressed.connect(self.start_download)
        self.chat_history_combo.currentIndexChanged.connect(self._on_history_selected)

        # Hot-reload signals for speed and priority parameters
        self.media_concurrency_spin.valueChanged.connect(self._schedule_hot_save)
        self.parallel_conn_spin.valueChanged.connect(self._schedule_hot_save)
        self.parallel_threshold_spin.valueChanged.connect(self._schedule_hot_save)
        self.download_order_combo.currentIndexChanged.connect(self._schedule_hot_save)

        # Auto-save all form & filter selections so nothing is lost on exit
        self.chat_edit.textChanged.connect(self._on_chat_text_changed)
        for line_edit in (
            self.chat_edit,
            self.download_dir_edit,
            self.output_edit,
            self.subchat_edit,
            self.user_edit,
        ):
            line_edit.textChanged.connect(self._schedule_form_save)
        self.limit_spin.valueChanged.connect(self._schedule_form_save)
        self.last_days_spin.valueChanged.connect(self._schedule_form_save)
        self.until_edit.dateChanged.connect(self._schedule_form_save)
        self.from_edit.dateChanged.connect(self._schedule_form_save)
        self.sort_combo.currentIndexChanged.connect(self._schedule_form_save)
        self.split_combo.currentIndexChanged.connect(self._schedule_form_save)
        self.comments_limit_combo.currentIndexChanged.connect(self._schedule_form_save)
        for chk in (
            self.media_chk,
            self.comments_chk,
            self.html_chk,
            self.pdf_chk,
            self.overwrite_chk,
        ):
            chk.toggled.connect(self._schedule_form_save)

    def _schedule_form_save(self, *_args):
        if self._loading_settings:
            return
        self._form_save_timer.start()
        self._schedule_completion_check()

    def _schedule_completion_check(self, *_args):
        if self._loading_settings:
            return
        self._completion_timer.start()

    def _collect_completion_options(self) -> Dict[str, Any]:
        return {
            "media": self.media_chk.isChecked(),
            "comments": self.comments_chk.isChecked(),
            "comments_limit": self.comments_limit_combo.currentData(),
            "html": self.html_chk.isChecked(),
            "pdf": self.pdf_chk.isChecked(),
            "limit": self.limit_spin.value(),
            "last_days": self.last_days_spin.value(),
            "min_date": (
                self.until_edit.date().toString("yyyy-MM-dd")
                if self._is_date_set(self.until_edit)
                else ""
            ),
            "max_date": (
                self.from_edit.date().toString("yyyy-MM-dd")
                if self._is_date_set(self.from_edit)
                else ""
            ),
            "subchat": self.subchat_edit.text().strip(),
            "user": self.user_edit.text().strip(),
            "split": self.split_combo.currentData() or "",
        }

    def refresh_completion_status(self, force: bool = False, sync: bool = False):
        """Check locally whether all checked options for the selected chat are complete."""
        from telegram_download_chat.core.completion import inspect_chat_completion

        self._completion_seq += 1
        seq = self._completion_seq
        base_dir = self._current_download_dir()
        target = self._resolve_chat_target()
        known_name = self._bound_chat_name or self._lookup_chat_name(target)
        opts = self._collect_completion_options()
        out_file = self.output_edit.text().strip()

        if force and hasattr(self, "completion_status_label"):
            self.completion_status_label.setText("⏳ 正在核验本地文件与已勾选项…")
            self.completion_status_label.setStyleSheet("color: #64748b; font-size: 12px;")

        if sync:
            res = inspect_chat_completion(
                base_dir,
                target,
                opts,
                chat_name=known_name,
                output_file=out_file,
            )
            self._on_completion_checked(seq, res)
            return

        def _bg():
            try:
                res = inspect_chat_completion(
                    base_dir,
                    target,
                    opts,
                    chat_name=known_name,
                    output_file=out_file,
                )
            except Exception as exc:
                res = {
                    "state": "not_started",
                    "headline": f"核验异常: {exc}",
                    "issues": [],
                    "done_parts": [],
                    "chat_dir": "",
                }
            self.completion_checked.emit(seq, res)

        threading.Thread(target=_bg, daemon=True).start()

    def _on_completion_checked(self, seq: int, result: Dict[str, Any]):
        if seq != self._completion_seq or not hasattr(self, "completion_status_label"):
            return
        state = result.get("state", "idle")
        headline = str(result.get("headline") or "")
        issues = result.get("issues") or []
        done_parts = result.get("done_parts") or []
        chat_dir = str(result.get("chat_dir") or "")

        self.completion_status_label.setText(headline)
        if state == "complete":
            self.completion_status_label.setStyleSheet(
                "color: #15803d; font-size: 12px; font-weight: bold;"
            )
        elif state == "incomplete":
            self.completion_status_label.setStyleSheet(
                "color: #d97706; font-size: 12px; font-weight: bold;"
            )
        else:
            self.completion_status_label.setStyleSheet("color: #64748b; font-size: 12px;")

        tip_lines = []
        if chat_dir:
            tip_lines.append(f"本地目录: {chat_dir}")
        if done_parts:
            tip_lines.append("已完成: " + " | ".join(done_parts))
        if issues:
            tip_lines.append("未完成项:\n" + "\n".join(f"• {x}" for x in issues))
        self.completion_status_label.setToolTip("\n\n".join(tip_lines))

    def _schedule_hot_save(self, *_args):
        if self._loading_settings:
            return
        self._hot_save_timer.start()

    def _save_hot_settings(self):
        """Persist hot-tunable speed & order parameters immediately without stopping download."""
        try:
            from ..utils.config import ConfigManager

            config = ConfigManager()
            config.load()
            app_settings = config.get("settings", {}) or {}
            app_settings["media_concurrency"] = self.media_concurrency_spin.value()
            app_settings["media_parallel_connections"] = self.parallel_conn_spin.value()
            app_settings["media_parallel_threshold_mb"] = round(
                self.parallel_threshold_spin.value(), 2
            )
            app_settings["media_download_order"] = (
                self.download_order_combo.currentData() or "images_first"
            )
            config.set("settings", app_settings)
            config.save()

            self.hot_status_label.setText("✅ 已热更新参数（新文件/并发槽位 1 秒内生效）")
            self.hot_status_label.setStyleSheet("color: #16a34a; font-size: 12px; font-weight: bold;")
            QTimer.singleShot(3000, self._reset_hot_status_label)
        except Exception as e:
            logging.error(f"Error hot-saving settings: {e}", exc_info=True)

    def _reset_hot_status_label(self):
        if hasattr(self, "hot_status_label"):
            self.hot_status_label.setText("💡 以上速度与顺序参数支持下载中实时热切换")
            self.hot_status_label.setStyleSheet("color: #64748b; font-size: 12px;")

    def _register_chat_mapping(self, target_id: str, title: str):
        """Register bidirectional ID <-> name lookup (normalizes -100 prefix variants)."""
        tid = str(target_id or "").strip()
        name = str(title or "").strip()
        if not tid or not name:
            return
        self._id_to_name[tid] = name
        if tid.startswith("-100") and len(tid) > 4:
            self._id_to_name.setdefault(tid[4:], name)
        elif tid.isdigit():
            self._id_to_name.setdefault(f"-100{tid}", name)
        self._name_to_id[name] = tid

    def _lookup_chat_name(self, target_id: str) -> str:
        tid = str(target_id or "").strip()
        if not tid:
            return ""
        if tid in self._id_to_name:
            return self._id_to_name[tid]
        if tid.startswith("-100") and tid[4:] in self._id_to_name:
            return self._id_to_name[tid[4:]]
        return ""

    def _resolve_chat_target(self) -> str:
        """Return the underlying numeric ID / username / URL for the current input."""
        text = self.chat_edit.text().strip()
        if not text:
            return ""
        if self._bound_chat_id and text == self._bound_chat_name:
            return self._bound_chat_id
        if text in self._name_to_id:
            return self._name_to_id[text]
        return text

    def _set_selected_chat(self, target_id: str, title: str = ""):
        """Set selected chat: display readable name in UI while keeping numeric ID underneath."""
        tid = str(target_id or "").strip()
        name = str(title or "").strip() or self._lookup_chat_name(tid)
        if name and tid:
            self._register_chat_mapping(tid, name)
            self._bound_chat_id = tid
            self._bound_chat_name = name
            self.chat_edit.blockSignals(True)
            self.chat_edit.setText(name)
            self.chat_edit.blockSignals(False)
        else:
            self._bound_chat_id = ""
            self._bound_chat_name = ""
            self.chat_edit.blockSignals(True)
            self.chat_edit.setText(tid)
            self.chat_edit.blockSignals(False)
        self._update_selected_chat_info()
        self._schedule_completion_check()

    def _on_chat_text_changed(self, text: str):
        t = text.strip()
        if not t:
            self._bound_chat_id = ""
            self._bound_chat_name = ""
        elif self._bound_chat_id and t != self._bound_chat_name:
            # User typed or pasted something else
            if t in self._name_to_id:
                self._bound_chat_id = self._name_to_id[t]
                self._bound_chat_name = t
            else:
                self._bound_chat_id = ""
                self._bound_chat_name = ""
        self._update_selected_chat_info()
        self._schedule_completion_check()

    def _update_selected_chat_info(self):
        if not hasattr(self, "selected_chat_info_label"):
            return
        text = self.chat_edit.text().strip()
        if not text:
            self.selected_chat_info_label.setText(
                "未选择目标（可输入 @用户名/链接，或点右侧「获取群组列表」直接选群）"
            )
            self.selected_chat_info_label.setStyleSheet("color: #64748b; font-size: 12px;")
            return
        resolved = self._resolve_chat_target()
        known_name = self._bound_chat_name or self._lookup_chat_name(resolved)
        if known_name:
            self.selected_chat_info_label.setText(
                f"📌 当前已选群组：{known_name}   |   底层编号：{resolved}"
            )
            self.selected_chat_info_label.setStyleSheet(
                "color: #0284c7; font-size: 12px; font-weight: bold;"
            )
        else:
            self.selected_chat_info_label.setText(f"📌 当前目标：{resolved}")
            self.selected_chat_info_label.setStyleSheet("color: #64748b; font-size: 12px;")

    def _populate_chat_history(self, config):
        self.chat_history_combo.blockSignals(True)
        try:
            self.chat_history_combo.clear()
            self.chat_history_combo.addItem("历史频道/群组…", "")
            # Load persisted custom chat_names first, then chats_map
            form_cfg = config.get("form_settings", {}) or {}
            saved_names = form_cfg.get("chat_names", {}) or {}
            if isinstance(saved_names, dict):
                for cid, title in saved_names.items():
                    self._register_chat_mapping(str(cid), str(title or ""))

            chats_map = config.get("chats_map", {}) or {}
            if isinstance(chats_map, dict):
                for cid, title in chats_map.items():
                    cid_str = str(cid).strip()
                    title_str = str(title or "").strip()
                    target = cid_str if cid_str.startswith("-") else f"-100{cid_str}"
                    if title_str:
                        self._register_chat_mapping(target, title_str)
                    label = f"{title_str} ({target})" if title_str else target
                    self.chat_history_combo.addItem(label, (target, title_str))
        finally:
            self.chat_history_combo.blockSignals(False)

    def _on_history_selected(self, index: int):
        if self._loading_settings or index <= 0:
            return
        data = self.chat_history_combo.itemData(index)
        if isinstance(data, tuple) and len(data) == 2:
            target, title = data
            self._set_selected_chat(target, title)
            self._schedule_form_save()
        elif data:
            self._set_selected_chat(str(data))
            self._schedule_form_save()

    def _open_chat_picker(self):
        """Open dialog to browse and pick any joined Telegram group/channel."""
        if not self.start_btn.isEnabled():
            QMessageBox.information(
                self,
                "提示",
                "当前正在执行下载任务，会话文件正在被占用。\n请先停止下载或等待完成后再获取群组列表。",
            )
            return
        from ..widgets.chat_picker_dialog import ChatPickerDialog

        dlg = ChatPickerDialog(self, cached_items=self._cached_dialogs)
        if dlg.items():
            self._cached_dialogs = dlg.items()
            self._merge_dialogs_into_history(self._cached_dialogs)
        if dlg.exec():
            if dlg.items():
                self._cached_dialogs = dlg.items()
                self._merge_dialogs_into_history(self._cached_dialogs)
            selected = dlg.selected_target()
            title = dlg.selected_title() or ""
            if selected:
                self._set_selected_chat(selected, title)
                self._save_settings()

    def _merge_dialogs_into_history(self, items):
        """Add fetched groups/channels into the history dropdown and name cache."""
        existing = set()
        for i in range(self.chat_history_combo.count()):
            d = self.chat_history_combo.itemData(i)
            existing.add(d[0] if isinstance(d, tuple) else d)
        self.chat_history_combo.blockSignals(True)
        try:
            for item in items:
                tid = item.get("target_id")
                title = str(item.get("title") or "").strip()
                if tid and title:
                    self._register_chat_mapping(tid, title)
                if item.get("group_cat") != "group":
                    continue
                if tid and tid not in existing:
                    label = f"{title or tid} [{item.get('kind', '')}]"
                    self.chat_history_combo.addItem(label, (tid, title))
                    existing.add(tid)
        finally:
            self.chat_history_combo.blockSignals(False)
        self._update_selected_chat_info()

    def _load_settings(self):
        self._loading_settings = True
        try:
            from ..utils.config import ConfigManager

            config = ConfigManager()
            config.load()

            self._populate_chat_history(config)

            app_settings = config.get("settings", {}) or {}
            custom_dir = app_settings.get("downloads_dir", "")
            self.download_dir_edit.setText(str(custom_dir).strip() if custom_dir else "")
            if not self.download_dir_edit.text():
                self.download_dir_edit.setText(str(get_downloads_dir()))

            try:
                self.media_concurrency_spin.setValue(
                    max(1, min(16, int(app_settings.get("media_concurrency", 8))))
                )
            except (TypeError, ValueError):
                self.media_concurrency_spin.setValue(8)

            try:
                self.parallel_conn_spin.setValue(
                    max(1, min(16, int(app_settings.get("media_parallel_connections", 4))))
                )
            except (TypeError, ValueError):
                self.parallel_conn_spin.setValue(4)

            try:
                self.parallel_threshold_spin.setValue(
                    max(0.0, min(50.0, float(app_settings.get("media_parallel_threshold_mb", 0.5))))
                )
            except (TypeError, ValueError):
                self.parallel_threshold_spin.setValue(0.5)

            dl_order = str(app_settings.get("media_download_order", "images_first") or "images_first")
            order_idx = self.download_order_combo.findData(dl_order)
            if order_idx >= 0:
                self.download_order_combo.setCurrentIndex(order_idx)

            settings = config.get("form_settings", {}) or {}

            if "output" in settings and settings["output"]:
                self.output_edit.setText(settings["output"])

            if "limit" in settings and settings["limit"] is not None:
                self.limit_spin.setValue(int(settings["limit"]))

            if "from_date" in settings and settings["from_date"]:
                try:
                    date = QDate.fromString(settings["from_date"], "yyyy-MM-dd")
                    if date.isValid():
                        self.from_edit.setDate(date)
                except Exception as e:
                    logging.warning(f"Failed to parse from date: {e}")

            if "last_days" in settings and settings["last_days"] is not None:
                self.last_days_spin.setValue(int(settings["last_days"]))

            if "until" in settings and settings["until"]:
                try:
                    date = QDate.fromString(settings["until"], "yyyy-MM-dd")
                    if date.isValid():
                        self.until_edit.setDate(date)
                except Exception as e:
                    logging.warning(f"Failed to parse until date: {e}")

            if "chat" in settings:
                self._set_selected_chat(settings["chat"])
            else:
                self._update_selected_chat_info()

            if "subchat" in settings:
                self.subchat_edit.setText(settings["subchat"])

            if "user" in settings:
                self.user_edit.setText(settings["user"])

            self._debug_enabled = bool(settings.get("debug", False))
            self._stt_enabled = bool(settings.get("stt", False))

            if "overwrite" in settings:
                self.overwrite_chk.setChecked(bool(settings["overwrite"]))

            if "media" in settings:
                self.media_chk.setChecked(bool(settings["media"]))

            if "html" in settings:
                self.html_chk.setChecked(bool(settings["html"]))

            if "pdf" in settings:
                self.pdf_chk.setChecked(bool(settings["pdf"]))

            if "comments" in settings:
                self.comments_chk.setChecked(bool(settings["comments"]))

            if "comments_limit" in settings:
                self._set_comments_limit(settings["comments_limit"])

            sort_order = settings.get("sort", "asc")
            index = 0 if sort_order == "asc" else 1
            self.sort_combo.setCurrentIndex(index)

            split_by = settings.get("split") or None
            split_index = (
                self.split_combo.findData(split_by)
                if split_by is not None
                else self.split_combo.findData(None)
            )
            if split_index >= 0:
                self.split_combo.setCurrentIndex(split_index)

            self._apply_filter_expanded(bool(settings.get("filter_expanded", False)))

        except Exception as e:
            logging.error(f"Error loading settings: {e}", exc_info=True)
        finally:
            self._loading_settings = False
            self._schedule_completion_check()

    def _save_settings(self):
        try:
            from ..utils.config import ConfigManager

            config = ConfigManager()
            config.load()

            app_settings = config.get("settings", {}) or {}
            dl_dir = self.download_dir_edit.text().strip()
            if dl_dir:
                app_settings["downloads_dir"] = dl_dir
            else:
                app_settings.pop("downloads_dir", None)
            app_settings["media_concurrency"] = self.media_concurrency_spin.value()
            app_settings["media_parallel_connections"] = self.parallel_conn_spin.value()
            app_settings["media_parallel_threshold_mb"] = round(
                self.parallel_threshold_spin.value(), 2
            )
            app_settings["media_download_order"] = (
                self.download_order_combo.currentData() or "images_first"
            )
            config.set("settings", app_settings)

            settings = config.get("form_settings", {}) or {}
            saved_names = dict(settings.get("chat_names", {}) or {})
            for k, v in self._id_to_name.items():
                # Store canonical IDs (negative or explicit) cleanly
                if k.startswith("-") and v:
                    saved_names[k] = v
            resolved_chat = self._resolve_chat_target()
            if resolved_chat and self._bound_chat_name:
                saved_names[resolved_chat] = self._bound_chat_name

            settings.update(
                {
                    "chat": resolved_chat,
                    "chat_names": saved_names,
                    "output": self.output_edit.text().strip(),
                    "limit": self.limit_spin.value(),
                    "from_date": (
                        self.from_edit.date().toString("yyyy-MM-dd")
                        if self._is_date_set(self.from_edit)
                        else ""
                    ),
                    "last_days": self.last_days_spin.value(),
                    "until": (
                        self.until_edit.date().toString("yyyy-MM-dd")
                        if self._is_date_set(self.until_edit)
                        else ""
                    ),
                    "subchat": self.subchat_edit.text().strip(),
                    "user": self.user_edit.text().strip(),
                    "debug": self._debug_enabled,
                    "overwrite": self.overwrite_chk.isChecked(),
                    "media": self.media_chk.isChecked(),
                    "html": self.html_chk.isChecked(),
                    "pdf": self.pdf_chk.isChecked(),
                    "stt": self._stt_enabled,
                    "comments": self.comments_chk.isChecked(),
                    "comments_limit": self.comments_limit_combo.currentData(),
                    "sort": self.sort_combo.currentData() or "asc",
                    "split": self.split_combo.currentData() or "",
                    "filter_expanded": bool(self._filter_expanded),
                }
            )

            config.set("form_settings", settings)
            config.save()

        except Exception as e:
            logging.error(f"Error saving settings: {e}", exc_info=True)

    def _set_comments_limit(self, value):
        try:
            target = None if value in (None, "", 0, "0") else int(value)
        except (TypeError, ValueError):
            target = None
        index = self.comments_limit_combo.findData(target)
        if index < 0:
            index = self.comments_limit_combo.findData(None)
        if index >= 0:
            self.comments_limit_combo.setCurrentIndex(index)

    def _current_download_dir(self) -> Path:
        text = self.download_dir_edit.text().strip()
        if text:
            return Path(text).expanduser()
        return get_downloads_dir()

    def _browse_download_dir(self):
        current = self._current_download_dir()
        if not current.exists():
            current = Path.home()
        folder = QFileDialog.getExistingDirectory(
            self, "选择默认下载保存目录", str(current)
        )
        if folder:
            self.download_dir_edit.setText(folder)
            self._save_settings()

    def _open_current_download_dir(self):
        target = self._current_download_dir()
        target.mkdir(parents=True, exist_ok=True)
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(target)))

    def _browse_output(self):
        default_dir = self._current_download_dir()
        default_dir.mkdir(parents=True, exist_ok=True)
        file_path, _ = QFileDialog.getSaveFileName(
            self,
            "选择输出文件",
            str(default_dir / "output.txt"),
            "Text Files (*.txt);;JSON Files (*.json);;All Files (*)",
        )
        if file_path:
            self.output_edit.setText(file_path)

    def start_download(self):
        self._save_settings()

        chat = self._resolve_chat_target()
        if not chat:
            QMessageBox.warning(
                self, "提示", "请输入要下载的频道/群组 ID、@用户名 或链接。"
            )
            return

        cmd_args = [chat]

        output_path = self.output_edit.text().strip()
        if output_path:
            cmd_args.extend(["--output", output_path])

        limit = self.limit_spin.value()
        if limit > 0:
            cmd_args.extend(["--limit", str(limit)])

        if self._is_date_set(self.from_edit):
            from_date = self.from_edit.date().toString("yyyy-MM-dd")
            cmd_args.extend(["--max-date", from_date])

        last_days = self.last_days_spin.value()
        if last_days > 0:
            cmd_args.extend(["--last-days", str(last_days)])

        if self._is_date_set(self.until_edit):
            until_date = self.until_edit.date().toString("yyyy-MM-dd")
            cmd_args.extend(["--min-date", until_date])

        subchat = self.subchat_edit.text().strip()
        if subchat:
            cmd_args.extend(["--subchat", subchat])

        user = self.user_edit.text().strip()
        if user:
            cmd_args.extend(["--user", user])

        sort_order = self.sort_combo.currentData()
        if sort_order:
            cmd_args.extend(["--sort", sort_order])

        split_by = self.split_combo.currentData()
        if split_by:
            cmd_args.extend(["--split", split_by])

        if self._debug_enabled:
            cmd_args.append("--debug")

        if self.overwrite_chk.isChecked():
            cmd_args.append("--overwrite")

        if self.media_chk.isChecked():
            cmd_args.append("--media")

        if self.html_chk.isChecked():
            cmd_args.append("--html")

        if self.pdf_chk.isChecked():
            cmd_args.append("--pdf")

        if self._stt_enabled:
            cmd_args.append("--stt")

        if self.comments_chk.isChecked():
            cmd_args.append("--comments")
            c_limit = self.comments_limit_combo.currentData()
            if c_limit is not None:
                cmd_args.extend(["--comments-limit", str(c_limit)])

        self._set_download_in_progress(True)
        self.download_started.emit(cmd_args, output_path or str(self._current_download_dir()))

    def stop_download(self):
        self.download_stopped.emit()

    def _set_download_in_progress(self, in_progress: bool):
        self.start_btn.setEnabled(not in_progress)
        self.stop_btn.setEnabled(in_progress)

        if in_progress:
            self.bytes_progress_bar.setRange(0, 1000)
            self.bytes_progress_bar.setValue(0)
            self.bytes_progress_bar.setFormat("正在计算媒体总大小...")
            self.progress.setMaximum(0)
            self.progress.setFormat("正在连接并获取消息...")
            self._start_loading_animation()
        else:
            self._stop_progress_animation()
            self.progress.setMaximum(100)
            self.progress.setValue(100)
            self.progress.setFormat("已结束")
            self._stop_loading_animation()

    def update_bytes_progress(self, downloaded_bytes: int, total_bytes: int):
        """Update the total-size progress bar safely for multi-GB runs."""
        if total_bytes and total_bytes > 0:
            ratio = min(1.0, max(0.0, downloaded_bytes / total_bytes))
            self.bytes_progress_bar.setRange(0, 1000)
            self.bytes_progress_bar.setValue(int(ratio * 1000))
            self.bytes_progress_bar.setFormat(
                f"{_format_bytes(downloaded_bytes)} / {_format_bytes(total_bytes)} ({ratio * 100:.1f}%)"
            )
        else:
            self.bytes_progress_bar.setValue(0)
            self.bytes_progress_bar.setFormat("0 B / 0 B (0.0%)")

    def update_progress(self, current: int, total: int):
        if total > 0:
            if self.progress.maximum() != total:
                self.progress.setMaximum(total)
                self._stop_progress_animation()
            self.progress.setValue(current)
            percent = (current / total) * 100
            self.progress.setFormat(f"已完成 {current:,} / {total:,} ({percent:.1f}%)")
        else:
            self.progress.setMaximum(0)
            self.progress.setFormat("下载中...")
            self._start_progress_animation()

    def _start_progress_animation(self):
        if self.progress.maximum() == 0:
            self.progress_animation.start()

    def _stop_progress_animation(self):
        if self.progress_animation.state() == QPropertyAnimation.Running:
            self.progress_animation.stop()

    def _reset_progress_to_idle(self):
        self.progress.setValue(0)
        self.progress.setFormat("待机")
        self._reset_progress_style()

    def _reset_progress_style(self):
        from ..utils.styles import style_progress_bar

        style_progress_bar(self.progress)

    def _start_loading_animation(self):
        self.loading_label.setText("…")
        self.loading_label.show()

    def _stop_loading_animation(self):
        self.loading_label.hide()
        self.loading_label.setText("")

    def save_settings(self, settings: Dict[str, Any]):
        settings["chat"] = self._resolve_chat_target()
        settings["output"] = self.output_edit.text()
        settings["limit"] = self.limit_spin.value()
        settings["from_date"] = (
            self.from_edit.date().toString("yyyy-MM-dd")
            if self._is_date_set(self.from_edit)
            else ""
        )
        settings["last_days"] = self.last_days_spin.value()
        settings["until"] = (
            self.until_edit.date().toString("yyyy-MM-dd")
            if self._is_date_set(self.until_edit)
            else ""
        )
        settings["subchat"] = self.subchat_edit.text()
        settings["user"] = self.user_edit.text()
        settings["debug"] = self._debug_enabled
        settings["overwrite"] = self.overwrite_chk.isChecked()
        settings["media"] = self.media_chk.isChecked()
        settings["html"] = self.html_chk.isChecked()
        settings["pdf"] = self.pdf_chk.isChecked()
        settings["stt"] = self._stt_enabled
        settings["comments"] = self.comments_chk.isChecked()
        settings["comments_limit"] = self.comments_limit_combo.currentData()
        settings["sort"] = self.sort_combo.currentData() or "asc"
        settings["split"] = self.split_combo.currentData() or ""

    def load_settings(self, settings: Dict[str, Any]):
        saved_names = settings.get("chat_names", {}) or {}
        if isinstance(saved_names, dict):
            for cid, title in saved_names.items():
                self._register_chat_mapping(str(cid), str(title or ""))
        self._set_selected_chat(settings.get("chat", ""))
        self.output_edit.setText(settings.get("output", ""))
        self.limit_spin.setValue(int(settings.get("limit", 0)))

        from_date = settings.get("from_date", "")
        if from_date:
            self.from_edit.setDate(QDate.fromString(from_date, "yyyy-MM-dd"))

        self.last_days_spin.setValue(int(settings.get("last_days", 0)))

        until_date = settings.get("until", "")
        if until_date:
            self.until_edit.setDate(QDate.fromString(until_date, "yyyy-MM-dd"))

        self.subchat_edit.setText(settings.get("subchat", ""))
        self.user_edit.setText(settings.get("user", ""))
        self._debug_enabled = bool(settings.get("debug", False))
        self.overwrite_chk.setChecked(bool(settings.get("overwrite", False)))
        self.media_chk.setChecked(bool(settings.get("media", False)))
        self.html_chk.setChecked(bool(settings.get("html", False)))
        self.pdf_chk.setChecked(bool(settings.get("pdf", False)))
        self._stt_enabled = bool(settings.get("stt", False))
        self.comments_chk.setChecked(bool(settings.get("comments", False)))
        self._set_comments_limit(settings.get("comments_limit"))

        sort_order = settings.get("sort", "asc")
        index = 0 if sort_order == "asc" else 1
        self.sort_combo.setCurrentIndex(index)

        split_by = settings.get("split") or None
        split_index = (
            self.split_combo.findData(split_by)
            if split_by is not None
            else self.split_combo.findData(None)
        )
        if split_index >= 0:
            self.split_combo.setCurrentIndex(split_index)
