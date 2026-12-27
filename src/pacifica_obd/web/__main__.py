"""``pacifica-obd-web`` entry point (and the target of ``pacifica-obd web``).

Imports of uvicorn/FastAPI are lazy so that importing this module without the
``[web]`` extra installed is harmless (the CLI relies on that to print an install
hint instead of a traceback).
"""

from __future__ import annotations

import argparse
import os
import socket
import sys
import threading
import webbrowser

from pacifica_obd.web.settings import DEFAULT_HOST, DEFAULT_PORT, Settings, resolve_token


def _is_wildcard(host: str) -> bool:
    return host in ("0.0.0.0", "::", "")


def _url(host: str, port: int) -> str:
    return f"http://[{host}]:{port}/" if ":" in host else f"http://{host}:{port}/"


def _reachable_host() -> str:
    """This machine's address on the local network, for a wildcard bind."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            # Connecting a UDP socket sends nothing; it only picks the outgoing address.
            probe.connect(("192.0.2.1", 9))
            return probe.getsockname()[0]
    except OSError:
        return socket.gethostname()


def run_server(*, host: str = DEFAULT_HOST, port: int = DEFAULT_PORT,
               token: str | bool | None = None, read_only: bool = True,
               demo: bool = False, open_browser: bool = False,
               allow_remote: bool = False, log_level: str = "info",
               no_log: bool = False, db: str | None = None,
               serial_port: str | None = None) -> None:
    """Run the web UI until interrupted.

    ``port`` is the TCP port and ``serial_port`` the adapter's device (None = find
    it). ``no_log`` and ``db`` are the CLI's ``--no-log`` and ``--db``.
    """
    # Deliberately a plain import: a missing optional dependency must surface as
    # ImportError so the CLI can print an install hint (see cli.cmd_web).
    import uvicorn  # noqa: F401

    from pacifica_obd.web.app import create_app

    resolved = resolve_token(token)
    if allow_remote and not resolved:
        raise SystemExit("--allow-remote requires a token (use --token or PACIFICA_OBD_WEB_TOKEN)")
    if host not in ("127.0.0.1", "localhost", "::1") and not allow_remote:
        raise SystemExit(
            f"refusing to bind {host!r}: pass --allow-remote (and --token) to do so deliberately"
        )

    # The documented variables, so that every reader and writer agrees on them.
    if no_log:
        os.environ["PACIFICA_OBD_NO_LOG"] = "1"
    if db:
        os.environ["PACIFICA_OBD_DB"] = str(db)
    if demo:
        from pacifica_obd.web.demo import isolate_data

        isolate_data()
    settings = Settings(host=host, port=port, token=resolved, demo=demo, port_name=serial_port,
                        allow_remote=allow_remote, log_level=log_level,
                        read_only=bool(read_only))
    app = create_app(settings)

    # The token travels only in the URL fragment: never sent to the server, never
    # logged, never a Referer.
    fragment = f"#t={resolved}" if resolved else ""
    local = _url("127.0.0.1" if _is_wildcard(host) else host, port) + fragment
    # flush: the URL (with its one-time token) must be visible immediately, even
    # when stdout is a pipe or a log file.
    print("pacifica-obd web UI" + (" (read-only)" if read_only else " (writes enabled)"))
    if demo:
        print("  demo mode: a made-up car; nothing is kept after you stop it")
    if not read_only:
        print("  writes enabled: 0x27 unlock and 2E/31 writes require a typed confirmation")
    print(f"  {local}")
    if _is_wildcard(host):
        print(f"  from another device: {_url(_reachable_host(), port)}{fragment}")
    print("  Ctrl-C to stop" if allow_remote
          else "  the UI talks only to this machine; Ctrl-C to stop")
    sys.stdout.flush()
    if open_browser:
        threading.Timer(1.0, lambda: webbrowser.open(local)).start()

    build_server(app, host=host, port=port, log_level=log_level).run()


def build_server(app, *, host: str, port: int, log_level: str = "info"):
    """A uvicorn server that ends live streams as soon as it is asked to stop.

    uvicorn waits for open connections before it runs the shutdown hook, and a live
    stream stays open until its job ends: without this, Ctrl-C would hang and the
    adapter would never be closed properly.
    """
    import uvicorn

    class Server(uvicorn.Server):
        def handle_exit(self, sig, frame) -> None:
            # On a thread: a signal handler must not wait for a lock.
            threading.Thread(target=app.state.worker.request_stop, daemon=True).start()
            super().handle_exit(sig, frame)

    return Server(uvicorn.Config(app, host=host, port=port, log_level=log_level,
                                 access_log=False, timeout_graceful_shutdown=5))


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        prog="pacifica-obd-web",
        description="Local web UI for pacifica-obd.",
    )
    parser.add_argument("--host", default=DEFAULT_HOST,
                        help="bind address (default 127.0.0.1)")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help="TCP port")
    parser.add_argument("--token", nargs="?", const=True, default=None,
                        help="require a bearer token (bare flag generates one)")
    parser.add_argument("--read-only", dest="read_only", action="store_true",
                        help="disable every write route (this is the default)")
    parser.add_argument("--allow-writes", dest="allow_writes", action="store_true",
                        help="enable the guarded write surface (0x27 / 2E / 31)")
    parser.add_argument("--demo", action="store_true",
                        help="synthetic adapter + seeded DB (no car needed)")
    parser.add_argument("--open", action="store_true", help="open a browser")
    parser.add_argument("--allow-remote", action="store_true",
                        help="allow a non-loopback bind (requires --token)")
    parser.add_argument("--no-log", action="store_true", help="do not record anything")
    parser.add_argument("--db", default=None, help="SQLite database file to use")
    parser.add_argument("--serial-port", default=None,
                        help="adapter device (default: find it)")
    parser.add_argument("--log-level", default="info", help="uvicorn log level")
    args = parser.parse_args(argv)
    if args.read_only and args.allow_writes:
        raise SystemExit("--read-only and --allow-writes are mutually exclusive")
    try:
        run_server(host=args.host, port=args.port, token=args.token,
                   read_only=not args.allow_writes,
                   demo=args.demo, open_browser=args.open, allow_remote=args.allow_remote,
                   log_level=args.log_level, no_log=args.no_log, db=args.db,
                   serial_port=args.serial_port)
    except ImportError as exc:  # pragma: no cover - depends on the optional extra
        raise SystemExit(
            "the web UI needs FastAPI + uvicorn; install the extra:\n"
            "  uv sync --extra web\n"
            "  uv run --extra web pacifica-obd-web"
        ) from exc


if __name__ == "__main__":  # pragma: no cover
    main(sys.argv[1:])
