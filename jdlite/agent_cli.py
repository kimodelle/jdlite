"""Command-line front end for the headless agent API and failure log."""
from __future__ import annotations

import argparse
import json
import logging
import math
import os
import signal
import sys
from typing import Any

from .agent_api import (
    AgentAPI,
    AgentError,
    AgentLock,
    AgentServer,
    DEFAULT_RPC_TIMEOUT,
    forget_agent_socket,
    methods_catalog,
    remember_agent_socket,
    rpc_call,
)
from .agent_log import LEVELS, default_agent_log
from .config import APP_TITLE, APP_VERSION

log = logging.getLogger(__name__)


def _print_json(payload: dict[str, Any]) -> None:
    print(json.dumps(payload, indent=2, ensure_ascii=False), flush=True)


def _error_payload(error: AgentError) -> dict[str, Any]:
    return {"ok": False, "error": error.to_dict()}


def _send(method: str, params: dict[str, Any], socket_path: str | None,
          timeout: float) -> int:
    try:
        result = rpc_call(method, params, socket_path=socket_path,
                          timeout=timeout)
    except AgentError as exc:
        _print_json(_error_payload(exc))
        return 1
    _print_json({"ok": True, "result": result})
    return 0


def _parse_params(raw: str) -> dict[str, Any]:
    if raw == "-":
        raw = sys.stdin.read()
    try:
        params = json.loads(raw) if raw.strip() else {}
    except ValueError as exc:
        raise AgentError("invalid_params", f"params is not valid JSON: {exc}") from exc
    if params is None:
        params = {}
    if not isinstance(params, dict):
        raise AgentError("invalid_params", "params must be a JSON object.")
    return params


def _set_headless_window_visible(window: Any, visible: bool) -> None:
    """Show or hide the agent window without changing its saved layout."""
    if visible:
        if not window.isVisible():
            window.show()
            window.raise_()
            window.activateWindow()
    elif window.isVisible():
        window.hide()


def _create_headless_window(api: AgentAPI, stop_callback) -> Any:
    """Build the normal MainWindow around the agent's shared queue objects."""
    from PyQt6.QtWidgets import QApplication

    from .config import APP_TITLE
    from .scheduler import Scheduler, ScheduleStore
    from .theme import apply_theme
    from .ui.mainwindow import MainWindow

    app = QApplication.instance()
    if app is None:
        raise AgentError("gui_unavailable",
                         "The JDLite window needs a running QApplication.")
    colors = apply_theme(app, api.settings.theme)
    scheduler = Scheduler(ScheduleStore())
    window = MainWindow(api.settings, api.accounts, api.stats, api.manager,
                        api.grabber, scheduler, colors)
    window.setWindowTitle(f"{APP_TITLE} — Headless agent")
    window.headless_stop = stop_callback

    # Hide/show only when the checkbox value itself changes.  Saving an
    # unrelated setting must not reopen a window the user hid in the tray.
    applied = bool(api.settings.show_gui_when_headless)

    def apply_settings_change() -> None:
        nonlocal applied
        wanted = bool(api.settings.show_gui_when_headless)
        if wanted == applied:
            return
        applied = wanted
        _set_headless_window_visible(window, wanted)

    window.on_settings_saved = apply_settings_change
    return window


