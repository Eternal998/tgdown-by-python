"""Telegram authentication utilities."""

import asyncio
import logging
import os
from pathlib import Path
from typing import Optional
from urllib.parse import quote, unquote, urlparse
from urllib.request import getproxies

from telethon import TelegramClient

from .crypto_accel import enable_native_aes

enable_native_aes()
from telethon.errors import (
    FloodWaitError,
    PhoneCodeEmptyError,
    PhoneCodeExpiredError,
    PhoneCodeInvalidError,
    PhoneNumberBannedError,
    PhoneNumberInvalidError,
    PhoneNumberUnoccupiedError,
    RPCError,
    SessionPasswordNeededError,
)

logger = logging.getLogger(__name__)

# Where Telegram says the login code went, keyed by SentCode.type class name.
_CODE_DELIVERY = {
    "SentCodeTypeApp": 'Telegram app, chat "Telegram" on a logged-in device',
    "SentCodeTypeSms": "SMS",
    "SentCodeTypeSmsWord": "SMS",
    "SentCodeTypeSmsPhrase": "SMS",
    "SentCodeTypeCall": "phone call",
    "SentCodeTypeFlashCall": "flash call",
    "SentCodeTypeMissedCall": "missed call",
    "SentCodeTypeEmailCode": "email",
    "SentCodeTypeSetUpEmailRequired": "not sent, login email must be set up first",
    "SentCodeTypeFragmentSms": "Fragment",
    "SentCodeTypeFirebaseSms": "Firebase SMS",
}


def _normalize_proxy_scheme(url: str) -> str:
    """Normalize proxy URL scheme (handles bare host:port, socks://, socks5h://)."""
    url = url.strip()
    if not url:
        return ""
    if "://" not in url:
        return f"http://{url}"
    scheme, rest = url.split("://", 1)
    scheme_lower = scheme.lower()
    if scheme_lower in ("socks", "socks5h"):
        return f"socks5://{rest}"
    if scheme_lower == "socks4a":
        return f"socks4://{rest}"
    return f"{scheme_lower}://{rest}"


def get_system_proxy_url() -> Optional[str]:
    """Detect active system or environment proxy URL (Windows/macOS/Linux)."""
    for env_key in ("ALL_PROXY", "all_proxy", "HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy"):
        val = os.environ.get(env_key, "").strip()
        if val:
            return _normalize_proxy_scheme(val)

    try:
        proxies = getproxies() or {}
    except Exception:
        proxies = {}

    for key in ("socks5", "socks", "https", "http"):
        val = (proxies.get(key) or "").strip()
        if val:
            normalized = _normalize_proxy_scheme(val)
            # urllib on Windows may map 'socks=host:port' to 'socks://host:port'
            if key in ("socks5", "socks") and not normalized.startswith("socks"):
                normalized = f"socks5://{val.split('://', 1)[-1]}"
            return normalized
    return None


def resolve_proxy_url(proxy_url: Optional[str]) -> Optional[str]:
    """Resolve user-configured proxy URL or fall back to OS system proxy."""
    raw = (proxy_url or "").strip()
    if raw.lower() in ("none", "direct", "off", "false", "0"):
        return None
    if raw:
        return _normalize_proxy_scheme(raw)
    return get_system_proxy_url()


def _format_host_for_url(host: str) -> str:
    h = (host or "").strip()
    if ":" in h and not (h.startswith("[") and h.endswith("]")):
        return f"[{h}]"
    return h


def mask_proxy_url(proxy_url: Optional[str]) -> str:
    """Mask password or MTProxy secret in a proxy URL for safe logs and API responses."""
    raw = (proxy_url or "").strip()
    if not raw or raw.lower() in ("none", "direct", "off", "false", "0"):
        return "直连 (无代理)"
    norm = _normalize_proxy_scheme(raw)
    try:
        parsed = urlparse(norm)
    except Exception:
        return "***"
    scheme = (parsed.scheme or "").lower()
    host = _format_host_for_url(parsed.hostname or "")
    port = f":{parsed.port}" if parsed.port else ""
    if scheme == "mtproxy":
        return f"mtproxy://***@{host}{port}" if host else "mtproxy://***"
    if parsed.password is not None:
        user = quote(unquote(parsed.username or ""), safe="")
        return f"{scheme}://{user}:***@{host}{port}"
    if parsed.username:
        user = quote(unquote(parsed.username), safe="")
        return f"{scheme}://{user}@{host}{port}"
    return f"{scheme}://{host}{port}" if host else norm


