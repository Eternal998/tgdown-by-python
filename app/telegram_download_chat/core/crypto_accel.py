"""Native AES-IGE acceleration for Telethon using OpenSSL libcrypto.

Telethon's bundled ``telethon.crypto.libssl`` calls ``ctypes.util.find_library('ssl')``,
which returns ``None`` on Windows even when ``libcrypto-3.dll`` is shipped right next
to ``python.exe``. Without it, Telethon silently falls back to pure-Python ``pyaes``,
which caps single-core MTProto decryption around ~1-2 MB/s and stalls the asyncio
event loop during high-throughput downloads.

Calling :func:`enable_native_aes` locates the bundled ``libcrypto`` DLL, validates a
round-trip AES-IGE self-test against pure-Python output, and registers zero-unpack
ctypes wrappers on ``telethon.crypto.libssl``.
"""

from __future__ import annotations

import ctypes
import ctypes.util
import logging
import os
import sys
from pathlib import Path
from typing import Optional

log = logging.getLogger(__name__)

_INITIALIZED = False
_ACTIVE_LIB_NAME: Optional[str] = None


def _candidate_crypto_paths() -> list[str]:
    """Return candidate OpenSSL libcrypto paths ordered by preference."""
    candidates: list[str] = []
    exe_dir = Path(sys.executable).resolve().parent
    if os.name == "nt":
        names = (
            "libcrypto-3-x64.dll",
            "libcrypto-3.dll",
            "libcrypto-1_1-x64.dll",
            "libcrypto-1_1.dll",
        )
        for base in (exe_dir, exe_dir / "DLLs", Path(sys.prefix)):
            for name in names:
                p = base / name
                if p.is_file():
                    candidates.append(str(p))

    for lib_name in ("libcrypto-3", "crypto", "ssl"):
        found = ctypes.util.find_library(lib_name)
        if found:
            candidates.append(found)

    if os.name != "nt":
        for posix_name in (
            "libcrypto.so.3",
            "libcrypto.so.1.1",
            "libssl.so.3",
            "/usr/lib/x86_64-linux-gnu/libcrypto.so.3",
            "/usr/lib/aarch64-linux-gnu/libcrypto.so.3",
        ):
            candidates.append(posix_name)

    # Deduplicate preserving order
    seen: set[str] = set()
    unique: list[str] = []
    for item in candidates:
        norm = os.path.normcase(os.path.abspath(item)) if os.path.exists(item) else item
        if norm not in seen:
            seen.add(norm)
            unique.append(item)
    return unique