def _run_serve(args: argparse.Namespace) -> int:
    from .app import _session_has_display, create_gui_application, setup_logging
    from .config import load_settings

    settings = load_settings()
    setup_logging(settings.log_level)
    from .agent_api import check_agent_socket, ensure_qt_core, gui_is_running

    lock = AgentLock()
    api: AgentAPI | None = None
    server: AgentServer | None = None
    window: Any = None
    gui_app: Any = None

    def handle_signal(_signum, _frame) -> None:
        if server is not None:
            server.request_stop()

    try:
        # One window or headless agent per configuration folder.  Acquire this
        # before loading the queue so a failed start cannot save stale state.
        lock.acquire()
        socket_path = check_agent_socket(args.socket)
        if gui_is_running():
            raise AgentError(
                "gui_running",
                "JDLite GUI is already running. Close it before you start the headless agent.",
            )
        show_gui = bool(settings.show_gui_when_headless)
        if show_gui:
            if not _session_has_display() and not os.environ.get("QT_QPA_PLATFORM"):
                raise AgentError(
                    "gui_unavailable",
                    "The 'Show the window while the headless agent runs' setting "
                    "is on, but no desktop display is available. Turn the "
                    "setting off, or start the agent from a desktop session.",
                )
            # Keep the QApplication alive until AgentAPI stores it; PyQt
            # destroys an application object whose Python reference is gone.
            gui_app = create_gui_application()
        else:
            ensure_qt_core()
        api = AgentAPI(settings=settings, lock=lock)
        server = AgentServer(api, socket_path=socket_path)
        try:
            server.start()
        except AgentError:
            # Another process won the race for the socket. Do not call
            # api.close(): that would save this process's stale queue state.
            api = None
            raise
        if show_gui:
            window = _create_headless_window(api, server.request_stop)
            api.window = window
            api.on_config_changed = window.on_settings_saved
            window.show()
        remember_agent_socket(server.socket_path)
    except Exception as exc:
        if isinstance(exc, AgentError):
            error = exc
        else:
            log.exception("could not start the headless agent")
            error = AgentError("internal_error", f"{type(exc).__name__}: {exc}")
        print(json.dumps(_error_payload(error), ensure_ascii=False),
              file=sys.stderr, flush=True)
        if server is not None:
            forget_agent_socket(server.socket_path)
            server.stop()
        if api is not None:
            api.close()
        lock.release()
        return 1

    previous_handlers: list[tuple[int, Any]] = []
    for signum in (getattr(signal, "SIGINT", None), getattr(signal, "SIGTERM", None)):
        if signum is None:
            continue
        try:
            previous_handlers.append((signum, signal.signal(signum, handle_signal)))
        except (ValueError, OSError):
            pass  # not on the main thread
    _print_json({"ok": True, "result": {
        "listening": str(server.socket_path),
        "pid": os.getpid(),
        "app": APP_TITLE,
        "version": APP_VERSION,
        "gui": bool(window is not None),
    }})
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        if server is not None:
            forget_agent_socket(server.socket_path)
            server.stop()
        if window is not None:
            window.on_settings_saved = None
            window.headless_stop = None
            if api is not None:
                api.on_config_changed = None
                api.window = None
            try:
                window._really_quit = True
                window.close()
            except Exception:
                log.warning("could not close the agent window", exc_info=True)
        if api is not None:
            api.close()
        lock.release()
        for signum, previous in previous_handlers:
            try:
                signal.signal(signum, previous)
            except (ValueError, OSError):
                pass
    return 0


def _run_call(args: argparse.Namespace) -> int:
    try:
        params = _parse_params(args.params)
    except AgentError as exc:
        _print_json(_error_payload(exc))
        return 2
    return _send(args.method, params, args.socket, args.timeout)


def _offline_report(params: dict[str, Any]) -> int:
    """Append a report directly when no daemon is reachable."""
    origin = ("plugin" if params.get("plugin")
              else "tool" if params.get("tool") else "agent")
    try:
        record = default_agent_log().report(
            params.get("message", ""),
            level=params.get("level", "error"),
            origin=origin,
            tool=params.get("tool", ""),
            plugin=params.get("plugin", ""),
            code=params.get("code", ""),
            details=params.get("details"),
            link_uid=params.get("link_uid", ""),
        )
    except ValueError as exc:
        _print_json(_error_payload(AgentError("invalid_params", str(exc))))
        return 1
    except OSError as exc:
        _print_json(_error_payload(AgentError(
            "log_write_failed",
            f"Could not write the agent log: {exc}",
        )))
        return 1
    _print_json({"ok": True, "result": {"record": record}})
    return 0


def _offline_logs(params: dict[str, Any]) -> int:
    """Read the local log directly when no daemon is reachable."""
    since = params.get("since")
    if since is not None and (not math.isfinite(since) or since < 0):
        _print_json(_error_payload(AgentError(
            "invalid_params", "since must be a non-negative Unix timestamp.")))
        return 1
    limit = params.get("limit", 100)
    if not isinstance(limit, int) or isinstance(limit, bool) \
            or limit < 1 or limit > 1000:
        _print_json(_error_payload(AgentError(
            "invalid_params", "limit must be between 1 and 1000.")))
        return 1
    log = default_agent_log()
    try:
        records = log.query(
            level=params.get("level"), tool=params.get("tool"),
            plugin=params.get("plugin"), code=params.get("code"),
            since=since, limit=limit,
        )
    except ValueError as exc:
        _print_json(_error_payload(AgentError("invalid_params", str(exc))))
        return 1
    _print_json({"ok": True, "result": {
        "records": records, "count": len(records), "path": str(log.path),
    }})
    return 0


