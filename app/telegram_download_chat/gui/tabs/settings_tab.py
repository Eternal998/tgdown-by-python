"""Settings tab for the Telegram Download Chat GUI."""

import asyncio
import logging
import sys
import threading
import webbrowser
from pathlib import Path
from typing import Any, Dict

from PySide6.QtCore import QUrl, Signal
from PySide6.QtGui import QDesktopServices, QIcon
from PySide6.QtWidgets import (
    QComboBox,
    QFormLayout,
    QFrame,
    QGroupBox,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)
from telethon.errors import (
    PhoneCodeEmptyError,
    PhoneCodeExpiredError,
    PhoneCodeInvalidError,
    SessionPasswordNeededError,
)

from ...core import TelegramChatDownloader
from ...core.auth_utils import TelegramAuth, TelegramAuthError, get_system_proxy_url
from ...paths import get_app_dir
from ..auth import SessionManager
from ..utils.config import ConfigManager


class SettingsTab(QWidget):
    """Settings tab for the Telegram Download Chat GUI."""

    # Signal emitted when the API credentials are saved
    api_credentials_saved = Signal(dict)  # settings dict

    # Signal emitted when the user logs in or out
    auth_state_changed = Signal(bool)  # is_authenticated

    # Signals for code request completion
    code_request_done = Signal(str)
    code_request_error = Signal(str)
    # QR login runs on a worker thread and reports back through these.
    qr_code_issued = Signal(str)  # tg://login URL to draw
    qr_login_done = Signal(bool, str)  # succeeded, error message

    # Signal emitted when an update check finishes (request id + result dict
    # from update_checker.check_for_update). The id lets a stale, slower check
    # be ignored when a newer one has already been started.
    update_check_done = Signal(int, dict)

    # Signal emitted when an in-app update install finishes (request id + result
    # dict with keys: version | error).
    update_install_done = Signal(int, dict)

    def __init__(self, parent=None):
        """Initialize the settings tab.

        Args:
            parent: Parent widget
        """
        super().__init__(parent)
        self.config = ConfigManager()
        self.session_manager = SessionManager(self)
        self.telegram_auth = None
        self.downloader = None
        self._setup_ui()
        self._connect_signals()
        self._load_settings()

    def _setup_ui(self):
        """Set up the user interface."""
        outer = QVBoxLayout(self)
        outer.setContentsMargins(6, 6, 6, 6)
        outer.setSpacing(8)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.NoFrame)

        content = QWidget()
        layout = QVBoxLayout(content)
        layout.setContentsMargins(2, 2, 6, 2)
        layout.setSpacing(10)

        # Network Proxy Group
        self._setup_proxy_group(layout)

        # Session Management Group
        self._setup_session_group(layout)

        # API Credentials Group
        self._setup_api_credentials_group(layout)

        layout.addStretch()
        scroll.setWidget(content)
        outer.addWidget(scroll)

        session_file = get_app_dir() / "session.session"
        is_session_exists = session_file.exists()
        self._set_logged_in(is_session_exists)

    def _setup_proxy_group(self, parent_layout):
        """Set up the network proxy settings group."""
        proxy_group = QGroupBox("网络代理设置（普通代理即可，无需开启 TUN）")
        vbox = QVBoxLayout(proxy_group)
        vbox.setContentsMargins(10, 12, 10, 10)
        vbox.setSpacing(8)

        form = QFormLayout()
        form.setFieldGrowthPolicy(QFormLayout.AllNonFixedFieldsGrow)

        self.proxy_mode_combo = QComboBox()
        self.proxy_mode_combo.addItem("自动使用系统代理（推荐）", "system")
        self.proxy_mode_combo.addItem("手动指定普通代理 (HTTP / SOCKS5)", "manual")
        self.proxy_mode_combo.addItem("不使用代理（直连）", "direct")
        form.addRow("代理模式:", self.proxy_mode_combo)

        self.proxy_url_edit = QLineEdit()
        self.proxy_url_edit.setPlaceholderText("例如: http://127.0.0.1:7890 或 socks5://127.0.0.1:7890")
        form.addRow("代理地址:", self.proxy_url_edit)

        self.proxy_detected_label = QLabel("")
        self.proxy_detected_label.setStyleSheet("color: #64748b; font-size: 12px;")
        form.addRow("当前状态:", self.proxy_detected_label)

        vbox.addLayout(form)

        btn_row = QHBoxLayout()
        self.save_proxy_btn = QPushButton("保存代理设置")
        self.save_proxy_btn.setStyleSheet("QPushButton { padding: 6px 14px; font-weight: bold; }")
        self.refresh_proxy_btn = QPushButton("重新检测系统代理")
        btn_row.addWidget(self.save_proxy_btn)
        btn_row.addWidget(self.refresh_proxy_btn)
        btn_row.addStretch()
        vbox.addLayout(btn_row)

        parent_layout.addWidget(proxy_group)

    def _setup_api_credentials_group(self, parent_layout):
        """Set up the API credentials group."""
        api_group = QGroupBox("Telegram API 凭证")
        api_layout = QVBoxLayout(api_group)

        form = QFormLayout()
        form.setFieldGrowthPolicy(QFormLayout.AllNonFixedFieldsGrow)

        try:
            self.api_id_edit = QLineEdit()
            self.api_id_edit.setPlaceholderText("请输入 Telegram API ID")
            form.addRow("API ID:", self.api_id_edit)

            self.api_hash_edit = QLineEdit()
            self.api_hash_edit.setPlaceholderText("请输入 Telegram API Hash")
            self.api_hash_edit.setEchoMode(QLineEdit.Password)

            hash_container = QWidget()
            hash_layout = QHBoxLayout(hash_container)
            hash_layout.setContentsMargins(0, 0, 0, 0)
            hash_layout.setSpacing(5)
            hash_layout.addWidget(self.api_hash_edit, 1)

            self.show_password_btn = QPushButton("显示")
            self.show_password_btn.setToolTip("显示/隐藏 API Hash")
            self.show_password_btn.setCheckable(True)
            self.show_password_btn.setFixedWidth(52)
            self.show_password_btn.toggled.connect(self._toggle_password_visibility)
            hash_layout.addWidget(self.show_password_btn)

            form.addRow("API Hash:", hash_container)
            api_layout.addLayout(form)

        except Exception as e:
            logging.error(f"Error setting up API credentials group: {e}")
            error_label = QLabel(f"初始化 API 设置失败: {str(e)}")
            error_label.setStyleSheet("color: red;")
            api_layout.addWidget(error_label)

        self.save_btn = QPushButton("保存 API 凭证")
        self.save_btn.setStyleSheet("QPushButton { padding: 6px 14px; font-weight: bold; }")
        api_layout.addWidget(self.save_btn, 0)

        help_text = (
            "<p>如何获取 API ID 和 API Hash（如已登录则无需修改）：</p>"
            "<ol style='margin-top: 0; padding-left: 20px;'>"
            "<li>登录 <a href='https://my.telegram.org/apps'>my.telegram.org/apps</a></li>"
            "<li>进入 API development tools 创建一个桌面应用</li>"
            "<li>复制生成的 API ID 和 API Hash 填入上方保存</li>"
            "</ol>"
        )

        help_label = QLabel(help_text)
        help_label.setOpenExternalLinks(True)
        help_label.setWordWrap(True)
        help_label.setStyleSheet("margin: 4px 0; color: #64748b;")
        api_layout.addWidget(help_label)

        parent_layout.addWidget(api_group)

    def _setup_session_group(self, parent_layout):
        """Set up the session management group."""
        session_group = QGroupBox("Telegram 账号登录状态")
        session_layout = QVBoxLayout(session_group)
        session_layout.setContentsMargins(10, 14, 10, 10)
        session_layout.setSpacing(10)

        self.login_group = QGroupBox()
        self.login_group.setTitle("登录 Telegram")
        login_form = QFormLayout(self.login_group)
        login_form.setContentsMargins(8, 12, 8, 8)
        login_form.setSpacing(8)

        self.phone_edit = QLineEdit()
        self.phone_edit.setPlaceholderText("+8613800138000")

        self.get_code_btn = QPushButton("获取验证码")
        self.get_code_btn.setEnabled(False)

        phone_layout = QHBoxLayout()
        phone_layout.addWidget(self.phone_edit)
        phone_layout.addWidget(self.get_code_btn)
        login_form.addRow("手机号:", phone_layout)

        self.code_edit = QLineEdit()
        self.code_edit.setPlaceholderText("输入 Telegram 收到的验证码")
        login_form.addRow("验证码:", self.code_edit)

        self.password_edit = QLineEdit()
        self.password_edit.setPlaceholderText("两步验证密码（如有）")
        self.password_edit.setEchoMode(QLineEdit.Password)
        self.password_edit.returnPressed.connect(self.session_manager.login)
        login_form.addRow("两步密码:", self.password_edit)

        self.login_btn = QPushButton("验证码登录")
        self.login_btn.setEnabled(False)
        login_form.addRow(self.login_btn)

        self.qr_login_btn = QPushButton("扫码登录 (推荐)")
        self.qr_login_btn.setToolTip("使用手机端 Telegram 扫一扫登录，收不到验证码时使用")
        login_form.addRow(self.qr_login_btn)

        session_layout.addWidget(self.login_group)

        self.logged_in_group = QGroupBox()
        self.logged_in_group.setTitle("当前会话")
        logged_in_layout = QVBoxLayout(self.logged_in_group)
        logged_in_layout.setContentsMargins(8, 12, 8, 8)
        logged_in_layout.setSpacing(8)

        self.status_label = QLabel("已登录。")
        logged_in_layout.addWidget(self.status_label)

        self.logout_btn = QPushButton("退出当前账号")
        self.logout_btn.setStyleSheet("""
            QPushButton {
                padding: 6px 14px;
                font-weight: bold;
                color: #f44336;
            }
        """)
        logged_in_layout.addWidget(self.logout_btn, 0)

        session_layout.addWidget(self.logged_in_group)
        self.logged_in_group.setVisible(False)

        parent_layout.addWidget(session_group)

    def _connect_signals(self):
        """Connect signals to slots."""
        self.proxy_mode_combo.currentIndexChanged.connect(self._on_proxy_mode_changed)
        self.save_proxy_btn.clicked.connect(self._save_proxy_settings)
        self.refresh_proxy_btn.clicked.connect(self._refresh_proxy_status)

        self.save_btn.clicked.connect(self._save_api_credentials)
        self.show_password_btn.toggled.connect(self._toggle_password_visibility)

        self.phone_edit.textChanged.connect(self._update_login_button_state)
        self.code_edit.textChanged.connect(self._update_login_button_state)
        self.get_code_btn.clicked.connect(self._request_code)
        self.login_btn.clicked.connect(self.session_manager.login)
        self.qr_login_btn.clicked.connect(self.session_manager.login_qr)

        self.code_request_done.connect(self._on_code_request_done)
        self.code_request_error.connect(self._on_code_error)
        self.qr_login_done.connect(self._on_qr_login_done)

        self.logout_btn.clicked.connect(self.session_manager.logout)

    def _on_proxy_mode_changed(self):
        mode = self.proxy_mode_combo.currentData()
        self.proxy_url_edit.setEnabled(mode == "manual")
        self._refresh_proxy_status()

    def _refresh_proxy_status(self):
        sys_proxy = get_system_proxy_url()
        mode = self.proxy_mode_combo.currentData()
        if mode == "direct":
            self.proxy_detected_label.setText("直连模式（不使用任何代理）")
        elif mode == "manual":
            manual = self.proxy_url_edit.text().strip()
            self.proxy_detected_label.setText(
                f"手动代理: {manual or '未填写，将自动回退到系统代理'}"
            )
        else:
            if sys_proxy:
                self.proxy_detected_label.setText(f"已检测到系统代理: {sys_proxy}")
            else:
                self.proxy_detected_label.setText("未检测到系统代理，当前将直连（或请切换手动代理）")

    def _save_proxy_settings(self):
        mode = self.proxy_mode_combo.currentData()
        if mode == "direct":
            val = "direct"
        elif mode == "manual":
            val = self.proxy_url_edit.text().strip()
            if not val:
                QMessageBox.warning(self, "提示", "请输入代理地址，例如 http://127.0.0.1:7890")
                return
        else:
            val = ""

        self.config.set("settings.proxy_url", val)
        self.config.save()
        self._update_telegram_auth()
        self._refresh_proxy_status()
        QMessageBox.information(self, "已保存", "代理设置已保存，将在下次连接或下载时生效！")

    def _load_settings(self):
        """Load settings from config and check session status."""
        try:
            self.config.load()

            session_file = get_app_dir() / "session.session"
            is_session_exists = session_file.exists()
            if not self.config.get("session_path", ""):
                self.config.set("session_path", str(session_file))
            # Safely load API credentials if widgets exist
            if hasattr(self, "api_id_edit") and self.api_id_edit is not None:
                api_id = self.config.get("settings.api_id", "")
                self.api_id_edit.setText(str(api_id))

            if hasattr(self, "api_hash_edit") and self.api_hash_edit is not None:
                api_hash = self.config.get("settings.api_hash", "")
                self.api_hash_edit.setText(str(api_hash))

            # Load proxy settings
            proxy_val = str(self.config.get("settings.proxy_url", "") or "").strip()
            if proxy_val.lower() in ("none", "direct", "off", "false", "0"):
                idx = self.proxy_mode_combo.findData("direct")
                self.proxy_url_edit.clear()
            elif proxy_val:
                idx = self.proxy_mode_combo.findData("manual")
                self.proxy_url_edit.setText(proxy_val)
            else:
                idx = self.proxy_mode_combo.findData("system")
                self.proxy_url_edit.clear()
            if idx >= 0:
                self.proxy_mode_combo.setCurrentIndex(idx)
            self._on_proxy_mode_changed()

            # Load phone number if available and widget exists
            if hasattr(self, "phone_edit") and self.phone_edit is not None:
                phone = self.config.get("settings.phone", "")
                self.phone_edit.setText(phone)

            self._set_logged_in(is_session_exists, skip_validation=True)
            # Check if we have a valid session
            self._check_session_status()

        except Exception as e:
            logging.error(f"Error loading settings: {e}")
            QMessageBox.critical(self, "Error", f"Failed to load settings: {e}")

    def _check_session_status(self):
        """Check if we have a valid session and update UI accordingly."""
        # First check if we have API credentials
        if not (self.api_id_edit.text() and self.api_hash_edit.text()):
            self._set_logged_in(False, show_login=True)
            return

        # Then check if we have a session path
        session_path = self.config.get(
            "session_path", get_app_dir() / "session.session"
        )
        if not session_path:
            self._set_logged_in(False, show_login=True)
            return

        # Check if session file exists
        session_file = Path(session_path)
        if not session_file.exists():
            self._set_logged_in(False, show_login=True)
            return

        # If we got here, we have credentials and a session file
        # Validate the session immediately
        try:
            loop = asyncio.get_event_loop()
            if loop.is_running():
                loop.create_task(self._validate_session_async())
            else:
                loop.run_until_complete(self._validate_session_async())
        except RuntimeError:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            loop.run_until_complete(self._validate_session_async())
            loop.close()

    async def _validate_session_async(self):
        """Asynchronously validate the Telegram session."""
        try:
            # First ensure we have valid API credentials
            if not (self.api_id_edit.text() and self.api_hash_edit.text()):
                self._set_logged_in(False, show_login=True)
                return

            # Initialize or update the Telegram auth instance
            self._update_telegram_auth()
            telegram_auth = self.telegram_auth
            if not telegram_auth:
                self._set_logged_in(False, show_login=True)
                return

            # Try to connect and validate the session
            try:
                await telegram_auth.initialize()
                if not telegram_auth.client:
                    self._set_logged_in(False, show_login=True)
                    return
                is_valid = await telegram_auth.client.is_user_authorized()

                # Update UI based on validation result
                if is_valid:
                    # Successfully validated session
                    self._set_logged_in(True, skip_validation=True)
                else:
                    # Session exists but is not authorized - show login
                    self._set_logged_in(False, show_login=True)

            except Exception as auth_error:
                logging.error(f"Session validation error: {auth_error}")
                # If we can't validate (e.g., network issue), keep current UI state
                # but show an error message
                self.status_label.setText(
                    f"验证会话时出错: {str(auth_error)}\n"
                    "请检查代理/网络连接后重试。"
                )
            finally:
                # Always close the Telegram client to unlock the session file
                await telegram_auth.close()

        except Exception as e:
            logging.error(f"Unexpected error during session validation: {e}")
            # On any unexpected error, show login form
            self._set_logged_in(False, show_login=True)

    def _save_api_credentials(self):
        """Save API credentials to config."""
        api_id = self.api_id_edit.text().strip()
        api_hash = self.api_hash_edit.text().strip()

        if not api_id or not api_hash:
            QMessageBox.warning(self, "提示", "请同时输入 API ID 和 API Hash。")
            return

        try:
            # Validate API ID is a number
            int(api_id)
        except ValueError:
            QMessageBox.warning(self, "提示", "API ID 必须是数字。")
            return

        # Save to config
        self.config.set("settings.api_id", api_id)
        self.config.set("settings.api_hash", api_hash)
        self.config.save()

        # Update the Telegram auth instance
        self._update_telegram_auth()

        QMessageBox.information(self, "成功", "API 凭证保存成功！")

        # Emit signal
        self.api_credentials_saved.emit({"api_id": api_id, "api_hash": api_hash})

    def _toggle_password_visibility(self, checked: bool):
        """Toggle password visibility."""
        if checked:
            self.api_hash_edit.setEchoMode(QLineEdit.Normal)
            self.show_password_btn.setText("隐藏")
        else:
            self.api_hash_edit.setEchoMode(QLineEdit.Password)
            self.show_password_btn.setText("显示")

    def _update_login_button_state(self):
        """Update the state of the login button based on input."""
        phone = self.phone_edit.text().strip()
        code = self.code_edit.text().strip()

        # Enable/disable get code button based on phone number
        self.get_code_btn.setEnabled(bool(phone))

        # Enable login button if we have both phone and code, regardless of password
        self.login_btn.setEnabled(bool(phone) and bool(code))

    def _update_telegram_auth(self):
        """Update the Telegram auth instance with current credentials."""
        api_id = self.api_id_edit.text().strip()
        api_hash = self.api_hash_edit.text().strip()

        if not api_id or not api_hash:
            return

        # Create or update the Telegram auth instance
        session_path = Path(self.config.get("session_path", ""))
        if not session_path:
            from telegram_download_chat.paths import get_app_dir

            session_path = get_app_dir() / "session.session"
            session_path.parent.mkdir(parents=True, exist_ok=True)
            self.config.set("session_path", str(session_path))

        proxy_url = self.config.get("settings.proxy_url") or None
        self.telegram_auth = TelegramAuth(
            api_id=int(api_id),
            api_hash=api_hash,
            session_path=session_path,
            proxy_url=proxy_url,
        )

    async def _request_code_async(self, phone):
        """Send the code request to Telegram using TelegramChatDownloader.

        This method handles the entire code request flow including validation,
        error handling, and UI updates.
        """
        logging.debug("Starting _request_code_async method")

        # Get credentials and phone number
        api_id = self.api_id_edit.text().strip()
        api_hash = self.api_hash_edit.text().strip()

        logging.debug(
            f"Using API ID: {api_id}, API Hash: {'*' * 8 + api_hash[-4:] if api_hash else 'None'}"
        )

        try:
            # Validate inputs
            if not all([api_id, api_hash]):
                error_msg = "API ID and API Hash are required"
                logging.error(error_msg)
                raise ValueError(error_msg)
            if not phone:
                error_msg = "Phone number is required"
                logging.error(error_msg)
                raise ValueError(error_msg)

            logging.debug("Creating TelegramChatDownloader instance")
            try:
                self.downloader = TelegramChatDownloader()
                logging.debug("TelegramChatDownloader instance created successfully")
            except Exception as e:
                error_msg = f"Failed to create TelegramChatDownloader: {str(e)}"
                logging.error(error_msg, exc_info=True)
                raise

            logging.debug("Initiating Telegram connection...")
            try:
                # Store the phone_code_hash from the downloader's client
                await self.downloader.connect(phone)
                # Get the phone_code_hash from the downloader's client
                if hasattr(self.downloader, "client") and hasattr(
                    self.downloader.client, "phone_code_hash"
                ):
                    self.phone_code_hash = self.downloader.client.phone_code_hash
                else:
                    self.phone_code_hash = getattr(
                        self.downloader, "phone_code_hash", None
                    )

                if not self.phone_code_hash:
                    logging.warning("No phone_code_hash received from downloader")
                else:
                    logging.info(
                        f"Successfully connected to Telegram, phone_code_hash: {self.phone_code_hash}"
                    )
            except Exception as e:
                error_msg = f"Failed to connect to Telegram: {str(e)}"
                logging.error(error_msg, exc_info=True)
                raise

            # Save phone number to config
            try:
                self.config.set("settings.phone", phone)
                self.config.save()
                logging.debug(f"Saved phone number to config: {phone}")
            except Exception as e:
                error_msg = f"Failed to save phone number to config: {str(e)}"
                logging.error(error_msg, exc_info=True)
                # Don't raise, as this isn't critical for the login flow

            logging.info("Verification code request completed successfully")
            logging.info(f"Successfully requested verification code for {phone}")
            return True

        except Exception as e:
            logging.error(f"Error in _request_code_async: {str(e)}", exc_info=True)
            # Re-raise the exception to be handled by the done callback
            raise
        finally:
            downloader = getattr(self, "downloader", None)
            if downloader is not None:
                try:
                    await downloader.close()
                finally:
                    self.downloader = None

    def _on_qr_login_done(self, succeeded: bool, message: str):
        """Finish a QR login on the UI thread (widgets are not thread-safe)."""
        self.session_manager.finish_qr_login(succeeded, message)

    def _request_code(self):
        """Request a login code from Telegram."""
        logging.debug("Get Code button clicked")
        try:
            # Get phone number and validate
            phone = self.phone_edit.text().strip()
            if not phone:
                error_msg = "Phone number is empty"
                logging.warning(error_msg)
                QMessageBox.warning(
                    self, "Error", "Please enter your phone number first."
                )
                return

            logging.debug(f"Starting code request for phone: {phone}")

            # Disable UI elements during code request
            self.phone_edit.setEnabled(False)
            self.code_edit.clear()
            self.login_btn.setEnabled(False)
            self.get_code_btn.setEnabled(False)
            self.get_code_btn.setText("Sending...")

            # Show loading state
            status_msg = f"Sending verification code to {phone}..."
            logging.debug(status_msg)
            if hasattr(self, "log_view"):
                self.log_view.append(status_msg)

            # Create a new task in the default executor to run the async code
            def run_async():
                try:
                    asyncio.run(
                        asyncio.wait_for(self._request_code_async(phone), timeout=60)
                    )
                    self.code_request_done.emit(phone)
                except Exception as e:
                    logging.error(f"Error in run_async: {e}", exc_info=True)
                    self.code_request_error.emit(str(e))

            # Start the async task in a separate thread
            import threading

            thread = threading.Thread(target=run_async, daemon=True)
            thread.start()
        except Exception as e:
            error_msg = f"Failed to start code request: {str(e)}"
            logging.error(error_msg, exc_info=True)
            if hasattr(self, "log_view"):
                self.log_view.append(error_msg)
            QMessageBox.critical(self, "Error", error_msg)
            # Reset UI on error
            self.phone_edit.setEnabled(True)
            self.get_code_btn.setEnabled(True)
            self.get_code_btn.setText("Get Code")

    def _on_code_error(self, error_msg):
        """Handle errors during code request.

        Args:
            error_msg: Error message to display
        """
        logging.error(f"Code request error: {error_msg}")
        if hasattr(self, "log_view"):
            self.log_view.append(f"Error: {error_msg}")

        # Re-enable UI elements
        self.phone_edit.setEnabled(True)
        self.get_code_btn.setEnabled(True)
        self.get_code_btn.setText("获取验证码")

        # Show error message
        QMessageBox.critical(
            self, "错误", f"获取验证码失败: {error_msg}"
        )

    def _on_code_request_done(self, phone: str) -> None:
        """Handle completion of the code request.

        Args:
            phone: The phone number the code was sent to
        """
        try:
            # Update UI first to show success state
            success_msg = (
                f"验证码已发送至 {phone}，通常会发送到你已登录设备的「Telegram」官方对话中。\n\n"
                "如果收不到验证码，建议直接点击「扫码登录」。"
            )
            if hasattr(self, "log_view"):
                self.log_view.append(success_msg)
            logging.info(success_msg)

            # Update UI
            self.code_edit.setFocus()
            self.phone_edit.setEnabled(True)
            self.get_code_btn.setEnabled(True)
            self.login_btn.setEnabled(True)
            self.get_code_btn.setText("重新发送")

            # Save phone number
            self.config.set("settings.phone", phone)
            self.config.save()

            # Show success message
            QMessageBox.information(self, "验证码已发送", success_msg)

        except asyncio.CancelledError:
            self.log_view.append("已取消获取验证码")

        except TelegramAuthError as e:
            error_msg = f"发送验证码失败: {str(e)}"
            self.log_view.append(error_msg)
            QMessageBox.critical(self, "错误", error_msg)

        except Exception as e:
            error_msg = f"发生意外错误: {str(e)}"
            self.log_view.append(error_msg)
            QMessageBox.critical(
                self, "错误", f"发生意外错误: {str(e)}"
            )

        finally:
            # Always re-enable UI elements
            self.phone_edit.setEnabled(True)
            self.get_code_btn.setEnabled(True)
            self.get_code_btn.setText("获取验证码")

    def _handle_async_exception(self, task):
        """Handle exceptions from async tasks."""
        try:
            # This will re-raise any exception that occurred in the task
            task.result()
        except Exception as e:
            logging.error(f"Error in async task: {e}")
            # Show error in the UI
            QMessageBox.critical(self, "Error", f"An error occurred: {str(e)}")

    def _check_for_updates(self):
        """Check GitHub for a newer release in a background thread.

        The button is intentionally left enabled so it can be clicked again.
        """
        self.update_status_label.setText("Checking for updates...")

        self._update_request_id += 1
        request_id = self._update_request_id

        def run_check():
            try:
                result = update_checker.check_for_update()
            except Exception as exc:  # pragma: no cover - defensive
                logging.error(f"Update check failed: {exc}", exc_info=True)
                result = {
                    "current": update_checker.get_current_version(),
                    "latest": None,
                    "update_available": False,
                    "download_url": None,
                    "error": str(exc),
                }
            self.update_check_done.emit(request_id, result)

        thread = threading.Thread(target=run_check, daemon=True)
        thread.start()

    def _on_update_check_done(self, request_id: int, result: dict):
        """Handle the result of an update check (runs on the GUI thread)."""
        # Drop results from a superseded check so a slow/stale response can't
        # clobber the state set by a newer one.
        if request_id != self._update_request_id:
            return
        self._apply_update_check_result(result)

    def _apply_update_check_result(self, result: dict):
        """Update the UI to reflect an update-check result.

        When an update is available the "Check updates" button is replaced with
        a "Download" button; otherwise "Check updates" stays visible (and
        clickable) so the user can re-check.
        """
        error = result.get("error")
        latest = result.get("latest")
        current = result.get("current") or update_checker.get_current_version()
        update_available = bool(result.get("update_available"))

        if error:
            self.update_status_label.setText(f"Update check failed: {error}")
            self._update_download_url = None
            self.download_update_btn.setVisible(False)
            self.check_updates_btn.setVisible(True)
            return

        if update_available and latest:
            install_dir = app_updater.find_app_install_dir()
            if install_dir is not None:
                # Two-part embeddable install: apply the tiny app-<version>.zip
                # in place ("Update now") instead of opening the browser.
                self._in_app_update = True
                self._update_app_url = update_checker.get_app_update_url(latest)
                self._update_download_url = None
                self.download_update_btn.setText("Update now")
            else:
                # download_url is a Windows installer asset; only follow it on
                # Windows. Other platforms open the releases page in the browser.
                self._in_app_update = False
                self._update_app_url = None
                if update_checker.is_windows():
                    self._update_download_url = (
                        result.get("download_url")
                        or update_checker.get_releases_page_url()
                    )
                else:
                    self._update_download_url = update_checker.get_releases_page_url()
                self.download_update_btn.setText("Download")
            self.update_status_label.setText(
                f"Update available: {latest} (current: {current})"
            )
            self.check_updates_btn.setVisible(False)
            self.download_update_btn.setVisible(True)
        else:
            self._in_app_update = False
            self._update_app_url = None
            self._update_download_url = None
            shown = latest or current
            self.update_status_label.setText(f"You're up to date (latest: {shown})")
            self.download_update_btn.setVisible(False)
            self.check_updates_btn.setVisible(True)

    def _download_update(self):
        """Handle the update button: in-app install (embeddable) or browser."""
        if self._in_app_update:
            self._install_app_update()
        else:
            self._open_download_url()

    def _open_download_url(self):
        """Open the available update build in the browser."""
        # URL was resolved in _apply_update_check_result (Windows installer
        # asset on Windows, releases page elsewhere).
        url = self._update_download_url or update_checker.get_releases_page_url()
        # QDesktopServices.openUrl reports failure by returning False (no
        # desktop URL handler), not by raising, so fall back on a falsy return
        # as well as on an exception.
        try:
            opened = QDesktopServices.openUrl(QUrl(url))
        except Exception:  # pragma: no cover - fallback
            opened = False
        if not opened:
            webbrowser.open(url)

    def _install_app_update(self):
        """Download and apply the app-<version>.zip in a background thread."""
        url = self._update_app_url
        if not url:  # pragma: no cover - defensive
            return
        self.download_update_btn.setEnabled(False)
        self.update_status_label.setText("Downloading update...")

        self._update_install_id += 1
        request_id = self._update_install_id

        def run_install():
            try:
                version = app_updater.perform_app_update(url)
                result = {"version": version, "error": None}
            except Exception as exc:  # pragma: no cover - defensive
                logging.error(f"In-app update failed: {exc}", exc_info=True)
                result = {"version": None, "error": str(exc)}
            self.update_install_done.emit(request_id, result)

        threading.Thread(target=run_install, daemon=True).start()

    def _on_update_install_done(self, request_id: int, result: dict):
        """Handle completion of an in-app update install (on the GUI thread)."""
        if request_id != self._update_install_id:
            return
        self.download_update_btn.setEnabled(True)
        error = result.get("error")
        if error:
            self.update_status_label.setText(f"Update failed: {error}")
            QMessageBox.critical(self, "Update failed", error)
            return

        version = result.get("version")
        self.update_status_label.setText(f"Updated to {version}. Restart to apply.")
        self.download_update_btn.setVisible(False)
        choice = QMessageBox.question(
            self,
            "Update installed",
            f"Version {version} installed. Restart now to apply?",
            QMessageBox.Yes | QMessageBox.No,
        )
        if choice == QMessageBox.Yes:
            self._restart_application()

    def _restart_application(self):
        """Relaunch the GUI (a fresh process picks up the swapped app/ code)."""
        from PySide6.QtCore import QProcess
        from PySide6.QtWidgets import QApplication

        # sys.executable is the embeddable python; -m loads the new app code.
        QProcess.startDetached(sys.executable, ["-m", "telegram_download_chat", "gui"])
        QApplication.quit()

    def _set_logged_in(
        self, logged_in: bool, skip_validation: bool = False, show_login: bool = False
    ):
        """Update the UI based on login state.

        Args:
            logged_in: Whether the user is currently logged in
            skip_validation: If True, skip session validation
            show_login: If True, force show the login UI
        """
        # Tell the rest of the window, so a download is not started without a
        # session: the startup validation path never emitted this before. The
        # state is also stored, because the first emit happens while the tab is
        # being constructed, before MainWindow connects to the signal.
        self.is_logged_in = bool(logged_in) and not show_login
        self.auth_state_changed.emit(self.is_logged_in)

        # Force show login UI if requested
        if show_login:
            self.login_group.setVisible(True)
            self.logged_in_group.setVisible(False)

            # Enable all login-related fields
            self.phone_edit.setEnabled(True)
            self.code_edit.setEnabled(True)
            self.password_edit.setEnabled(True)
            self.get_code_btn.setEnabled(True)
            self.qr_login_btn.setEnabled(True)
            self.login_btn.setEnabled(False)  # Will be enabled when code is entered

            # Clear any sensitive data
            self.code_edit.clear()
            self.password_edit.clear()
            self.status_label.setText("请登录 Telegram 账号")
            return

        # Handle normal login state
        self.login_group.setVisible(not logged_in)
        self.logged_in_group.setVisible(logged_in)

        if logged_in:
            # Clear sensitive fields
            self.code_edit.clear()
            self.password_edit.clear()

            # Get session info
            phone = self.phone_edit.text().strip() or self.config.get(
                "settings.phone", ""
            )
            session_path = self.config.get(
                "session_path", get_app_dir() / "session.session"
            )
            session_name = (
                Path(session_path).name if session_path else "Unknown session"
            )

            # Show loading state while validating
            if not skip_validation:
                self.status_label.setText("正在验证账号会话...")
                self.logout_btn.setEnabled(False)
                return

            # Update status with session info
            self.status_label.setText(
                f"当前已登录手机号: {phone or '未知'}\n"
                f"会话文件: {session_name}"
            )
            self.logout_btn.setEnabled(True)

            # Save session path if available
            if (
                not session_path
                and hasattr(self, "telegram_auth")
                and self.telegram_auth
            ):
                self.config.set("session_path", self.telegram_auth.session_path)
                self.config.save()
        else:
            # Clear session data on logout
            if hasattr(self, "telegram_auth") and self.telegram_auth:
                self.telegram_auth = None
            self.status_label.setText("未登录")
            self.logout_btn.setEnabled(False)
