"""Web interface for telegram-download-chat (WebUI + legacy Streamlit)."""

import os
import sys


def main() -> int:
    """Run the legacy Streamlit application if installed."""
    import streamlit.web.cli as stcli

    script_path = os.path.join(os.path.dirname(__file__), "main.py")
    sys.argv = ["streamlit", "run", script_path]
    return stcli.main()


__all__ = ["main"]