def _run_report(args: argparse.Namespace) -> int:
    params: dict[str, Any] = {"message": args.message, "level": args.level}
    if args.tool:
        params["tool"] = args.tool
    if args.plugin:
        params["plugin"] = args.plugin
    if args.code:
        params["code"] = args.code
    if args.link_uid:
        params["link_uid"] = args.link_uid
    if args.details is not None:
        try:
            params["details"] = json.loads(args.details)
        except ValueError as exc:
            error = AgentError("invalid_params",
                               f"--details is not valid JSON: {exc}")
            _print_json(_error_payload(error))
            return 2
    try:
        result = rpc_call("log_report", params, socket_path=args.socket,
                          timeout=args.timeout)
    except AgentError as exc:
        if exc.code == "connection_error" and args.socket is None:
            return _offline_report(params)
        _print_json(_error_payload(exc))
        return 1
    _print_json({"ok": True, "result": result})
    return 0


def _run_logs(args: argparse.Namespace) -> int:
    params: dict[str, Any] = {}
    if args.level:
        params["level"] = args.level
    if args.tool:
        params["tool"] = args.tool
    if args.plugin:
        params["plugin"] = args.plugin
    if args.code:
        params["code"] = args.code
    if args.since is not None:
        params["since"] = args.since
    if args.limit is not None:
        params["limit"] = args.limit
    try:
        result = rpc_call("log_query", params, socket_path=args.socket,
                          timeout=args.timeout)
    except AgentError as exc:
        if exc.code == "connection_error" and args.socket is None:
            return _offline_logs(params)
        _print_json(_error_payload(exc))
        return 1
    _print_json({"ok": True, "result": result})
    return 0


def _run_methods(args: argparse.Namespace) -> int:
    _print_json({"ok": True, "result": methods_catalog()})
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="jdlite agent",
        description=(
            "Run JDLite without a window. JSON commands go to a local "
            "owner-only Unix socket."
        ),
        epilog=("LLM quick start: LLM.md beside the installed app "
                "(docs/LLM.md in the source tree)."),
    )
    parser.add_argument("--version", action="version",
                        version=f"{APP_TITLE} {APP_VERSION}")
    sub = parser.add_subparsers(dest="command", required=True)

    serve = sub.add_parser(
        "serve", help="start the headless daemon in the foreground")
    serve.add_argument("--socket", default=None,
                       help="Unix socket path (default: per-user runtime path)")
    serve.set_defaults(func=_run_serve)

    call = sub.add_parser(
        "call", help="send one JSON request to a running agent daemon")
    call.add_argument("method", help="method name from 'jdlite agent methods'")
    call.add_argument("params", nargs="?", default="{}",
                      help="JSON object with method parameters, or - for stdin")
    call.add_argument("--socket", default=None, help="Unix socket path")
    call.add_argument("--timeout", type=float, default=DEFAULT_RPC_TIMEOUT,
                      help="client wait for a response in seconds")
    call.set_defaults(func=_run_call)

    report = sub.add_parser(
        "report", help="report an error or failure to the structured log")
    report.add_argument("message", help="what failed")
    report.add_argument("--level", choices=LEVELS, default="error")
    report.add_argument("--tool", default="", help="agent tool name")
    report.add_argument("--plugin", default="", help="app plugin name")
    report.add_argument("--code", default="", help="short failure code")
    report.add_argument("--link-uid", default="", help="related link UID")
    report.add_argument("--details", default=None,
                        help="extra context as a JSON object")
    report.add_argument("--socket", default=None, help="Unix socket path")
    report.add_argument("--timeout", type=float, default=DEFAULT_RPC_TIMEOUT)
    report.set_defaults(func=_run_report)

    logs = sub.add_parser("logs", help="read the structured failure log")
    logs.add_argument("--level", choices=LEVELS, default=None)
    logs.add_argument("--tool", default=None)
    logs.add_argument("--plugin", default=None)
    logs.add_argument("--code", default=None)
    logs.add_argument("--since", type=float, default=None,
                      help="only records at or after this Unix timestamp")
    logs.add_argument("--limit", type=int, default=None)
    logs.add_argument("--socket", default=None, help="Unix socket path")
    logs.add_argument("--timeout", type=float, default=DEFAULT_RPC_TIMEOUT)
    logs.set_defaults(func=_run_logs)

    methods = sub.add_parser(
        "methods", help="print the JSON method catalog and exit")
    methods.set_defaults(func=_run_methods)
    return parser


def agent_main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


__all__ = ["agent_main", "build_parser"]