def build_proxy_url(
    proxy_type: str,
    host: str,
    port: object = "",
    username: str = "",
    password: str = "",
    mtproxy_secret: str = "",
) -> str:
    """Build a normalized proxy URL from structured UI fields."""
    ptype = (proxy_type or "none").strip().lower()
    if ptype in ("none", "direct", "off", ""):
        return ""
    if ptype == "https":
        ptype = "http"
    if ptype not in ("socks5", "socks4", "http", "mtproxy"):
        raise ValueError(f"不支持的代理类型: {proxy_type}")

    host_clean = (host or "").strip()
    if not host_clean:
        raise ValueError("请输入代理主机地址（如 192.168.1.9）")
    # Strip accidental scheme prefix if pasted into the host box
    if "://" in host_clean:
        host_clean = host_clean.split("://", 1)[1].split("/", 1)[0]

    port_str = str(port if port is not None else "").strip()
    if not port_str:
        port_num = 443 if ptype == "mtproxy" else (1080 if ptype.startswith("socks") else 8080)
    else:
        if not port_str.isdigit():
            raise ValueError("代理端口必须是 1~65535 的数字")
        port_num = int(port_str)
        if not (1 <= port_num <= 65535):
            raise ValueError("代理端口必须在 1~65535 之间")

    host_fmt = _format_host_for_url(host_clean)
    if ptype == "mtproxy":
        secret = (mtproxy_secret or "").strip()
        if not secret:
            raise ValueError("使用 MTProxy 时必须填写 MTProxy 密钥")
        return f"mtproxy://{quote(secret, safe='')}@{host_fmt}:{port_num}"

    user = (username or "").strip()
    pw = password or ""
    if user and pw:
        auth = f"{quote(user, safe='')}:{quote(pw, safe='')}@"
    elif user:
        auth = f"{quote(user, safe='')}@"
    elif pw:
        auth = f":{quote(pw, safe='')}@"
    else:
        auth = ""
    return f"{ptype}://{auth}{host_fmt}:{port_num}"


def decompose_proxy_url(proxy_url: Optional[str]) -> dict:
    """Split a proxy URL into structured fields suitable for UI rendering."""
    raw = (proxy_url or "").strip()
    empty = {
        "type": "none",
        "host": "",
        "port": "",
        "username": "",
        "password": "",
        "password_set": False,
        "mtproxy_secret": "",
        "mtproxy_secret_set": False,
    }
    if not raw or raw.lower() in ("none", "direct", "off", "false", "0"):
        return empty
    norm = _normalize_proxy_scheme(raw)
    try:
        parsed = urlparse(norm)
    except Exception:
        return empty
    scheme = (parsed.scheme or "").lower()
    if scheme == "https":
        scheme = "http"
    if scheme not in ("socks5", "socks4", "http", "mtproxy"):
        return empty
    host = parsed.hostname or ""
    port = str(parsed.port) if parsed.port else ""
    if scheme == "mtproxy":
        secret = unquote(parsed.username or "")
        return {
            "type": "mtproxy",
            "host": host,
            "port": port,
            "username": "",
            "password": "",
            "password_set": False,
            "mtproxy_secret": secret,
            "mtproxy_secret_set": bool(secret),
        }
    username = unquote(parsed.username or "")
    password = unquote(parsed.password or "") if parsed.password is not None else ""
    return {
        "type": scheme,
        "host": host,
        "port": port,
        "username": username,
        "password": password,
        "password_set": bool(password),
        "mtproxy_secret": "",
        "mtproxy_secret_set": False,
    }


def parse_mtproxy_url(proxy_url: Optional[str]) -> Optional[tuple]:
    """Return ``(host, port, secret)`` when ``proxy_url`` is an ``mtproxy://`` URL."""
    resolved = resolve_proxy_url(proxy_url)
    if not resolved:
        return None
    parsed = urlparse(resolved)
    if (parsed.scheme or "").lower() != "mtproxy":
        return None
    if not parsed.hostname:
        raise ValueError("MTProxy 地址缺少主机名")
    secret = unquote(parsed.username or "").strip()
    if not secret:
        raise ValueError("MTProxy 缺少密钥")
    return parsed.hostname, parsed.port or 443, secret


def mask_phone(phone) -> str:
    """Hide all but the last two digits, so debug logs are safe to share."""
    digits = "".join(ch for ch in str(phone or "") if ch.isdigit())
    if not digits:
        return ""
    return "+" + "*" * max(len(digits) - 2, 0) + digits[-2:]


