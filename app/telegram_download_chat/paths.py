"""Handle OS-specific paths for the application."""

import os
import sys
from pathlib import Path
from typing import Any, Dict


def get_app_dir() -> Path:
    """
    Get the application directory based on env override or the OS.

    Returns:
        Path: Path to the application directory
    """
    env_dir = (
        os.environ.get("TDC_DATA_DIR")
        or os.environ.get("TELEGRAM_DOWNLOAD_CHAT_DATA_DIR")
        or ""
    ).strip()
    if env_dir:
        return Path(env_dir).expanduser()

    if sys.platform == "win32":
        base_dir = Path(os.environ.get("APPDATA", Path.home() / "AppData" / "Roaming"))
    elif sys.platform == "darwin":
        base_dir = Path.home() / "Library" / "Application Support"
    else:  # Linux and other UNIX-like
        base_dir = Path.home() / ".local" / "share"

    return base_dir / "telegram-download-chat"


def get_downloads_dir() -> Path:
    """Return the configured downloads directory, env override, or default app downloads dir."""
    env_dl = (
        os.environ.get("TDC_DOWNLOADS_DIR")
        or os.environ.get("TELEGRAM_DOWNLOAD_CHAT_DOWNLOADS_DIR")
        or ""
    ).strip()
    try:
        config_path = get_default_config_path()
        if config_path.exists():
            import yaml

            with open(config_path, "r", encoding="utf-8") as f:
                data = yaml.safe_load(f) or {}
            custom_dir = (data.get("settings") or {}).get("downloads_dir")
            if isinstance(custom_dir, str) and custom_dir.strip():
                val = custom_dir.strip()
                # Ignore Windows drive paths when running inside Linux/macOS containers
                if not (os.name != "nt" and len(val) >= 2 and val[1] == ":"):
                    return Path(val).expanduser()
    except Exception:
        pass
    if env_dl:
        return Path(env_dl).expanduser()
    return get_app_dir() / "downloads"


def get_relative_to_downloads_dir(path: Path) -> Path:
    try:
        return path.relative_to(get_downloads_dir())
    except ValueError:
        return path


def get_default_config() -> Dict[str, Any]:
    """
    Get the default configuration.

    Returns:
        dict: Default configuration
    """
    return {
        "settings": {
            "api_id": "YOUR_API_ID",
            "api_hash": "YOUR_API_HASH",
            "proxy_url": "",
        },
        "presets": [],
    }


def ensure_app_dirs() -> None:
    """Ensure all required application directories exist."""
    app_dir = get_app_dir()
    dirs = [
        app_dir,
        app_dir / "downloads",
        get_downloads_dir(),
    ]

    for directory in dirs:
        directory.mkdir(parents=True, exist_ok=True)


def get_default_config_path() -> Path:
    """
    Get the path to the default config file.

    Returns:
        Path: Path to the default config file
    """
    return get_app_dir() / "config.yml"
