"""Async WebUI backend and REST/SSE API for Telegram Download Chat (NAS / Docker ready)."""

from __future__ import annotations

import argparse
import asyncio
from collections import deque
import hashlib
import hmac
import json
import logging
import os
from pathlib import Path
import re
import shutil
import sys
import time
from typing import Any, Dict, List, Optional, Set, Tuple
import yaml

from telegram_download_chat import __version__
from telegram_download_chat.core.auth_utils import (
    TelegramAuth,
    TelegramAuthError,
    build_proxy_url,
    decompose_proxy_url,
    mask_proxy_url,
    resolve_proxy_url,
)
from telegram_download_chat.core.completion import inspect_chat_completion
from telegram_download_chat.core.crypto_accel import active_aes_backend, enable_native_aes
from telegram_download_chat.core.media import MEDIA_CATEGORY_ALIASES, scan_folder_summary
from telegram_download_chat.core.progress import PROGRESS_ENV_VAR, parse_progress_line
from telegram_download_chat.core.qr_login import QrLoginError, qr_code_matrix, qr_login
from telegram_download_chat.paths import (
    ensure_app_dirs,
    get_app_dir,
    get_default_config,
    get_default_config_path,
    get_downloads_dir,
)

enable_native_aes()

log = logging.getLogger(__name__)

_STATIC_DIR = Path(__file__).parent / "static"
_COOKIE_NAME = "tdc_web_auth"
_CATEGORY_NAMES = {name for names in MEDIA_CATEGORY_ALIASES.values() for name in names}
_SUMMARY_KEYS = ("cached_files", "downloaded_files", "failed_files")


def _matrix_to_svg(matrix: List[List[bool]]) -> str:
    """Render a boolean QR matrix into a crisp standalone SVG string."""
    size = len(matrix)
    rects = []
    for y, row in enumerate(matrix):
        for x, cell in enumerate(row):
            if cell:
                rects.append(f'<rect x="{x}" y="{y}" width="1" height="1"/>')
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {size} {size}" '
        f'width="220" height="220" shape-rendering="crispEdges" role="img" '
        f'aria-label="Telegram 登录二维码">'
        f'<rect width="{size}" height="{size}" fill="#ffffff"/>'
        f'<g fill="#0f172a">{"".join(rects)}</g></svg>'
    )


def _read_config() -> Dict[str, Any]:
    ensure_app_dirs()
    cfg_path = get_default_config_path()
    if not cfg_path.is_file():
        cfg = get_default_config()
        _write_config(cfg)
        return cfg
    try:
        data = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
        if not isinstance(data, dict):
            data = get_default_config()
    except Exception:
        data = get_default_config()
    data.setdefault("settings", {})
    data.setdefault("form_settings", {})
    data.setdefault("chats_map", {})
    return data