def describe_sent_code(result) -> str:
    """Summarize an ``auth.SentCode`` answer: delivery type, fallback, timeout."""
    type_name = type(getattr(result, "type", None)).__name__
    delivery = _CODE_DELIVERY.get(type_name, "unknown")
    next_type = getattr(result, "next_type", None)
    next_name = type(next_type).__name__ if next_type is not None else None
    return (
        f"{type(result).__name__} {type_name} ({delivery}), "
        f"next_type={next_name}, timeout={getattr(result, 'timeout', None)}"
    )


def _trace_send_code_request(client) -> None:
    """Log login code requests at DEBUG for both Telethon's start() and the GUI.

    Telethon's interactive ``start()`` calls ``self.send_code_request``, so an
    instance attribute is enough to observe the answer without re-implementing
    the login flow.
    """
    original = client.send_code_request

    async def send_code_request(phone, *args, **kwargs):
        logger.debug(f"Requesting login code for {mask_phone(phone)}")
        try:
            result = await original(phone, *args, **kwargs)
        except Exception as e:
            logger.debug(f"Login code request failed: {type(e).__name__}: {e}")
            raise
        dc_id = getattr(getattr(client, "session", None), "dc_id", None)
        logger.debug(f"Login code sent: {describe_sent_code(result)}, dc={dc_id}")
        return result

    client.send_code_request = send_code_request


class TelegramAuthError(Exception):
    """Base exception for Telegram authentication errors."""

    pass


NO_SESSION_MESSAGE = (
    "No Telegram session. Run `telegram-download-chat login` "
    "(or `telegram-download-chat login --qr`), "
    "or log in on the Settings tab of the GUI."
)


CREDENTIALS_MESSAGE = (
    "Telegram API credentials are missing or invalid. Get api_id and api_hash "
    "at https://my.telegram.org/apps and put them in the config file "
    "(`telegram-download-chat --show-config` prints its path), or fill them in "
    "on the Settings tab of the GUI."
)


class ConfigurationError(ValueError):
    """The configured credentials cannot be used, with a message that says why.

    A ``ValueError`` for compatibility with callers that already expect one
    from a bad config, but a distinct type so the CLI can report it as a single
    line instead of a traceback.
    """


class NoSessionError(RuntimeError):
    """Raised when an operation needs a session and no login is possible.

    Downloads never prompt: the GUI runs them as a subprocess without stdin,
    where Telethon's interactive ``start()`` dies with "lost sys.stdin".
    """


