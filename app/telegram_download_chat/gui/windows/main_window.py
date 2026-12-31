"""Main window for the Telegram Download Chat GUI."""

import logging
import os
import sys
from pathlib import Path
from typing import Any, Dict, List

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtGui import QAction, QCloseEvent, QIcon, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QApplication,
    QLabel,
    QMainWindow,
    QMessageBox,
    QSplitter,
    QStatusBar,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from telegram_download_chat.core.media import EXIT_MEDIA_FAILED
from telegram_download_chat.gui.tabs.convert_tab import ConvertTab

# Import our custom widgets and tabs
from telegram_download_chat.gui.tabs.download_tab import DownloadTab
from telegram_download_chat.gui.tabs.settings_tab import SettingsTab
from telegram_download_chat.gui.utils.config import ConfigManager
from telegram_download_chat.gui.widgets.active_downloads import ActiveDownloadsWidget
from telegram_download_chat.gui.widgets.file_list import FileListWidget
from telegram_download_chat.gui.widgets.log_viewer import LogViewer
from telegram_download_chat.gui.worker import WorkerThread
from telegram_download_chat.paths import get_downloads_dir


class MainWindow(QMainWindow):
    """Main window for the Telegram Download Chat application."""

    # Signal emitted when the window is about to close
    about_to_close = Signal()

    def __init__(self, parent=None):
        """Initialize the main window.

        Args:
            parent: Parent widget
        """
        super().__init__(parent)
        self.config = ConfigManager()
        self.worker_thread = None
        self._files_before_download = set()  # Track files before download starts
        # Session state, kept in step with the Settings tab, so a download is
        # never started without a login (the CLI subprocess cannot ask for one).
        # None means "not known yet": the download then goes ahead and a real
        # failure is reported honestly, rather than being blocked on a guess.
        self._logged_in = None
        self._setup_ui()
        self._connect_signals()
        self._load_settings()

        # Set window title (include the application version)
        from telegram_download_chat import __version__

        self.setWindowTitle(f"Telegram Download Chat v{__version__}")

        # Set window icon if available
        try:
            from telegram_download_chat.gui.main import get_icon_path

            icon_path = get_icon_path()
            if icon_path:
                self.setWindowIcon(QIcon(icon_path))

                # Set application ID for Windows taskbar (if not already set by main.py)
                if sys.platform == "win32" and not hasattr(self, "_app_id_set"):
                    try:
                        import ctypes

                        myappid = "telegram.download.chat.gui.1.0"
                        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(
                            myappid
                        )
                        self._app_id_set = True
                    except Exception as e:
                        logging.warning(f"Could not set AppUserModelID: {e}")

            else:
                logging.warning(
                    "Window icon not found in any of the expected locations"
                )
        except Exception as e:
            logging.warning(f"Failed to set window icon: {e}", exc_info=True)

    def _setup_ui(self):
        """Set up the user interface."""
        # Create central widget and main layout
        central_widget = QWidget()
        self.setCentralWidget(central_widget)

        # Main layout
        main_layout = QVBoxLayout(central_widget)
        main_layout.setContentsMargins(5, 5, 5, 5)
        main_layout.setSpacing(5)

        # Create menu bar
        self._create_menu_bar()

        # Create tab widget with top-right live download speed badge
        self.tab_widget = QTabWidget()
        self.speed_label = QLabel("⚡ 0.00 MB/s")
        self.speed_label.setAlignment(Qt.AlignCenter)
        self.speed_label.setToolTip("当前实时媒体下载速度")
        self.speed_label.setStyleSheet("""
            QLabel {
                padding: 3px 10px;
                margin: 2px 6px 2px 0;
                border-radius: 10px;
                background-color: #1e293b;
                color: #38bdf8;
                font-weight: bold;
                font-size: 12px;
                border: 1px solid #334155;
            }
        """)
        self.tab_widget.setCornerWidget(self.speed_label, Qt.TopRightCorner)

        # Create tabs
        self._create_tabs()

        # Bottom tab panel: live per-file downloads | logs | generated files
        self.bottom_tabs = QTabWidget()
        # The file-preview tab has a tall size hint even while hidden. Leave
        # the full download form visible and let users drag to enlarge it.
        self.bottom_tabs.setMinimumHeight(144)

        self.active_downloads = ActiveDownloadsWidget()
        self.bottom_tabs.addTab(self.active_downloads, "正在下载 (单文件进度)")

        self.log_viewer = LogViewer()
        self.log_viewer.log_text.setMinimumHeight(80)
        self.log_viewer.log_text.setMaximumHeight(16777215)
        self.log_viewer.expand_btn.setVisible(False)
        self.bottom_tabs.addTab(self.log_viewer, "运行日志")

        self.file_list = FileListWidget()
        self.bottom_tabs.addTab(self.file_list, "已生成文件")

        # Vertical splitter lets user resize main tabs vs bottom panel cleanly
        self.main_splitter = QSplitter(Qt.Vertical)
        self.main_splitter.addWidget(self.tab_widget)
        self.main_splitter.addWidget(self.bottom_tabs)
        self.main_splitter.setStretchFactor(0, 3)
        self.main_splitter.setStretchFactor(1, 2)
        self.main_splitter.setSizes([570, 175])
        main_layout.addWidget(self.main_splitter, 1)

        # Create status bar
        self.status_bar = QStatusBar()
        self.setStatusBar(self.status_bar)
        self.status_bar.showMessage("就绪")

        # Set initial size
        self.resize(920, 760)

    def _create_menu_bar(self):
        """Create a streamlined menu bar."""
        menubar = self.menuBar()

        # 文件菜单
        file_menu = menubar.addMenu("文件(&F)")

        open_dir_action = QAction("打开下载目录(&O)", self)
        open_dir_action.triggered.connect(self._open_downloads_folder)
        file_menu.addAction(open_dir_action)

        file_menu.addSeparator()

        exit_action = QAction("退出(&X)", self)
        exit_action.setShortcut(QKeySequence.Quit)
        exit_action.triggered.connect(self.close)
        file_menu.addAction(exit_action)

        # 视图菜单
        view_menu = menubar.addMenu("视图(&V)")

        self.toggle_log_action = QAction("显示底部面板(&L)", self, checkable=True)
        self.toggle_log_action.setChecked(True)
        self.toggle_log_action.triggered.connect(self._toggle_log_visibility)
        view_menu.addAction(self.toggle_log_action)

        # 帮助菜单
        help_menu = menubar.addMenu("帮助(&H)")

        about_action = QAction("关于(&A)", self)
        about_action.triggered.connect(self._show_about_dialog)
        help_menu.addAction(about_action)

    def _create_tabs(self):
        """Create the main tabs."""
        # Download tab
        self.download_tab = DownloadTab()
        self.tab_widget.addTab(self.download_tab, "下载")

        # Convert tab
        self.convert_tab = ConvertTab()
        self.tab_widget.addTab(self.convert_tab, "格式转换")

        # Settings tab
        self.settings_tab = SettingsTab()
        self.tab_widget.addTab(self.settings_tab, "账号与设置")

    def _connect_signals(self):
        """Connect signals to slots."""
        # Connect download tab signals
        self.download_tab.download_started.connect(self._start_download)
        self.download_tab.download_stopped.connect(self._stop_download)

        # Connect convert tab signals
        self.convert_tab.conversion_started.connect(self._start_conversion)
        self.convert_tab.conversion_stopped.connect(self._stop_conversion)

        # Connect settings tab signals
        self.settings_tab.api_credentials_saved.connect(self._on_api_credentials_saved)
        self.settings_tab.auth_state_changed.connect(self._on_auth_state_changed)
        # The tab validates the session while it is being built, i.e. before the
        # line above could hear about it, so take the state it already has.
        self._logged_in = getattr(self.settings_tab, "is_logged_in", None)

        # Connect log viewer signals
        self.log_viewer.log_copied.connect(
            lambda: self.status_bar.showMessage("已复制日志到剪贴板", 3000)
        )

        # Connect file list signals
        self.file_list.open_requested.connect(self._open_downloads_folder)
        self.file_list.copy_requested.connect(self._copy_file_to_clipboard)
        self.file_list.file_selected.connect(self._show_file_preview)

        # Set up keyboard shortcuts
        self.setup_shortcuts()

    def _load_settings(self):
        """Load settings from config."""
        self.config.load()

        try:
            # Load window geometry
            geometry_hex = self.config.get("window.geometry")
            if geometry_hex and isinstance(geometry_hex, str):
                try:
                    # Convert hex string back to QByteArray
                    from PySide6.QtCore import QByteArray

                    geometry = QByteArray.fromHex(geometry_hex.encode("utf-8"))
                    if not geometry.isEmpty():
                        self.restoreGeometry(geometry)
                except Exception as e:
                    logging.warning(f"Error restoring window geometry: {e}")

            # Load window state
            state_hex = self.config.get("window.state")
            if state_hex and isinstance(state_hex, str):
                try:
                    # Convert hex string back to QByteArray
                    from PySide6.QtCore import QByteArray

                    state = QByteArray.fromHex(state_hex.encode("utf-8"))
                    if not state.isEmpty():
                        self.restoreState(state)
                except Exception as e:
                    logging.warning(f"Error restoring window state: {e}")

            # Load bottom panel visibility
            log_visible = self.config.get("window.log_visible", True)
            if hasattr(self, "toggle_log_action"):
                self.toggle_log_action.setChecked(log_visible)
            if hasattr(self, "bottom_tabs"):
                self.bottom_tabs.setVisible(log_visible)

        except Exception as e:
            logging.error(f"Error loading window settings: {e}")
            # Continue with default settings

    def _save_settings(self):
        """Save download tab & window settings to config."""
        try:
            if hasattr(self, "download_tab") and hasattr(self.download_tab, "_save_settings"):
                self.download_tab._save_settings()

            self.config.load()  # Reload fresh config (preserving form & hot settings)
            geometry = self.saveGeometry()
            state = self.saveState()

            # Convert QByteArray to hex string for YAML serialization
            if not geometry.isEmpty():
                geometry_hex = bytes(geometry).hex()
                self.config.set("window.geometry", geometry_hex)

            if not state.isEmpty():
                state_hex = bytes(state).hex()
                self.config.set("window.state", state_hex)

            # Save bottom panel visibility
            if hasattr(self, "bottom_tabs"):
                self.config.set("window.log_visible", self.bottom_tabs.isVisible())

        except Exception as e:
            logging.error(f"Error saving window settings: {e}")

        # Save config
        self.config.save()

    def _start_download(self, cmd_args: List[str], output_dir: str):
        """Start a download process.

        Args:
            cmd_args: Command line arguments for the download
            output_dir: Output directory for downloaded files
        """
        if self._logged_in is False:
            QMessageBox.warning(
                self,
                "未登录",
                "当前尚未登录 Telegram 账号。\n\n"
                "请先前往「账号与设置」标签页完成登录。",
            )
            self.tab_widget.setCurrentWidget(self.settings_tab)
            self.download_tab._set_download_in_progress(False)
            return

        # Update UI immediately to show we're starting
        self.download_tab.start_btn.setEnabled(False)
        self.download_tab.stop_btn.setEnabled(True)
        self._on_speed_update(0.0, active=True)
        self.status_bar.showMessage("正在启动下载任务...")

        # Use a single shot timer to start the worker asynchronously
        # This allows the UI to update before we start the potentially blocking operations
        QTimer.singleShot(100, lambda: self._start_worker_thread(cmd_args, output_dir))

    def _start_worker_thread(self, cmd_args: List[str], output_dir: str):
        """Start the worker thread with the given command and output directory.

        This method is called asynchronously after the UI has been updated.

        Args:
            cmd_args: Command line arguments for the download
            output_dir: Output directory for downloaded files
        """
        try:
            # Stop any existing download
            if self.worker_thread and self.worker_thread.isRunning():
                self.worker_thread.stop()
                self.worker_thread.wait()

            # Clear previous logs & active downloads table, switch to live downloads tab
            self.log_viewer.clear()
            self.active_downloads.clear()
            self.bottom_tabs.setCurrentWidget(self.active_downloads)

            # Snapshot existing files before download
            scan_dir = Path(output_dir) if output_dir else get_downloads_dir()
            self._files_before_download = set()
            if "--no-attachments-dir" not in cmd_args and scan_dir.exists():
                for ext in ("*.json", "*.txt"):
                    self._files_before_download.update(
                        str(f.absolute()) for f in scan_dir.rglob(ext) if f.is_file()
                    )

            # Create and start worker thread
            self.worker_thread = WorkerThread(cmd_args, output_dir)
            self.worker_thread.log.connect(self._on_worker_log)
            self.worker_thread.progress.connect(self._on_worker_progress)
            self.worker_thread.status_update.connect(self.status_bar.showMessage)
            self.worker_thread.speed_update.connect(self._on_speed_update)
            self.worker_thread.bytes_progress.connect(self._on_bytes_progress)
            self.worker_thread.media_summary.connect(self.download_tab.update_run_summary)
            self.worker_thread.active_files_update.connect(self._on_active_files_update)
            self.worker_thread.media_progress.connect(self._on_media_progress)
            self.worker_thread.message_progress.connect(self._on_message_progress)
            self.worker_thread.finished.connect(self._on_worker_finished)

            # Update UI
            self.status_bar.showMessage("正在下载...")

            # Start the worker
            self.worker_thread.start()

        except Exception as e:
            logging.error(f"Error starting download: {e}", exc_info=True)
            self.status_bar.showMessage(f"启动失败: {str(e)}", 5000)
            self._on_speed_update(0.0, active=False)
            self.download_tab._set_download_in_progress(False)

    def _on_speed_update(self, speed_mbps: float, active: bool = True):
        """Update the top-right live download speed indicator."""
        if not hasattr(self, "speed_label"):
            return
        if not active:
            self.speed_label.setText("⚡ 0.00 MB/s")
            self.speed_label.setStyleSheet("""
                QLabel {
                    padding: 3px 10px;
                    margin: 2px 6px 2px 0;
                    border-radius: 10px;
                    background-color: #1e293b;
                    color: #94a3b8;
                    font-weight: bold;
                    font-size: 12px;
                    border: 1px solid #334155;
                }
            """)
            return
        color = "#4ade80" if speed_mbps >= 1.0 else "#38bdf8"
        self.speed_label.setText(f"⚡ {speed_mbps:.2f} MB/s")
        self.speed_label.setStyleSheet(f"""
            QLabel {{
                padding: 3px 10px;
                margin: 2px 6px 2px 0;
                border-radius: 10px;
                background-color: #0f172a;
                color: {color};
                font-weight: bold;
                font-size: 12px;
                border: 1px solid {color};
            }}
        """)

    def _stop_download(self):
        """Stop the current download process immediately."""
        if self.worker_thread and self.worker_thread.isRunning():
            self.download_tab.stop_btn.setEnabled(False)
            self.status_bar.showMessage("正在立即停止并保留断点进度...")
            self.worker_thread.stop()

    def _start_conversion(self, files: list, output_dir: str, options: dict):
        """Start a file conversion process.

        Args:
            files: List of files to convert
            output_dir: Output directory for converted files
            options: Conversion options including subchat, user filter, and split options
        """
        try:
            # Prepare base command
            cmd_args = []

            # Add input file (we'll process one file at a time to handle subchats properly)
            input_file = files[0]  # For now, process first file only
            cmd_args.append(input_file)

            # Add output directory
            cmd_args.extend(["--output", output_dir])

            # Add subchat filter if specified
            if options.get("subchat"):
                cmd_args.extend(["--subchat", options["subchat"]])

                # Add subchat name if specified
                if options.get("subchat_name"):
                    cmd_args.extend(["--subchat-name", options["subchat_name"]])

            # Add user filter if specified
            if options.get("user"):
                cmd_args.extend(["--user", options["user"]])

            # Add split option if specified
            if options.get("split"):
                cmd_args.extend(["--split", options["split"]])

            # Start the conversion in a worker thread
            self.worker_thread = WorkerThread(cmd_args, output_dir)
            self.worker_thread.log.connect(self._on_worker_log)
            self.worker_thread.progress.connect(self._on_worker_progress)
            self.worker_thread.finished.connect(self._on_conversion_finished)
            self.worker_thread.start()

            # Update UI
            self.status_bar.showMessage("正在转换文件...")

        except Exception as e:
            self.status_bar.showMessage(f"启动转换失败: {str(e)}")
            logging.error(f"Error starting conversion: {e}", exc_info=True)

    def _stop_conversion(self):
        """Stop the current conversion process."""
        if self.worker_thread and self.worker_thread.isRunning():
            self.worker_thread.stop()
            self.status_bar.showMessage("正在停止转换...")

    def _on_conversion_finished(
        self, files: list, was_stopped: bool, exit_code: int = 0
    ):
        """Handle conversion completion."""
        try:
            if exit_code and not was_stopped:
                self.status_bar.showMessage("转换失败")
                QMessageBox.critical(
                    self,
                    "转换失败",
                    "文件转换失败，请查看下方日志了解详情。",
                )
                return

            if was_stopped:
                self.status_bar.showMessage("已停止转换")
                QMessageBox.information(
                    self,
                    "转换已停止",
                    "转换已被用户手动停止。",
                )
            else:
                self.status_bar.showMessage(
                    f"转换完成，共输出 {len(files)} 个文件。"
                )

            # Update file list with converted files
            if files:
                for file in files:
                    self.file_list.add_file(file)

            # Reset Convert tab UI state
            self.convert_tab._set_conversion_in_progress(False)

        except Exception as e:
            logging.error(f"Error in conversion finished handler: {e}", exc_info=True)
            self.status_bar.showMessage(f"Error: {str(e)}")

    def _on_worker_log(self, message: str):
        """Handle log messages from the worker thread.

        Args:
            message: Log message
        """
        self.log_viewer.append(message)

    def _on_worker_progress(self, current: int, maximum: int):
        """Handle progress updates from the worker thread.

        Args:
            current: Current progress value
            maximum: Maximum progress value
        """
        # Update progress in status bar
        if maximum > 0:
            percent = (current / maximum) * 100
            self.status_bar.showMessage(f"下载进度: {percent:.1f}%")

        # Forward progress to download tab if it exists
        if hasattr(self, "download_tab") and hasattr(
            self.download_tab, "update_progress"
        ):
            self.download_tab.update_progress(current, maximum)

    def _on_bytes_progress(self, downloaded_bytes, total_bytes):
        """Forward real-time byte-level progress to the download tab."""
        if hasattr(self, "download_tab") and hasattr(
            self.download_tab, "update_bytes_progress"
        ):
            self.download_tab.update_bytes_progress(downloaded_bytes, total_bytes)

    def _on_active_files_update(self, active_files, finished_file):
        """Update per-file download progress table."""
        if hasattr(self, "active_downloads"):
            self.active_downloads.update_state(active_files, finished_file)

    def _on_media_progress(self, current: int, total: int, file: str):
        """Handle a structured media-download progress event.

        Args:
            current: Number of media files processed so far.
            total: Total media files to process.
            file: Relative path of the file just downloaded (may be empty).
        """
        if (
            total > 0
            and hasattr(self, "download_tab")
            and hasattr(self.download_tab, "update_progress")
        ):
            self.download_tab.update_progress(current, total)

    def _on_message_progress(self, fetched: int, last_date: str):
        """Handle a structured message-fetch progress event.

        Args:
            fetched: Total messages fetched so far.
            last_date: ISO date of the last (oldest) message in the batch.
        """
        if last_date:
            self.status_bar.showMessage(
                f"已获取 {fetched} 条消息 (截至 {last_date})"
            )
        else:
            self.status_bar.showMessage(f"已获取 {fetched} 条消息")

    def _on_worker_finished(
        self, files: List[str], was_stopped: bool, exit_code: int = 0
    ):
        """Handle worker thread completion."""
        # Update UI and reset progress
        self._on_speed_update(0.0, active=False)
        if hasattr(self, "active_downloads"):
            self.active_downloads.mark_all_stopped()
        self.download_tab._set_download_in_progress(False)
        self.download_tab.start_btn.setEnabled(True)
        self.download_tab.stop_btn.setEnabled(False)

        # Update file list tab
        if files:
            self.file_list.set_files(files)
            idx = self.bottom_tabs.indexOf(self.file_list)
            if idx >= 0:
                self.bottom_tabs.setTabText(idx, f"已生成文件 ({len(files)})")

            new_files = [f for f in files if f not in self._files_before_download]
            if new_files:
                self.file_list.file_list.setCurrentRow(0)
        else:
            self.file_list.clear_files()
            idx = self.bottom_tabs.indexOf(self.file_list)
            if idx >= 0:
                self.bottom_tabs.setTabText(idx, "已生成文件")

        # Show completion message
        if was_stopped:
            self.status_bar.showMessage("已停止下载（已保留断点进度，下次可续传）", 5000)
            self.log_viewer.append("\n已停止下载，已完成文件及半截断点进度 (.part) 已保留，下次可直接续传。")
        elif exit_code == EXIT_MEDIA_FAILED:
            self.status_bar.showMessage("下载完成（部分媒体文件下载失败）", 5000)
            self.log_viewer.append("\n下载完成，部分媒体文件未能成功下载")
            QMessageBox.warning(
                self,
                "部分文件未下载成功",
                "消息记录已保存，但有部分媒体文件未能下载成功，请查看日志了解详情。",
            )
        elif exit_code:
            self.status_bar.showMessage("下载失败", 5000)
            self.log_viewer.append(f"\n下载失败 (退出码 {exit_code})")
            QMessageBox.critical(
                self,
                "下载失败",
                "下载过程中发生错误，请查看下方日志排查原因（如代理连通性或权限）。",
            )
        else:
            self.status_bar.showMessage("下载已完成", 5000)
            self.log_viewer.append("\n全部下载完成！")

        if hasattr(self, "download_tab") and hasattr(
            self.download_tab, "refresh_completion_status"
        ):
            self.download_tab.refresh_completion_status(force=True)

        # Clear worker reference
        self.worker_thread = None

    def _on_api_credentials_saved(self, settings: Dict[str, Any]):
        """Handle API credentials being saved."""
        self.status_bar.showMessage("API 凭证已保存", 3000)

        if self.worker_thread:
            self.worker_thread.api_id = settings.get("api_id", "")
            self.worker_thread.api_hash = settings.get("api_hash", "")

    def _on_auth_state_changed(self, is_authenticated: bool):
        """Handle authentication state changes."""
        self._logged_in = bool(is_authenticated)
        status = "已登录" if is_authenticated else "未登录"
        self.status_bar.showMessage(f"Telegram 状态: {status}", 3000)

    def _toggle_log_visibility(self, visible: bool):
        """Toggle bottom panel visibility."""
        if hasattr(self, "bottom_tabs"):
            self.bottom_tabs.setVisible(visible)
        self.toggle_log_action.setChecked(visible)

    def _show_settings_tab(self):
        """Show the settings tab."""
        self.tab_widget.setCurrentWidget(self.settings_tab)

    def _open_downloads_folder(self):
        """Open the downloads folder in the system file manager."""
        if self.download_tab.existing_mode.isChecked():
            self.download_tab._open_current_download_dir()
            return
        downloads_dir = get_downloads_dir()
        try:
            if sys.platform == "win32":
                os.startfile(str(downloads_dir))
            elif sys.platform == "darwin":
                import subprocess

                subprocess.Popen(["open", str(downloads_dir)])
            else:  # Linux and other Unix-like
                import subprocess

                subprocess.Popen(["xdg-open", str(downloads_dir)])
        except Exception as e:
            self.log_viewer.append(f"Error opening downloads folder: {e}")

    def _copy_file_to_clipboard(self):
        """Copy the selected file's content to clipboard."""
        selected_file = self.file_list.get_selected_file()
        if not selected_file:
            self.status_bar.showMessage("未选择文件", 3000)
            return

        try:
            with open(selected_file, "r", encoding="utf-8") as f:
                content = f.read()

            clipboard = QApplication.clipboard()
            clipboard.setText(content)

            file_name = os.path.basename(selected_file)
            self.status_bar.showMessage(f"已复制 {file_name} 到剪贴板", 3000)
            self.log_viewer.append(f"已复制 {file_name} 到剪贴板")

        except Exception as e:
            error_msg = f"复制失败: {e}"
            self.status_bar.showMessage(error_msg, 5000)
            self.log_viewer.append(error_msg)

    def _show_file_preview(self, file_path: str):
        """Show a preview of the selected file."""
        if not file_path or not os.path.exists(file_path):
            self.file_list.preview.clear()
            self.file_list.file_size_label.setText("大小: 0 B")
            return

        try:
            file_size = os.path.getsize(file_path)
            self.file_list.file_size_label.setText(f"大小: {file_size / 1024:.1f} KB")

            self.file_list.preview.clear()
            with open(file_path, "r", encoding="utf-8", errors="replace") as f:
                for i, line in enumerate(f):
                    if i >= 100:
                        self.file_list.preview.append(
                            "\n[预览已截断，仅显示前 100 行]"
                        )
                        break
                    self.file_list.preview.append(line.rstrip())

        except Exception as e:
            self.file_list.preview.setText(f"读取文件失败: {e}")

    def setup_shortcuts(self):
        """Set up keyboard shortcuts."""
        # Copy to clipboard shortcut (Ctrl+C / Cmd+C)
        copy_shortcut = QShortcut(QKeySequence.Copy, self)
        copy_shortcut.activated.connect(self._on_copy_shortcut_activated)

    def _on_copy_shortcut_activated(self):
        """Handle copy shortcut activation."""
        if (
            self.file_list
            and self.file_list.isVisible()
            and self.file_list.get_selected_file()
        ):
            self._copy_file_to_clipboard()

    def _show_about_dialog(self):
        """Show the about dialog."""
        from telegram_download_chat import __version__

        QMessageBox.about(
            self,
            "关于 Telegram 评论与聊天下载器",
            f"<h2>Telegram 评论与聊天下载器</h2>"
            f"<p>版本 v{__version__}（中文优化版）</p>"
            "<p>支持普通代理/系统代理直连、多线程媒体加速、秒停清理临时文件及断点续传。</p>"
            "<p>基于开源项目 popstas/telegram-download-chat 定制优化。</p>",
        )

    def closeEvent(self, event: QCloseEvent):
        """Handle window close event."""
        if self.worker_thread and self.worker_thread.isRunning():
            reply = QMessageBox.question(
                self,
                "正在下载中",
                "当前有下载任务正在运行，确定要停止并退出吗？",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No,
            )

            if reply == QMessageBox.Yes:
                self.worker_thread.stop()
                self.worker_thread.wait(2000)
            else:
                event.ignore()
                return

        self._save_settings()
        self.about_to_close.emit()
        event.accept()