def _write_config(data: Dict[str, Any]) -> None:
    ensure_app_dirs()
    cfg_path = get_default_config_path()
    tmp = cfg_path.with_name(f"{cfg_path.name}.tmp")
    tmp.write_text(
        yaml.safe_dump(data, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )
    os.replace(tmp, cfg_path)


def _session_path() -> Path:
    ensure_app_dirs()
    return get_app_dir() / "session.session"


def _safe_dir_under_downloads(raw: str, *, group: bool = False) -> Path:
    """Resolve the picker selection inside the configured NAS download mount."""
    root = get_downloads_dir().resolve()
    raw = raw.strip()
    if raw in ("", ".", "/"):
        if group:
            raise ValueError("请选择下载根目录下的群组文件夹。")
        root.mkdir(parents=True, exist_ok=True)
        return root
    candidate = (root / raw).resolve()
    if not candidate.is_relative_to(root):
        raise FileNotFoundError("路径超出下载目录范围，无权访问")
    if candidate.is_file():
        if group:
            raise ValueError("接续下载需要选择群组文件夹，不能选择文件。")
        candidate = candidate.parent  # Legacy reference-file picker.
    if not candidate.is_dir():
        raise FileNotFoundError("文件夹不存在")
    if group and candidate == root:
        raise ValueError("请选择下载根目录下的群组文件夹。")
    if group and candidate.name.casefold() in _CATEGORY_NAMES:
        raise ValueError("选中了文件类型目录，请向上选择对应的群组文件夹。")
    return candidate


def _download_form(form: Dict[str, Any]) -> Dict[str, Any]:
    """Use exactly the same layout for the CLI and local completion checks."""
    form = dict(form)
    existing = bool(form.get("existing_mode"))
    raw = str(form.get("skip_dir") or "").strip()
    if not raw and not existing:
        form["skip_dir"] = ""
        return form
    folder = _safe_dir_under_downloads(raw, group=existing)
    form["skip_dir"] = str(folder)
    if existing:
        form.update(media=True, split="topics", no_attachments_dir=True, save_to_skip_dir=True)
    if not form.get("save_to_skip_dir") or folder == get_downloads_dir().resolve():
        return form

    # Old forms can request the same in-place layout without existing_mode.
    # Keep their chosen filters, but never replace a third-party messages.*.
    direct = bool(form.get("no_attachments_dir"))
    if direct:
        chat = str(form.get("chat") or "").strip().lower()
        if not chat or chat.startswith(("folder:", "--")) or "," in chat or chat.endswith(".json"):
            raise ValueError("一个已有目录只能对应一个频道或群组。")
        form["overwrite"] = False
    elif str(form.get("output") or "").strip():
        return form

    stem = "tgdown_messages" if direct else "messages"
    subchat = str(form.get("subchat") or "").strip()
    if subchat:
        # No user-provided URL component may become a filesystem path.
        match = re.fullmatch(r"(?:https://t\.me/c/[0-9]+/)?([0-9]{1,12})/?", subchat)
        if not match or int(match[1]) <= 0:
            raise ValueError("子话题请填写正整数 ID 或 https://t.me/c/群编号/话题编号。")
        form["subchat"] = str(int(match[1]))
        stem += f"_subchat_{form['subchat']}"
    form["output"] = str(folder / f"{stem}.json")
    return form


def _check_completion(body: Dict[str, Any]) -> Dict[str, Any]:
    options = dict(body.get("options") or {})
    fields = {k: v for k, v in body.items() if k != "options"}
    form = _download_form({**options, **fields})
    return inspect_chat_completion(
        get_downloads_dir(), str(form.get("chat") or "").strip(), form,
        chat_name=str(form.get("chat_name") or "").strip(),
        output_file=str(form.get("output") or "").strip(),
    )


def _build_cmd_args(form: Dict[str, Any]) -> List[str]:
    chat = str(form.get("chat") or "").strip()
    if not chat:
        raise ValueError("请输入或选择目标频道 / 群组")
    form = _download_form(form)
    args: List[str] = [chat]

    output_path = str(form.get("output") or "").strip()
    if output_path:
        args.extend(["--output", output_path])

    limit = int(form.get("limit") or 0)
    if limit > 0:
        args.extend(["--limit", str(limit)])

    max_date = str(form.get("from_date") or "").strip()
    if max_date:
        args.extend(["--max-date", max_date])

    last_days = int(form.get("last_days") or 0)
    if last_days > 0:
        args.extend(["--last-days", str(last_days)])

    min_date = str(form.get("until") or "").strip()
    if min_date:
        args.extend(["--min-date", min_date])

    subchat = str(form.get("subchat") or "").strip()
    if subchat:
        args.extend(["--subchat", subchat])

    user = str(form.get("user") or "").strip()
    if user:
        args.extend(["--user", user])

    sort_order = str(form.get("sort") or "asc").strip() or "asc"
    args.extend(["--sort", sort_order])

    split_by = str(form.get("split") or "").strip()
    if split_by:
        args.extend(["--split", split_by])

    if form.get("overwrite"):
        args.append("--overwrite")
    if form.get("no_attachments_dir"):
        args.append("--no-attachments-dir")
    if form.get("media"):
        args.append("--media")
    if form.get("html"):
        args.append("--html")
    if form.get("pdf"):
        args.append("--pdf")
    if form.get("comments"):
        args.append("--comments")
        cl = form.get("comments_limit")
        if cl not in (None, "", 0, "0"):
            args.extend(["--comments-limit", str(int(cl))])

    if form.get("skip_dir"):
        args.extend(["--skip-dir", form["skip_dir"]])

    return args


class WebController:
    """Manages download subprocesses, auth flows, SSE clients, and config state."""

    def __init__(self, web_password: str = "") -> None:
        self.web_password = (web_password or "").strip()
        self._cookie_token = (
            hashlib.sha256(f"{self.web_password}:tdc-web-salt".encode("utf-8")).hexdigest()
            if self.web_password
            else ""
        )
        self.process: Optional[asyncio.subprocess.Process] = None
        self.running = False
        self.stopping = False
        self.stopped_by_user = False
        self.last_exit_code: Optional[int] = None
        self.speed_mbps = 0.0
        self.downloaded_bytes = 0
        self.total_bytes = 0
        self.progress_current = 0
        self.progress_total = 0
        self.status_text = "待机中"
        self.media_summary = dict.fromkeys(_SUMMARY_KEYS, 0)
        self.active_files: Dict[str, Dict[str, Any]] = {}
        self.logs: deque[str] = deque(maxlen=1500)
        self.sse_queues: Set[asyncio.Queue[Tuple[str, Any]]] = set()

        # Auth state
        self._pending_phone_auth: Optional[TelegramAuth] = None
        self._pending_phone: str = ""
        self._pending_phone_hash: Optional[str] = None

        self._qr_task: Optional[asyncio.Task] = None
        self._qr_auth: Optional[TelegramAuth] = None
        self._qr_state: Dict[str, Any] = {
            "status": "idle",
            "qr_svg": "",
            "url": "",
            "message": "",
            "password_error": "",
            "user": None,
        }
        self._qr_pw_future: Optional[asyncio.Future[str]] = None
        self._cached_user: Optional[Dict[str, Any]] = None

    def is_authorized_cookie(self, cookie_val: Optional[str]) -> bool:
        if not self.web_password:
            return True
        if not cookie_val:
            return False
        return hmac.compare_digest(cookie_val, self._cookie_token)

    def broadcast(self, event: str, data: Any) -> None:
        dead: List[asyncio.Queue] = []
        for q in self.sse_queues:
            try:
                if q.full():
                    try:
                        q.get_nowait()
                    except asyncio.QueueEmpty:
                        pass
                q.put_nowait((event, data))
            except Exception:
                dead.append(q)
        for q in dead:
            self.sse_queues.discard(q)

    def append_log(self, line: str) -> None:
        self.logs.append(line)
        self.broadcast("log", {"line": line})

    def runtime_snapshot(self) -> Dict[str, Any]:
        return {
            "running": self.running,
            "stopping": self.stopping,
            "stopped_by_user": self.stopped_by_user,
            "last_exit_code": self.last_exit_code,
            "speed_mbps": self.speed_mbps,
            "downloaded_bytes": self.downloaded_bytes,
            "total_bytes": self.total_bytes,
            "progress_current": self.progress_current,
            "progress_total": self.progress_total,
            "status_text": self.status_text,
            "media_summary": dict(self.media_summary),
            "active_files": list(self.active_files.values())[:24],
        }

    def _build_telegram_auth(self) -> TelegramAuth:
        cfg = _read_config()
        settings = cfg.get("settings") or {}
        raw_id = str(settings.get("api_id") or "").strip()
        raw_hash = str(settings.get("api_hash") or "").strip()
        if not raw_id or raw_id == "YOUR_API_ID" or not raw_hash or raw_hash == "YOUR_API_HASH":
            raise TelegramAuthError("请先填写并保存有效的 API ID 和 API Hash。")
        try:
            api_id = int(raw_id)
        except ValueError as exc:
            raise TelegramAuthError("API ID 必须是纯数字。") from exc
        proxy_url = str(settings.get("proxy_url") or "").strip() or None
        return TelegramAuth(
            api_id=api_id,
            api_hash=raw_hash,
            session_path=_session_path(),
            proxy_url=proxy_url,
        )

    async def check_auth_status(self, live: bool = False) -> Dict[str, Any]:
        cfg = _read_config()
        settings = cfg.get("settings") or {}
        raw_id = str(settings.get("api_id") or "").strip()
        raw_hash = str(settings.get("api_hash") or "").strip()
        has_creds = bool(
            raw_id
            and raw_id != "YOUR_API_ID"
            and raw_hash
            and raw_hash != "YOUR_API_HASH"
        )
        sess_exists = _session_path().is_file() and _session_path().stat().st_size > 0
        if not has_creds or not sess_exists:
            self._cached_user = None
            return {
                "has_credentials": has_creds,
                "session_exists": sess_exists,
                "authenticated": False,
                "user": None,
            }

        if not live and self._cached_user is not None:
            return {
                "has_credentials": True,
                "session_exists": True,
                "authenticated": True,
                "user": self._cached_user,
            }

        if self.running:
            return {
                "has_credentials": True,
                "session_exists": True,
                "authenticated": self._cached_user is not None or sess_exists,
                "user": self._cached_user,
                "busy": True,
            }

        auth: Optional[TelegramAuth] = None
        try:
            auth = self._build_telegram_auth()
            await auth.initialize()
            ok = auth.is_authenticated()
            user_info = None
            if ok and auth.client is not None:
                me = await auth.client.get_me()
                if me is not None:
                    name = " ".join(
                        filter(None, [getattr(me, "first_name", ""), getattr(me, "last_name", "")])
                    ).strip()
                    user_info = {
                        "id": getattr(me, "id", None),
                        "name": name or getattr(me, "username", "") or str(getattr(me, "id", "")),
                        "username": getattr(me, "username", "") or "",
                        "phone": getattr(me, "phone", "") or "",
                        "premium": bool(getattr(me, "premium", False)),
                    }
            self._cached_user = user_info if ok else None
            return {
                "has_credentials": True,
                "session_exists": True,
                "authenticated": bool(ok),
                "user": user_info,
            }
        except Exception as exc:
            return {
                "has_credentials": has_creds,
                "session_exists": sess_exists,
                "authenticated": False,
                "user": None,
                "error": str(exc),
            }
        finally:
            if auth is not None:
                await auth.close()

    async def cancel_qr(self) -> None:
        if self._qr_pw_future and not self._qr_pw_future.done():
            self._qr_pw_future.cancel()
        self._qr_pw_future = None
        if self._qr_task and not self._qr_task.done():
            self._qr_task.cancel()
            try:
                await self._qr_task
            except (asyncio.CancelledError, Exception):
                pass
        self._qr_task = None
        if self._qr_auth is not None:
            try:
                await self._qr_auth.close()
            except Exception:
                pass
            self._qr_auth = None
        self._qr_state = {
            "status": "idle",
            "qr_svg": "",
            "url": "",
            "message": "",
            "password_error": "",
            "user": None,
        }

    async def start_qr_login(self) -> Dict[str, Any]:
        if self.running:
            raise RuntimeError("当前正在执行下载任务，请先停止下载再扫码登录。")
        await self.cancel_qr()
        auth = self._build_telegram_auth()
        await auth.initialize()
        if auth.is_authenticated() and auth.client is not None:
            me = await auth.client.get_me()
            await auth.close()
            user_info = {
                "id": getattr(me, "id", None),
                "name": getattr(me, "first_name", "") or getattr(me, "username", ""),
                "username": getattr(me, "username", "") or "",
            }
            self._cached_user = user_info
            self._qr_state = {
                "status": "authorized",
                "qr_svg": "",
                "url": "",
                "message": "当前账号已登录！",
                "password_error": "",
                "user": user_info,
            }
            return dict(self._qr_state)

        self._qr_auth = auth
        self._qr_state = {
            "status": "starting",
            "qr_svg": "",
            "url": "",
            "message": "正在向 Telegram 请求登录二维码…",
            "password_error": "",
            "user": None,
        }
        first_code_ready: asyncio.Future[None] = asyncio.get_running_loop().create_future()

        def _on_code(url: str) -> None:
            svg = _matrix_to_svg(qr_code_matrix(url))
            self._qr_state.update(
                {
                    "status": "pending",
                    "qr_svg": svg,
                    "url": url,
                    "message": "请用手机端 Telegram → 设置 → 设备 → 扫描二维码",
                }
            )
            self.broadcast("qr", dict(self._qr_state))
            if not first_code_ready.done():
                first_code_ready.set_result(None)

        async def _ask_password() -> str:
            loop = asyncio.get_running_loop()
            fut: asyncio.Future[str] = loop.create_future()
            self._qr_pw_future = fut
            self._qr_state["status"] = "need_2fa"
            self._qr_state["message"] = "扫码已确认，请输入两步验证密码 (2FA)"
            self.broadcast("qr", dict(self._qr_state))
            if not first_code_ready.done():
                first_code_ready.set_result(None)
            return await fut

        def _on_pw_error(err: str) -> None:
            self._qr_state["password_error"] = "两步验证密码不正确，请重新输入"
            self._qr_state["status"] = "need_2fa"
            self.broadcast("qr", dict(self._qr_state))

        async def _runner() -> None:
            try:
                user = await qr_login(
                    auth.client,
                    on_code=_on_code,
                    password=_ask_password,
                    password_attempts=3,
                    on_password_error=_on_pw_error,
                )
                name = " ".join(
                    filter(None, [getattr(user, "first_name", ""), getattr(user, "last_name", "")])
                ).strip()
                user_info = {
                    "id": getattr(user, "id", None),
                    "name": name or getattr(user, "username", "") or str(getattr(user, "id", "")),
                    "username": getattr(user, "username", "") or "",
                    "phone": getattr(user, "phone", "") or "",
                    "premium": bool(getattr(user, "premium", False)),
                }
                self._cached_user = user_info
                self._qr_state = {
                    "status": "authorized",
                    "qr_svg": "",
                    "url": "",
                    "message": f"登录成功！欢迎 {user_info['name']}",
                    "password_error": "",
                    "user": user_info,
                }
                self.broadcast("qr", dict(self._qr_state))
            except asyncio.CancelledError:
                pass
            except QrLoginError as exc:
                self._qr_state.update({"status": "error", "message": str(exc)})
                self.broadcast("qr", dict(self._qr_state))
            except Exception as exc:
                self._qr_state.update({"status": "error", "message": f"扫码登录失败: {exc}"})
                self.broadcast("qr", dict(self._qr_state))
            finally:
                if not first_code_ready.done():
                    first_code_ready.set_result(None)
                if self._qr_auth is auth:
                    await auth.close()
                    self._qr_auth = None

        self._qr_task = asyncio.create_task(_runner())
        try:
            await asyncio.wait_for(first_code_ready, timeout=20.0)
        except asyncio.TimeoutError:
            pass
        return dict(self._qr_state)

    async def start_download(self, form: Dict[str, Any]) -> Dict[str, Any]:
        if self.running:
            raise RuntimeError("已有下载任务正在运行中")
        if self._qr_task and not self._qr_task.done():
            await self.cancel_qr()
        if self._pending_phone_auth is not None:
            await self._pending_phone_auth.close()
            self._pending_phone_auth = None

        cmd_args = await asyncio.to_thread(_build_cmd_args, form)
        # A second request may have started while the NAS path was checked.
        if self.running:
            raise RuntimeError("已有下载任务正在运行中")

        # Save form settings immediately
        cfg = _read_config()
        cfg["form_settings"] = dict(form)
        _write_config(cfg)

        self.running = True
        self.stopping = False
        self.stopped_by_user = False
        self.last_exit_code = None
        self.speed_mbps = 0.0
        self.downloaded_bytes = 0
        self.total_bytes = 0
        self.progress_current = 0
        self.progress_total = 0
        self.status_text = "正在启动下载任务…"
        self.media_summary = dict.fromkeys(_SUMMARY_KEYS, 0)
        self.active_files.clear()
        self.logs.clear()

        env = os.environ.copy()
        env["PYTHONIOENCODING"] = "utf-8"
        env[PROGRESS_ENV_VAR] = "1"

        cmd = [sys.executable, "-m", "telegram_download_chat", *cmd_args]
        self.append_log(f"Executing: {' '.join(cmd)}")

        self.process = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            env=env,
        )
        self.broadcast("state", self.runtime_snapshot())
        asyncio.create_task(self._watch_subprocess())
        return self.runtime_snapshot()

    def _handle_progress_event(self, event: Dict[str, Any]) -> None:
        etype = event.get("type")
        if etype == "speed":
            self.speed_mbps = float(event.get("speed_mbps") or 0.0)
            self.downloaded_bytes = int(event.get("downloaded_bytes") or 0)
            self.total_bytes = int(event.get("total_bytes") or 0)
            self._apply_active_snapshot(event.get("active_files"), None)
            self.broadcast(
                "speed",
                {
                    "speed_mbps": self.speed_mbps,
                    "downloaded_bytes": self.downloaded_bytes,
                    "total_bytes": self.total_bytes,
                    "active_files": list(self.active_files.values())[:24],
                },
            )
        elif etype == "media":
            self.progress_current = int(event.get("current") or 0)
            self.progress_total = int(event.get("total") or 0)
            if "downloaded_bytes" in event:
                self.downloaded_bytes = int(event.get("downloaded_bytes") or 0)
                self.total_bytes = int(event.get("total_bytes") or 0)
            self._apply_active_snapshot(event.get("active_files"), event.get("finished_file"))
            self.status_text = (
                f"媒体下载 {self.progress_current:,}/{self.progress_total:,}"
                if self.progress_total > 0
                else "媒体下载中…"
            )
            self.broadcast("progress", self.runtime_snapshot())
        elif etype == "messages":
            fetched = int(event.get("fetched") or 0)
            last_date = event.get("last_date") or ""
            self.status_text = (
                f"正在拉取消息: {fetched:,} 条（截至 {last_date}）"
                if last_date
                else f"正在拉取消息: {fetched:,} 条"
            )
            self.broadcast("progress", self.runtime_snapshot())
        elif etype == "media_summary":
            for key in _SUMMARY_KEYS:
                self.media_summary[key] += int(event.get(key) or 0)
            self.speed_mbps = 0.0
            self.broadcast("state", self.runtime_snapshot())

    def _apply_active_snapshot(
        self, active_list: Optional[List[Dict[str, Any]]], finished_file: Optional[Dict[str, Any]]
    ) -> None:
        if isinstance(active_list, list):
            new_map: Dict[str, Dict[str, Any]] = {}
            for item in active_list:
                fid = str(item.get("id") or "")
                if fid:
                    new_map[fid] = {
                        "id": fid,
                        "name": str(item.get("name") or ""),
                        "current": int(item.get("current") or 0),
                        "total": int(item.get("total") or 0),
                        "mode": str(item.get("mode") or "下载中"),
                    }
            # Preserve finished entries briefly? Replace cleanly with active + finished
            self.active_files = new_map
        if isinstance(finished_file, dict) and finished_file.get("id"):
            fid = str(finished_file["id"])
            ok = bool(finished_file.get("ok", True))
            tot = int(finished_file.get("total") or 0)
            self.active_files[fid] = {
                "id": fid,
                "name": str(finished_file.get("name") or ""),
                "current": tot,
                "total": tot,
                "mode": "✅ 已完成" if ok else "⚠️ 失败",
            }

    async def _watch_subprocess(self) -> None:
        proc = self.process
        if proc is None or proc.stdout is None:
            return
        try:
            while True:
                raw = await proc.stdout.readline()
                if not raw:
                    break
                line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
                if not line:
                    continue
                ev = parse_progress_line(line)
                if ev is not None:
                    self._handle_progress_event(ev)
                    continue
                self.append_log(line)
            code = await proc.wait()
        except Exception as exc:
            self.append_log(f"任务监控异常: {exc}")
            code = 1

        self.last_exit_code = int(code)
        self.running = False
        self.stopping = False
        self.speed_mbps = 0.0
        self.active_files.clear()
        if self.stopped_by_user:
            self.status_text = "已手动停止（已保留 .part 断点，可随时续传）"
            self.append_log("已保留未完成的 .part 断点文件，下次点击开始下载将接着续传。")
        elif code == 3:
            self.status_text = "完成（部分媒体下载失败）"
        elif code != 0:
            self.status_text = f"下载失败 (退出码 {code})"
            self.append_log(f"下载失败 (退出码 {code})")
        else:
            self.status_text = "全部下载完成！"
            self.append_log("全部下载完成！")

        self.process = None
        self.broadcast("finished", self.runtime_snapshot())

    async def stop_download(self) -> Dict[str, Any]:
        if not self.running or self.process is None:
            return self.runtime_snapshot()
        self.stopping = True
        self.stopped_by_user = True
        self.status_text = "正在立即停止并保留断点…"
        self.broadcast("state", self.runtime_snapshot())
        try:
            self.process.terminate()
            try:
                await asyncio.wait_for(self.process.wait(), timeout=0.6)
            except asyncio.TimeoutError:
                self.process.kill()
        except ProcessLookupError:
            pass
        return self.runtime_snapshot()

    async def close(self) -> None:
        await self.cancel_qr()
        if self._pending_phone_auth is not None:
            await self._pending_phone_auth.close()
            self._pending_phone_auth = None
        if self.running:
            await self.stop_download()