class TelegramAuth:
    """Handles Telegram authentication and session management."""

    def __init__(
        self,
        api_id: int,
        api_hash: str,
        session_path: Path,
        proxy_url: Optional[str] = None,
    ):
        """Initialize the Telegram authenticator.

        Args:
            api_id: Telegram API ID
            api_hash: Telegram API hash
            session_path: Path to store the session file
            proxy_url: Optional proxy URL (e.g. socks5://user:pass@host:port)
        """
        self.api_id = api_id
        self.api_hash = api_hash
        self.session_path = str(session_path)
        self.proxy_url = proxy_url
        self.client: Optional[TelegramClient] = None
        self._is_authenticated = False
        self.phone_code_hash: Optional[str] = None

    @staticmethod
    def parse_proxy_url(proxy_url: Optional[str]) -> Optional[dict]:
        """Parse a proxy URL into Telethon proxy parameters.

        Supports socks5, socks4, and http proxy schemes.

        Args:
            proxy_url: Proxy URL string (e.g. socks5://user:pass@host:1080)

        Returns:
            Dict with proxy_type, addr, port, and optionally username/password,
            or None if proxy_url is empty/None.
        """
        resolved = resolve_proxy_url(proxy_url)
        if not resolved:
            return None

        # Numeric constants compatible with both PySocks and python-socks,
        # and accepted directly by Telethon's _parse_proxy.
        SOCKS5, SOCKS4, HTTP = 2, 1, 3

        parsed = urlparse(resolved)
        scheme = parsed.scheme.lower()

        scheme_map = {
            "socks5": SOCKS5,
            "socks4": SOCKS4,
            "http": HTTP,
            "https": HTTP,
        }

        proxy_type = scheme_map.get(scheme)
        if proxy_type is None:
            raise ValueError(
                f"不支持的代理协议: {scheme}（仅支持 http / https / socks5 / socks4）"
            )

        if not parsed.hostname:
            sanitized = resolved.split("@")[-1] if "@" in resolved else resolved
            raise ValueError(f"代理地址缺少主机名: {sanitized}")

        port = parsed.port or (1080 if scheme.startswith("socks") else 8080)

        result = {
            "proxy_type": proxy_type,
            "addr": parsed.hostname,
            "port": port,
            "rdns": True,
        }

        if parsed.username:
            result["username"] = unquote(parsed.username)
        if parsed.password:
            result["password"] = unquote(parsed.password)

        return result

    async def initialize(self) -> None:
        """Initialize the Telegram client."""
        if self.client is None:
            kwargs = {
                "device_model": "Telegram Download Chat",
                "app_version": "0.6.0",
                "system_version": "1.0.0",
                "lang_code": "en",
                "system_lang_code": "en",
            }

            resolved_url = resolve_proxy_url(self.proxy_url)
            mtproxy = parse_mtproxy_url(self.proxy_url)
            if mtproxy:
                from telethon.network.connection import (
                    ConnectionTcpMTProxyRandomizedIntermediate,
                )

                host, port, secret = mtproxy
                logger.info(f"使用 MTProxy 连接 Telegram: {mask_proxy_url(resolved_url)}")
                kwargs["connection"] = ConnectionTcpMTProxyRandomizedIntermediate
                kwargs["proxy"] = (host, port, secret)
            else:
                proxy = self.parse_proxy_url(self.proxy_url)
                if proxy:
                    try:
                        import python_socks  # noqa: F401
                    except ImportError:
                        raise ImportError(
                            "Proxy support requires python-socks[asyncio]. "
                            "Install with: pip install 'python-socks[asyncio]'"
                        )
                    logger.info(f"使用代理连接 Telegram: {mask_proxy_url(resolved_url)}")
                    kwargs["proxy"] = proxy

            self.client = TelegramClient(
                self.session_path,
                self.api_id,
                self.api_hash,
                **kwargs,
            )
            _trace_send_code_request(self.client)
            await self.client.connect()
            self._is_authenticated = await self.client.is_user_authorized()

    async def request_code(self, phone: str) -> Optional[str]:
        """Request a login code from Telegram.

        Args:
            phone: Phone number in international format (e.g., +1234567890)

        Raises:
            TelegramAuthError: If there's an error requesting the code
        """
        try:
            logger.debug(f"Requesting code for phone: {phone}")

            # Ensure client is properly initialized
            if not self.client:
                logger.debug("Initializing Telegram client...")
                await self.initialize()

            if not self.client.is_connected():
                logger.debug("Client not connected, connecting...")
                await self.client.connect()

            logger.debug("Sending code request...")
            result = await self.client.send_code_request(phone)
            self.phone_code_hash = getattr(result, "phone_code_hash", None)
            logger.debug(f"Code request sent successfully: {result}")
            return self.phone_code_hash

        except (
            PhoneNumberInvalidError,
            PhoneNumberUnoccupiedError,
            PhoneNumberBannedError,
        ) as e:
            error_msg = f"Invalid phone number: {e}"
            logger.error(error_msg)
            raise TelegramAuthError(error_msg) from e

        except FloodWaitError as e:
            error_msg = f"Too many login attempts. Please wait {e.seconds} seconds before trying again."
            logger.error(error_msg)
            raise TelegramAuthError(error_msg) from e

        except RPCError as e:
            error_msg = f"Telegram API error: {e}"
            logger.error(error_msg)
            raise TelegramAuthError(error_msg) from e

        except Exception as e:
            error_msg = f"Unexpected error requesting code: {e}"
            logger.error(error_msg, exc_info=True)
            raise TelegramAuthError(error_msg) from e

    async def sign_in(
        self, phone: str, code: str, password: str = None, phone_code_hash: str = None
    ) -> bool:
        """Sign in with a phone number and code.

        Args:
            phone: Phone number in international format
            code: Verification code received via SMS or other means
            password: 2FA password if enabled
            phone_code_hash: The phone code hash received during code request

        Returns:
            bool: True if sign-in was successful

        Raises:
            TelegramAuthError: If there's an error during sign-in
        """
        if not self.client:
            await self.initialize()

        # Ensure we have a valid code
        if not code:
            raise TelegramAuthError("Verification code is required")

        try:
            # First try to sign in with the provided code and hash
            try:
                sign_in_kwargs = {"phone": phone, "code": code}

                # Add phone_code_hash if available
                if phone_code_hash:
                    sign_in_kwargs["phone_code_hash"] = phone_code_hash
                    logging.debug(
                        f"Attempting sign in with phone_code_hash: {phone_code_hash}"
                    )
                else:
                    logging.debug("Attempting sign in without phone_code_hash")

                # Try to sign in with the code
                await self.client.sign_in(**sign_in_kwargs)
                self._is_authenticated = True
                return True

            except SessionPasswordNeededError:
                if not password:
                    raise TelegramAuthError(
                        "2FA is enabled. Please enter your password."
                    )

                # If 2FA is enabled, handle the password
                logging.debug("2FA password required, attempting sign in with password")
                try:
                    await self.client.sign_in(password=password)
                    self._is_authenticated = True
                    return True
                except Exception as e:
                    raise TelegramAuthError(f"Invalid 2FA password: {e}") from e

        except (PhoneCodeInvalidError, PhoneCodeExpiredError, PhoneCodeEmptyError) as e:
            raise TelegramAuthError(f"Invalid or expired code: {e}") from e
        except RPCError as e:
            raise TelegramAuthError(f"Telegram API error: {e}") from e
        except Exception as e:
            logging.error(f"Unexpected error during sign in: {e}", exc_info=True)
            raise TelegramAuthError(f"Failed to sign in: {str(e)}") from e

    async def log_out(self) -> bool:
        """Log out from the current session.

        Returns:
            bool: True if logout was successful
        """
        if not self.client:
            return False

        if not self.client.is_connected():
            # Nothing to do if the client is already disconnected
            return False

        try:
            await self.client.log_out()
            self._is_authenticated = False
            return True
        except Exception as e:
            logger.error(f"Error logging out: {e}")
            return False

    async def logout_and_cleanup(self, session_path: Path) -> None:
        """Log out, close the client and remove the session file."""
        try:
            logger.debug("Starting Telegram client cleanup...")
            client = getattr(self, "client", None)
            if client:
                try:
                    if hasattr(client, "_sender") and client._sender:
                        if hasattr(client._sender, "_send_loop_task"):
                            client._sender._send_loop_task.cancel()
                        if hasattr(client._sender, "_recv_loop_task"):
                            client._sender._recv_loop_task.cancel()
                except Exception as e:  # pragma: no cover - best effort cleanup
                    logger.warning(f"Error stopping client tasks (non-critical): {e}")
                try:
                    logged_out = await self.log_out()
                    if logged_out:
                        logger.info("Successfully logged out from Telegram.")
                    else:
                        logger.debug("Client already disconnected; skipping logout.")
                except Exception as e:  # pragma: no cover - best effort cleanup
                    logger.warning(f"Error during graceful logout (non-critical): {e}")
                try:
                    await self.close()
                    logger.info("Telegram auth instance closed successfully.")
                except Exception as e:  # pragma: no cover - best effort cleanup
                    logger.warning(
                        f"Error closing Telegram auth instance (non-critical): {e}"
                    )
        except Exception as e:
            logger.error(f"Error during Telegram client cleanup: {e}", exc_info=True)
        await asyncio.sleep(1.0)
        if session_path.exists():
            max_attempts = 5
            for attempt in range(max_attempts):
                try:
                    session_path.unlink()
                    logger.info(f"Successfully deleted session file: {session_path}")
                    break
                except (PermissionError, OSError) as e:
                    if attempt == max_attempts - 1:
                        logger.error(
                            f"Failed to delete session file after {max_attempts} attempts: {e}"
                        )
                        break
                    wait_time = 0.5 * (attempt + 1)
                    logger.debug(
                        f"Retrying session file deletion in {wait_time} seconds (attempt {attempt + 1}/{max_attempts})..."
                    )
                    await asyncio.sleep(wait_time)

    def is_authenticated(self) -> bool:
        """Check if the user is authenticated.

        Returns:
            bool: True if authenticated, False otherwise
        """
        return self._is_authenticated

    async def close(self) -> None:
        """Close the Telegram client connection."""
        if self.client:
            if self.client.is_connected():
                await self.client.disconnect()
            self.client = None
            self._is_authenticated = False

    def __del__(self):
        """Ensure the client is properly closed when the object is destroyed."""
        if not getattr(self, "client", None):
            return

        import asyncio

        try:
            loop = self.client.loop
        except RuntimeError:
            loop = None

        if loop and loop.is_running():
            loop.create_task(self.close())
        else:
            try:
                asyncio.run(self.close())
            except RuntimeError:
                # Event loop is closed or already running; best-effort cleanup
                pass
