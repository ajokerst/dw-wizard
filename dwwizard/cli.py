"""Command line entry point: `dw-wizard` starts the app and opens the browser.

    dw-wizard                    start on http://127.0.0.1:8000 (next free port if busy)
    dw-wizard --port 9000        pick the port
    dw-wizard --no-browser       do not open a browser tab
    dw-wizard config             create your own config.toml and print where it is
    dw-wizard --version
"""
from __future__ import annotations

import argparse
import os
import socket
import sys
import threading
import time
import urllib.request
import webbrowser

from . import __version__
from .config import config_file, create_user_config


def free_port(host: str, start: int, tries: int = 20) -> int:
    for port in range(start, start + tries):
        with socket.socket() as s:
            if sys.platform != "win32":
                # Same as uvicorn: ignore closed connections still in TIME_WAIT. A live
                # listener still makes bind fail. Not on Windows, where this flag would
                # let two servers share a port.
                s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                s.bind((host, port))
                return port
            except OSError:
                continue
    raise SystemExit(f"No free port between {start} and {start + tries - 1}")


def _open_when_ready(url: str) -> None:
    for _ in range(100):                 # up to about 20 seconds
        try:
            urllib.request.urlopen(url + "api/health", timeout=1)
            webbrowser.open(url)
            return
        except Exception:
            time.sleep(0.2)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="dw-wizard", description="DW Wizard")
    ap.add_argument("command", nargs="?", choices=["run", "config"], default="run")
    ap.add_argument("--host", default="127.0.0.1",
                    help="address to listen on (default 127.0.0.1: this computer only)")
    ap.add_argument("--port", type=int, default=8000)
    ap.add_argument("--no-browser", action="store_true")
    ap.add_argument("--version", action="version", version=f"dw-wizard {__version__}")
    args = ap.parse_args(argv)

    if args.command == "config":
        path = create_user_config()
        print(f"Your settings file: {path}")
        current = config_file()
        if current and current != path:
            print(f"Note: {current} is in effect instead (it comes first).")
        return 0

    from .api import WEB_BUILT        # imported late so `dw-wizard config` stays fast
    import uvicorn

    port = free_port(args.host, args.port)
    shown = "localhost" if args.host in ("127.0.0.1", "0.0.0.0") else args.host
    url = f"http://{shown}:{port}/"
    if args.host not in ("127.0.0.1", "localhost", "::1"):
        # You chose a network address, so other names for this computer must work too.
        os.environ.setdefault("DWW_ALLOWED_HOSTS", "*")
        print("Warning: the wizard has no login. Anyone who can reach this address can use "
              "it.", file=sys.stderr)
    print(f"DW Wizard {__version__} on {url}  (Ctrl+C to stop)")
    if not WEB_BUILT:
        print("The web UI is not built; only the API is available at "
              f"{url}docs. Build it with: cd frontend && npm install && npm run build",
              file=sys.stderr)
    if not args.no_browser:
        threading.Thread(target=_open_when_ready, args=(url,), daemon=True).start()
    uvicorn.run("dwwizard.api:app", host=args.host, port=port, log_level="warning")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