def enable_native_aes() -> bool:
    """Enable OpenSSL libcrypto AES-IGE acceleration in Telethon if available.

    Safe and idempotent: validates output against a known self-test before
    patching ``telethon.crypto.libssl``. Returns True when native acceleration
    is active (either via ``cryptg`` or ``libcrypto``).
    """
    global _INITIALIZED, _ACTIVE_LIB_NAME
    if _INITIALIZED:
        return _ACTIVE_LIB_NAME is not None

    _INITIALIZED = True
    try:
        from telethon.crypto import aes as tl_aes
        from telethon.crypto import libssl as tl_libssl
    except Exception:
        return False

    if getattr(tl_aes, "cryptg", None) is not None:
        _ACTIVE_LIB_NAME = "cryptg"
        return True

    if getattr(tl_libssl, "decrypt_ige", None) and getattr(
        tl_libssl, "encrypt_ige", None
    ):
        _ACTIVE_LIB_NAME = "telethon.libssl"
        return True

    if not sys.platform.startswith("win") and os.name != "nt":
        # Non-Windows systems already work with find_library when libssl exists;
        # still check candidates if needed.
        pass

    class _AES_KEY(ctypes.Structure):
        _fields_ = [
            ("rd_key", ctypes.c_uint32 * (4 * (14 + 1))),
            ("rounds", ctypes.c_uint),
        ]

    for path in _candidate_crypto_paths():
        try:
            lib = ctypes.CDLL(path)
            if not (
                hasattr(lib, "AES_set_decrypt_key")
                and hasattr(lib, "AES_set_encrypt_key")
                and hasattr(lib, "AES_ige_encrypt")
            ):
                continue

            lib.AES_set_decrypt_key.argtypes = [
                ctypes.c_void_p,
                ctypes.c_int,
                ctypes.POINTER(_AES_KEY),
            ]
            lib.AES_set_decrypt_key.restype = ctypes.c_int

            lib.AES_set_encrypt_key.argtypes = [
                ctypes.c_void_p,
                ctypes.c_int,
                ctypes.POINTER(_AES_KEY),
            ]
            lib.AES_set_encrypt_key.restype = ctypes.c_int

            lib.AES_ige_encrypt.argtypes = [
                ctypes.c_void_p,
                ctypes.c_void_p,
                ctypes.c_size_t,
                ctypes.POINTER(_AES_KEY),
                ctypes.c_void_p,
                ctypes.c_int,
            ]
            lib.AES_ige_encrypt.restype = None

            def _make_fns(loaded_lib):
                _AES_ENCRYPT = ctypes.c_int(1)
                _AES_DECRYPT = ctypes.c_int(0)
                _byref = ctypes.byref
                _c_int = ctypes.c_int
                _c_size_t = ctypes.c_size_t
                _create_buf = ctypes.create_string_buffer

                def _decrypt_ige(cipher_text: bytes, key: bytes, iv: bytes) -> bytes:
                    n = len(cipher_text)
                    if n == 0:
                        return b""
                    if not isinstance(cipher_text, bytes):
                        cipher_text = bytes(cipher_text)
                    if not isinstance(key, bytes):
                        key = bytes(key)
                    if not isinstance(iv, bytes):
                        iv = bytes(iv)

                    aes_key = _AES_KEY()
                    iv_buf = _create_buf(iv, len(iv))
                    out_buf = _create_buf(n)
                    loaded_lib.AES_set_decrypt_key(
                        key, _c_int(8 * len(key)), _byref(aes_key)
                    )
                    loaded_lib.AES_ige_encrypt(
                        cipher_text,
                        out_buf,
                        _c_size_t(n),
                        _byref(aes_key),
                        iv_buf,
                        _AES_DECRYPT,
                    )
                    return out_buf.raw

                def _encrypt_ige(plain_text: bytes, key: bytes, iv: bytes) -> bytes:
                    if not isinstance(plain_text, bytes):
                        plain_text = bytes(plain_text)
                    padding = len(plain_text) % 16
                    if padding:
                        plain_text = plain_text + os.urandom(16 - padding)
                    n = len(plain_text)
                    if n == 0:
                        return b""
                    if not isinstance(key, bytes):
                        key = bytes(key)
                    if not isinstance(iv, bytes):
                        iv = bytes(iv)

                    aes_key = _AES_KEY()
                    iv_buf = _create_buf(iv, len(iv))
                    out_buf = _create_buf(n)
                    loaded_lib.AES_set_encrypt_key(
                        key, _c_int(8 * len(key)), _byref(aes_key)
                    )
                    loaded_lib.AES_ige_encrypt(
                        plain_text,
                        out_buf,
                        _c_size_t(n),
                        _byref(aes_key),
                        iv_buf,
                        _AES_ENCRYPT,
                    )
                    return out_buf.raw

                return _decrypt_ige, _encrypt_ige

            dec_fn, enc_fn = _make_fns(lib)

            # Verify exact byte compatibility with Telethon's existing AES_ige before activating.
            sample_pt = b"telegram-download-chat-aes-ige-verify-0123456789"
            sample_key = bytes(range(32))
            sample_iv = bytes(range(32, 64))
            ref_ct = tl_aes.AES.encrypt_ige(sample_pt, sample_key, sample_iv)
            nat_ct = enc_fn(sample_pt, sample_key, sample_iv)
            if nat_ct != ref_ct:
                continue
            if dec_fn(nat_ct, sample_key, sample_iv) != sample_pt:
                continue

            tl_libssl.decrypt_ige = dec_fn
            tl_libssl.encrypt_ige = enc_fn
            _ACTIVE_LIB_NAME = Path(path).name
            log.info("Enabled native AES-IGE acceleration via %s", path)
            return True
        except Exception as exc:
            log.debug("Failed loading %s for AES-IGE: %s", path, exc)
            continue

    return False


def active_aes_backend() -> str:
    """Return a short human-readable label for the active AES backend."""
    enable_native_aes()
    return _ACTIVE_LIB_NAME or "pyaes"