def create_app(web_password: str = ""):
    from aiohttp import web

    ctrl = WebController(web_password=web_password)

    @web.middleware
    async def auth_middleware(request: web.Request, handler):
        if not ctrl.web_password:
            return await handler(request)
        path = request.path
        if path in ("/", "/api/health", "/api/web-login") or not path.startswith("/api/"):
            return await handler(request)
        cookie_val = request.cookies.get(_COOKIE_NAME)
        if not ctrl.is_authorized_cookie(cookie_val):
            return web.json_response({"error": "请先输入网页访问密码", "auth_required": True}, status=401)
        return await handler(request)

    async def index(request: web.Request) -> web.Response:
        html_path = _STATIC_DIR / "index.html"
        return web.Response(
            text=html_path.read_text(encoding="utf-8"),
            content_type="text/html",
            charset="utf-8",
            headers={"Cache-Control": "no-store"},
        )

    async def health(_request: web.Request) -> web.Response:
        return web.json_response({"ok": True, "version": __version__})

    async def web_login(request: web.Request) -> web.Response:
        body = await request.json()
        pw = str(body.get("password") or "")
        if not ctrl.web_password or hmac.compare_digest(pw, ctrl.web_password):
            resp = web.json_response({"ok": True})
            if ctrl.web_password:
                resp.set_cookie(
                    _COOKIE_NAME,
                    ctrl._cookie_token,
                    httponly=True,
                    samesite="Lax",
                    max_age=7 * 86400,
                )
            return resp
        return web.json_response({"error": "访问密码错误"}, status=403)

    async def web_logout(_request: web.Request) -> web.Response:
        resp = web.json_response({"ok": True})
        resp.del_cookie(_COOKIE_NAME)
        return resp

    async def get_state(request: web.Request) -> web.Response:
        if ctrl.web_password and not ctrl.is_authorized_cookie(request.cookies.get(_COOKIE_NAME)):
            return web.json_response({"web_auth_required": True, "version": __version__})

        cfg = _read_config()
        settings = dict(cfg.get("settings") or {})
        raw_hash = str(settings.get("api_hash") or "")
        api_hash_masked = (
            "*" * max(0, len(raw_hash) - 4) + raw_hash[-4:]
            if raw_hash and raw_hash != "YOUR_API_HASH"
            else ""
        )
        raw_proxy = str(settings.get("proxy_url") or "")
        proxy_parts = decompose_proxy_url(raw_proxy)
        safe_proxy = {
            "type": proxy_parts["type"],
            "host": proxy_parts["host"],
            "port": proxy_parts["port"],
            "username": proxy_parts["username"],
            "password_set": proxy_parts["password_set"],
            "mtproxy_secret_set": proxy_parts["mtproxy_secret_set"],
        }
        safe_settings = {
            "api_id": "" if settings.get("api_id") == "YOUR_API_ID" else str(settings.get("api_id") or ""),
            "api_hash_set": bool(raw_hash and raw_hash != "YOUR_API_HASH"),
            "api_hash_masked": api_hash_masked,
            "proxy_url": mask_proxy_url(raw_proxy) if raw_proxy else "",
            "proxy": safe_proxy,
            "resolved_proxy": mask_proxy_url(resolve_proxy_url(raw_proxy)) if resolve_proxy_url(raw_proxy) else "",
            "downloads_dir": str(get_downloads_dir()),
            "media_concurrency": int(settings.get("media_concurrency") or 4),
            "media_parallel_connections": int(settings.get("media_parallel_connections") or 4),
            "media_parallel_threshold_mb": float(settings.get("media_parallel_threshold_mb") or 0.5),
            "media_download_order": str(settings.get("media_download_order") or "images_first"),
        }
        auth_status = await ctrl.check_auth_status(live=False)
        return web.json_response(
            {
                "web_auth_required": False,
                "version": __version__,
                "media_category_names": sorted(_CATEGORY_NAMES),
                "aes_backend": active_aes_backend(),
                "data_dir": str(get_app_dir()),
                "downloads_dir": str(get_downloads_dir()),
                "settings": safe_settings,
                "form_settings": cfg.get("form_settings") or {},
                "chats_map": cfg.get("chats_map") or {},
                "auth": auth_status,
                "qr": dict(ctrl._qr_state),
                "runtime": ctrl.runtime_snapshot(),
                "logs": list(ctrl.logs),
            }
        )

    async def events(request: web.Request) -> web.StreamResponse:
        resp = web.StreamResponse(
            status=200,
            reason="OK",
            headers={
                "Content-Type": "text/event-stream",
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
            },
        )
        await resp.prepare(request)
        q: asyncio.Queue = asyncio.Queue(maxsize=400)
        ctrl.sse_queues.add(q)
        try:
            init_payload = json.dumps(ctrl.runtime_snapshot(), ensure_ascii=False)
            await resp.write(f"event: state\ndata: {init_payload}\n\n".encode("utf-8"))
            while True:
                try:
                    ev_name, payload = await asyncio.wait_for(q.get(), timeout=20.0)
                    msg = f"event: {ev_name}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"
                    await resp.write(msg.encode("utf-8"))
                except asyncio.TimeoutError:
                    await resp.write(b": keepalive\n\n")
        except (asyncio.CancelledError, ConnectionResetError, ConnectionAbortedError):
            pass
        finally:
            ctrl.sse_queues.discard(q)
        return resp

    def _resolve_proxy_payload(body: Dict[str, Any], existing_url: str) -> str:
        """Build proxy_url from structured UI fields, keeping saved secrets when blank."""
        if "type" not in body and "proxy_url" in body:
            return str(body.get("proxy_url") or "").strip()
        existing = decompose_proxy_url(existing_url)
        ptype = str(body.get("type") or "none").strip().lower()
        if ptype in ("none", "direct", "off", ""):
            return ""
        host = str(body.get("host") or "").strip()
        port = body.get("port")
        username = str(body.get("username") or "").strip()
        pw_in = str(body.get("password") or "")
        if (
            not pw_in
            and not body.get("clear_password")
            and existing["password_set"]
            and ptype == existing["type"]
            and (username == existing["username"] or bool(username))
        ):
            password = existing["password"]
        else:
            password = pw_in
        sec_in = str(body.get("mtproxy_secret") or "").strip()
        if (
            not sec_in
            and not body.get("clear_mtproxy_secret")
            and existing["mtproxy_secret_set"]
            and ptype == "mtproxy"
        ):
            mtproxy_secret = existing["mtproxy_secret"]
        else:
            mtproxy_secret = sec_in
        return build_proxy_url(
            ptype,
            host,
            port,
            username=username,
            password=password,
            mtproxy_secret=mtproxy_secret,
        )

    def _safe_proxy_view(proxy_url: str) -> Dict[str, Any]:
        parts = decompose_proxy_url(proxy_url)
        return {
            "type": parts["type"],
            "host": parts["host"],
            "port": parts["port"],
            "username": parts["username"],
            "password_set": parts["password_set"],
            "mtproxy_secret_set": parts["mtproxy_secret_set"],
            "masked": mask_proxy_url(proxy_url) if proxy_url else "直连 (无代理)",
        }

    async def save_api_config(request: web.Request) -> web.Response:
        body = await request.json()
        cfg = _read_config()
        settings = cfg.setdefault("settings", {})
        api_id = str(body.get("api_id") or "").strip()
        api_hash = str(body.get("api_hash") or "").strip()
        downloads_dir = str(body.get("downloads_dir") or "").strip()

        if api_id:
            if not api_id.isdigit():
                return web.json_response({"error": "API ID 必须是纯数字"}, status=400)
            settings["api_id"] = int(api_id)
        if api_hash:
            settings["api_hash"] = api_hash
        if "proxy_url" in body or "type" in body:
            try:
                settings["proxy_url"] = _resolve_proxy_payload(
                    body, str(settings.get("proxy_url") or "")
                )
            except ValueError as exc:
                return web.json_response({"error": str(exc)}, status=400)
        if downloads_dir:
            settings["downloads_dir"] = downloads_dir
        else:
            settings.pop("downloads_dir", None)
        _write_config(cfg)
        ctrl._cached_user = None
        return web.json_response(
            {
                "ok": True,
                "downloads_dir": str(get_downloads_dir()),
                "proxy": _safe_proxy_view(str(settings.get("proxy_url") or "")),
            }
        )

    async def save_proxy_config(request: web.Request) -> web.Response:
        body = await request.json()
        cfg = _read_config()
        settings = cfg.setdefault("settings", {})
        try:
            proxy_url = _resolve_proxy_payload(body, str(settings.get("proxy_url") or ""))
        except ValueError as exc:
            return web.json_response({"error": str(exc)}, status=400)
        settings["proxy_url"] = proxy_url
        _write_config(cfg)
        return web.json_response({"ok": True, "proxy": _safe_proxy_view(proxy_url)})

    async def test_proxy(request: web.Request) -> web.Response:
        if ctrl.running:
            return web.json_response({"error": "下载运行中，请先停止后再测试连接"}, status=409)
        body = await request.json()
        cfg = _read_config()
        settings = cfg.get("settings") or {}
        try:
            proxy_url = _resolve_proxy_payload(body, str(settings.get("proxy_url") or "")) or None
        except ValueError as exc:
            return web.json_response({"error": str(exc)}, status=400)
        resolved = resolve_proxy_url(proxy_url)
        display = mask_proxy_url(resolved) if resolved else "直连 (无代理)"
        raw_id = str(settings.get("api_id") or "").strip()
        raw_hash = str(settings.get("api_hash") or "").strip()
        if not raw_id or raw_id == "YOUR_API_ID" or not raw_hash or raw_hash == "YOUR_API_HASH":
            return web.json_response({"error": "请先保存有效的 API ID / API Hash 再测试连通性"}, status=400)
        auth = TelegramAuth(
            api_id=int(raw_id),
            api_hash=raw_hash,
            session_path=_session_path(),
            proxy_url=proxy_url,
        )
        try:
            await asyncio.wait_for(auth.initialize(), timeout=15.0)
            return web.json_response({"ok": True, "message": f"连接 Telegram 服务器成功！（当前路径: {display}）"})
        except Exception as exc:
            return web.json_response({"error": f"连接失败 ({display}): {exc}"}, status=400)
        finally:
            await auth.close()

    async def save_form(request: web.Request) -> web.Response:
        body = await request.json()
        cfg = _read_config()
        cfg["form_settings"] = dict(body or {})
        _write_config(cfg)
        return web.json_response({"ok": True})

    async def save_hot(request: web.Request) -> web.Response:
        body = await request.json()
        cfg = _read_config()
        settings = cfg.setdefault("settings", {})
        settings["media_concurrency"] = max(1, min(16, int(body.get("media_concurrency") or 4)))
        settings["media_parallel_connections"] = max(
            1, min(16, int(body.get("media_parallel_connections") or 4))
        )
        settings["media_parallel_threshold_mb"] = max(
            0.0, min(50.0, round(float(body.get("media_parallel_threshold_mb") or 0.5), 2))
        )
        settings["media_download_order"] = str(
            body.get("media_download_order") or "images_first"
        )
        _write_config(cfg)
        return web.json_response({"ok": True, "settings": settings})

    async def auth_status(_request: web.Request) -> web.Response:
        return web.json_response(await ctrl.check_auth_status(live=True))

    async def qr_start(_request: web.Request) -> web.Response:
        try:
            return web.json_response(await ctrl.start_qr_login())
        except Exception as exc:
            return web.json_response({"error": str(exc)}, status=400)

    async def qr_status(_request: web.Request) -> web.Response:
        return web.json_response(dict(ctrl._qr_state))

    async def qr_password(request: web.Request) -> web.Response:
        body = await request.json()
        pw = str(body.get("password") or "")
        fut = ctrl._qr_pw_future
        if fut is None or fut.done():
            return web.json_response({"error": "当前没有等待中的两步验证请求"}, status=400)
        ctrl._qr_state["password_error"] = ""
        fut.set_result(pw)
        await asyncio.sleep(0.3)
        return web.json_response(dict(ctrl._qr_state))

    async def qr_cancel(_request: web.Request) -> web.Response:
        await ctrl.cancel_qr()
        return web.json_response({"ok": True})

    async def phone_code(request: web.Request) -> web.Response:
        if ctrl.running:
            return web.json_response({"error": "当前正在下载，请先停止后再登录"}, status=409)
        body = await request.json()
        phone = str(body.get("phone") or "").strip()
        if not phone:
            return web.json_response({"error": "请输入带国家区号的手机号（如 +86...）"}, status=400)
        if ctrl._pending_phone_auth is not None:
            await ctrl._pending_phone_auth.close()
            ctrl._pending_phone_auth = None
        try:
            auth = ctrl._build_telegram_auth()
            await auth.initialize()
            code_hash = await asyncio.wait_for(auth.request_code(phone), timeout=30.0)
            ctrl._pending_phone_auth = auth
            ctrl._pending_phone = phone
            ctrl._pending_phone_hash = code_hash
            cfg = _read_config()
            cfg.setdefault("settings", {})["phone"] = phone
            _write_config(cfg)
            return web.json_response({"ok": True, "message": f"验证码已发送至 {phone}（请注意查看已登录设备 Telegram 官方消息或短信）"})
        except Exception as exc:
            return web.json_response({"error": str(exc)}, status=400)

    async def phone_signin(request: web.Request) -> web.Response:
        if ctrl.running:
            return web.json_response({"error": "当前正在下载，请先停止后再登录"}, status=409)
        body = await request.json()
        phone = str(body.get("phone") or ctrl._pending_phone or "").strip()
        code = str(body.get("code") or "").strip()
        password = str(body.get("password") or "") or None
        if not phone or not code:
            return web.json_response({"error": "手机号和验证码不能为空"}, status=400)

        auth = ctrl._pending_phone_auth
        created_here = False
        if auth is None:
            auth = ctrl._build_telegram_auth()
            await auth.initialize()
            created_here = True
        try:
            await auth.sign_in(
                phone,
                code,
                password=password,
                phone_code_hash=ctrl._pending_phone_hash,
            )
            me = await auth.client.get_me() if auth.client else None
            user_info = None
            if me is not None:
                name = " ".join(
                    filter(None, [getattr(me, "first_name", ""), getattr(me, "last_name", "")])
                ).strip()
                user_info = {
                    "id": getattr(me, "id", None),
                    "name": name or getattr(me, "username", "") or str(getattr(me, "id", "")),
                    "username": getattr(me, "username", "") or "",
                    "phone": getattr(me, "phone", "") or "",
                    "premium": bool(getattr(me, "premium", False)),
                }
            ctrl._cached_user = user_info
            return web.json_response({"ok": True, "user": user_info})
        except TelegramAuthError as exc:
            return web.json_response({"error": str(exc)}, status=400)
        except Exception as exc:
            return web.json_response({"error": f"登录失败: {exc}"}, status=400)
        finally:
            if created_here or ctrl._cached_user is not None:
                await auth.close()
                if ctrl._pending_phone_auth is auth:
                    ctrl._pending_phone_auth = None

    async def auth_logout(_request: web.Request) -> web.Response:
        if ctrl.running:
            return web.json_response({"error": "当前正在下载，请先停止后再退出登录"}, status=409)
        await ctrl.cancel_qr()
        try:
            auth = ctrl._build_telegram_auth()
            await auth.initialize()
            await auth.logout_and_cleanup(_session_path())
        except Exception:
            if _session_path().exists():
                _session_path().unlink()
        ctrl._cached_user = None
        return web.json_response({"ok": True})

    async def upload_session(request: web.Request) -> web.Response:
        if ctrl.running:
            return web.json_response({"error": "当前正在下载，请先停止后再上传会话文件"}, status=409)
        reader = await request.multipart()
        field = await reader.next()
        if field is None:
            return web.json_response({"error": "未收到文件"}, status=400)
        data = await field.read(decode=False)
        if not data.startswith(b"SQLite format 3\x00"):
            return web.json_response({"error": "无效的 Telethon session.session 文件（非 SQLite 格式）"}, status=400)
        dest = _session_path()
        tmp = dest.with_name(f"{dest.name}.tmp")
        tmp.write_bytes(data)
        os.replace(tmp, dest)
        ctrl._cached_user = None
        return web.json_response(await ctrl.check_auth_status(live=True))

    async def list_dialogs(_request: web.Request) -> web.Response:
        if ctrl.running:
            return web.json_response({"error": "当前正在执行下载任务，会话占用中，请先停止后再拉取群组列表"}, status=409)
        auth: Optional[TelegramAuth] = None
        try:
            from telethon import utils as tl_utils
            from telethon.tl.types import Channel, Chat, User

            auth = ctrl._build_telegram_auth()
            await auth.initialize()
            if not auth.is_authenticated() or auth.client is None:
                return web.json_response({"error": "请先登录 Telegram 账号"}, status=401)

            items: List[Dict[str, Any]] = []
            cfg = _read_config()
            chats_map = cfg.setdefault("chats_map", {})
            chat_names = cfg.setdefault("form_settings", {}).setdefault("chat_names", {})

            async for dialog in auth.client.iter_dialogs():
                ent = dialog.entity
                title = (getattr(dialog, "name", None) or getattr(ent, "title", None) or "").strip()
                if isinstance(ent, Channel):
                    if getattr(ent, "broadcast", False):
                        kind = "频道"
                    elif getattr(ent, "forum", False):
                        kind = "话题群"
                    elif getattr(ent, "megagroup", False):
                        kind = "超级群"
                    else:
                        kind = "群/频道"
                    target_id = str(tl_utils.get_peer_id(ent))
                elif isinstance(ent, Chat):
                    kind = "普通群"
                    target_id = str(tl_utils.get_peer_id(ent))
                elif isinstance(ent, User):
                    kind = "收藏夹" if getattr(ent, "is_self", False) else "私聊"
                    target_id = "me" if getattr(ent, "is_self", False) else str(ent.id)
                    if not title:
                        title = " ".join(
                            filter(None, [getattr(ent, "first_name", ""), getattr(ent, "last_name", "")])
                        ).strip()
                else:
                    kind = "对话"
                    target_id = str(getattr(ent, "id", ""))
                username = getattr(ent, "username", "") or ""
                if not title:
                    title = f"@{username}" if username else target_id
                if title and target_id:
                    chats_map[target_id] = title
                    chat_names[target_id] = title
                items.append(
                    {
                        "id": target_id,
                        "title": title,
                        "type": kind,
                        "username": f"@{username}" if username else "",
                    }
                )
            _write_config(cfg)
            return web.json_response({"items": items})
        except Exception as exc:
            return web.json_response({"error": f"获取群组列表失败: {exc}"}, status=400)
        finally:
            if auth is not None:
                await auth.close()

    async def check_completion(request: web.Request) -> web.Response:
        body = await request.json()
        try:
            res = await asyncio.to_thread(_check_completion, body)
        except (OSError, ValueError, RuntimeError) as exc:
            return web.json_response({"error": str(exc)}, status=400)
        return web.json_response(res)

    async def download_start(request: web.Request) -> web.Response:
        body = await request.json()
        try:
            snap = await ctrl.start_download(body)
            return web.json_response(snap)
        except Exception as exc:
            return web.json_response({"error": str(exc)}, status=400)

    async def download_stop(_request: web.Request) -> web.Response:
        return web.json_response(await ctrl.stop_download())

    def _safe_under_downloads(rel_path: str) -> Path:
        root = get_downloads_dir().resolve()
        candidate = (root / rel_path).resolve()
        if not candidate.is_relative_to(root) or not candidate.is_file():
            raise FileNotFoundError("文件不存在或无权访问")
        return candidate

    def _rel_display_path(target: Path) -> str:
        root = get_downloads_dir().resolve()
        rel = target.resolve().relative_to(root).as_posix()
        return rel if rel else "."

    async def browse_folders(request: web.Request) -> web.Response:
        req_path = request.query.get("path", "")
        try:
            cur = _safe_dir_under_downloads(req_path)
        except FileNotFoundError as exc:
            return web.json_response({"error": str(exc)}, status=404)
        root = get_downloads_dir().resolve()
        rel_cur = _rel_display_path(cur)
        parent_rel: Optional[str] = None
        if cur.resolve() != root:
            parent_rel = _rel_display_path(cur.parent)

        dirs: List[Dict[str, str]] = []
        files: List[Dict[str, Any]] = []
        total_files_in_dir = 0
        try:
            with os.scandir(cur) as entries:
                for entry in entries:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            p = Path(entry.path)
                            dirs.append(
                                {
                                    "name": entry.name,
                                    "rel_path": _rel_display_path(p),
                                    "abs_path": str(p),
                                }
                            )
                        elif entry.is_file(follow_symlinks=False):
                            low = entry.name.lower()
                            if low.endswith((".part", ".part.meta", ".tmp")):
                                continue
                            total_files_in_dir += 1
                            if len(files) < 150:
                                st = entry.stat(follow_symlinks=False)
                                p = Path(entry.path)
                                files.append(
                                    {
                                        "name": entry.name,
                                        "rel_path": _rel_display_path(p),
                                        "size": st.st_size,
                                    }
                                )
                    except OSError:
                        continue
        except OSError as exc:
            return web.json_response({"error": f"读取目录失败: {exc}"}, status=500)

        dirs.sort(key=lambda d: d["name"].lower())
        files.sort(key=lambda f: f["name"].lower())
        return web.json_response(
            {
                "root": str(root),
                "current": rel_cur,
                "current_abs": str(cur),
                "parent": parent_rel,
                "dirs": dirs[:300],
                "files": files,
                "total_files_in_dir": total_files_in_dir,
            }
        )

    async def scan_skip_dir(request: web.Request) -> web.Response:
        body = await request.json()
        raw_path = str(body.get("path") or "").strip()
        if not raw_path:
            return web.json_response({"error": "请先选择要检测的文件夹或文件"}, status=400)
        group = bool(body.get("existing_mode"))
        try:
            target = await asyncio.to_thread(_safe_dir_under_downloads, raw_path, group=group)
        except FileNotFoundError as exc:
            return web.json_response({"error": str(exc)}, status=404)
        except (OSError, ValueError, RuntimeError) as exc:
            return web.json_response({"error": str(exc)}, status=400)
        summary = await asyncio.to_thread(scan_folder_summary, target, max_depth=2 if group else 10)
        summary["rel_path"] = _rel_display_path(target)
        summary["abs_path"] = str(target)
        return web.json_response(summary)

    async def list_files(_request: web.Request) -> web.Response:
        root = get_downloads_dir()
        items: List[Dict[str, Any]] = []
        if root.is_dir():
            candidates: List[Path] = []
            for ext in ("*.json", "*.txt", "*.html", "*.pdf"):
                for fp in root.rglob(ext):
                    if (
                        fp.is_file()
                        and fp.name != ".download_status.json"
                        and not fp.name.endswith((".part.meta", ".tmp"))
                    ):
                        candidates.append(fp)
            candidates.sort(key=lambda p: p.stat().st_mtime, reverse=True)
            for fp in candidates[:300]:
                st = fp.stat()
                rel = fp.relative_to(root).as_posix()
                items.append(
                    {
                        "name": fp.name,
                        "rel_path": rel,
                        "size": st.st_size,
                        "mtime": int(st.st_mtime),
                    }
                )
        return web.json_response({"files": items, "downloads_dir": str(root)})

    async def preview_file(request: web.Request) -> web.Response:
        rel = request.query.get("path", "")
        try:
            fp = _safe_under_downloads(rel)
        except FileNotFoundError as exc:
            return web.json_response({"error": str(exc)}, status=404)
        if fp.suffix.lower() not in (".txt", ".json", ".jsonl"):
            return web.json_response({"preview": "该文件类型请点击「下载」或「网页查看」打开。", "size": fp.stat().st_size})
        lines: List[str] = []
        truncated = False
        with fp.open("r", encoding="utf-8", errors="replace") as f:
            for idx, line in enumerate(f):
                if idx >= 200:
                    truncated = True
                    break
                lines.append(line.rstrip("\r\n"))
        return web.json_response({"preview": "\n".join(lines), "truncated": truncated, "size": fp.stat().st_size})

    async def download_file_route(request: web.Request) -> web.StreamResponse:
        rel = request.query.get("path", "")
        inline = request.query.get("inline") == "1"
        try:
            fp = _safe_under_downloads(rel)
        except FileNotFoundError as exc:
            return web.json_response({"error": str(exc)}, status=404)
        headers = {}
        if not inline:
            headers["Content-Disposition"] = f'attachment; filename="{fp.name}"'
        return web.FileResponse(fp, headers=headers)

    async def on_cleanup(_app: web.Application) -> None:
        await ctrl.close()

    app = web.Application(middlewares=[auth_middleware], client_max_size=64 * 1024 * 1024)
    app.on_cleanup.append(on_cleanup)
    app.router.add_get("/", index)
    app.router.add_get("/api/health", health)
    app.router.add_post("/api/web-login", web_login)
    app.router.add_post("/api/web-logout", web_logout)
    app.router.add_get("/api/state", get_state)
    app.router.add_get("/api/events", events)
    app.router.add_post("/api/config/api", save_api_config)
    app.router.add_post("/api/config/proxy", save_proxy_config)
    app.router.add_post("/api/config/proxy-test", test_proxy)
    app.router.add_post("/api/config/form", save_form)
    app.router.add_post("/api/config/hot", save_hot)
    app.router.add_get("/api/auth/status", auth_status)
    app.router.add_post("/api/auth/qr/start", qr_start)
    app.router.add_get("/api/auth/qr/status", qr_status)
    app.router.add_post("/api/auth/qr/password", qr_password)
    app.router.add_post("/api/auth/qr/cancel", qr_cancel)
    app.router.add_post("/api/auth/phone/code", phone_code)
    app.router.add_post("/api/auth/phone/signin", phone_signin)
    app.router.add_post("/api/auth/logout", auth_logout)
    app.router.add_post("/api/auth/upload-session", upload_session)
    app.router.add_get("/api/dialogs", list_dialogs)
    app.router.add_post("/api/completion", check_completion)
    app.router.add_post("/api/download/start", download_start)
    app.router.add_post("/api/download/stop", download_stop)
    app.router.add_get("/api/files", list_files)
    app.router.add_get("/api/files/preview", preview_file)
    app.router.add_get("/api/files/download", download_file_route)
    app.router.add_get("/api/folders", browse_folders)
    app.router.add_post("/api/skip-dir/scan", scan_skip_dir)
    return app


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Telegram Download Chat WebUI")
    parser.add_argument("--host", default=os.environ.get("TDC_WEB_HOST", "0.0.0.0"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("TDC_WEB_PORT", "8080")))
    parser.add_argument(
        "--password",
        default=os.environ.get("TDC_WEB_PASSWORD", ""),
        help="Optional WebUI access password",
    )
    args = parser.parse_args(argv)

    try:
        from aiohttp import web
    except ImportError:
        print(
            "WebUI 依赖 aiohttp，请先安装: pip install aiohttp",
            file=sys.stderr,
        )
        return 1

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s - %(levelname)s - %(message)s",
    )
    app = create_app(web_password=args.password)
    print(f"Telegram Download Chat WebUI listening on http://{args.host}:{args.port}")
    web.run_app(app, host=args.host, port=args.port, print=None)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
