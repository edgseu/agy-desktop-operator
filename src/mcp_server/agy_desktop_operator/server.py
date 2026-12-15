"""agy-desktop-operator FastMCP entrypoint (wires DesktopRuntime + modular tool groups)."""

from __future__ import annotations

import argparse
import atexit
import signal
from pathlib import Path
from typing import Any

from fastmcp import FastMCP

from .policy import detect_host_kind
from .runtime import APP_ONLY_META, APP_URI, PANEL_META, DesktopRuntime
from .tools.act import register_act_tools
from .tools.app_ui import register_app_ui_tools
from .tools.observe import register_observe_tools
from .tools.plans import register_plan_tools

__all__ = ["APP_ONLY_META", "APP_URI", "PANEL_META", "create_server", "main"]


def create_server(
    data_dir: Path | str | None = None,
    runtime_dir: Path | str | None = None,
    *,
    host_kind: str = "desktop",
    enable_app_tools: bool | None = None,
    start_control_socket: bool = False,
    approval_timeout: float | None = None,
    watch_backend: Any | None = None,
    background_backend: Any | None = None,
    pointer_driver: Any | None = None,
    keyboard_driver: Any | None = None,
) -> FastMCP:
    """Create the FastMCP server with modular tool groups and optional backend/driver DI."""
    rt = DesktopRuntime(
        data_dir=data_dir,
        runtime_dir=runtime_dir,
        host_kind=host_kind,
        enable_app_tools=enable_app_tools,
        start_control_socket=start_control_socket,
        approval_timeout=approval_timeout,
        watch_backend=watch_backend,
        background_backend=background_backend,
        pointer_driver=pointer_driver,
        keyboard_driver=keyboard_driver,
    )

    mcp = FastMCP("agy-desktop-operator")
    mcp._agy_runtime = rt  # type: ignore[attr-defined]
    mcp._agy_cleanup = rt.cleanup  # type: ignore[attr-defined]
    mcp._agy_gate = rt.gate  # type: ignore[attr-defined]
    mcp._agy_control = rt.control_server  # type: ignore[attr-defined]
    mcp._agy_perception = rt.perception  # type: ignore[attr-defined]
    mcp._agy_sway = rt.sway  # type: ignore[attr-defined]
    mcp._agy_input_guard = rt.input_guard  # type: ignore[attr-defined]
    mcp._agy_task_locks = rt.task_locks  # type: ignore[attr-defined]
    mcp._agy_plan_runner = rt.plan_runner  # type: ignore[attr-defined]

    register_app_ui_tools(mcp, rt)
    register_observe_tools(mcp, rt)
    register_act_tools(mcp, rt)
    register_plan_tools(mcp, rt)

    return mcp


def main() -> None:
    parser = argparse.ArgumentParser(description="agy-desktop-operator MCP server")
    parser.add_argument(
        "--data-dir",
        default=None,
        help="Optional plugin data hint (used for host detection; canonical state stays unified unless --isolated)",
    )
    parser.add_argument(
        "--isolated",
        action="store_true",
        help="Use --data-dir directly instead of the canonical desktop-global state directory",
    )
    parser.add_argument(
        "--host",
        choices=["auto", "desktop", "cli"],
        default="auto",
        help="Host environment (cli disables app_* policy-mutation tools)",
    )
    parser.add_argument("--no-app-tools", action="store_true", help="Disable app_* tools regardless of host")
    args = parser.parse_args()

    host_kind = detect_host_kind(args.data_dir) if args.host == "auto" else args.host
    enable_app_tools = False if args.no_app_tools else (host_kind != "cli")

    if args.isolated and args.data_dir:
        data_dir: Path | None = Path(args.data_dir)
        runtime_dir: Path | None = Path(args.data_dir) / "runtime"
    else:
        data_dir = None
        runtime_dir = None

    server = create_server(
        data_dir=data_dir,
        runtime_dir=runtime_dir,
        host_kind=host_kind,
        enable_app_tools=enable_app_tools,
        start_control_socket=True,
    )
    cleanup = getattr(server, "_agy_cleanup", None)
    if callable(cleanup):
        atexit.register(cleanup)

        def _handle_signal(_signum: int, _frame: Any) -> None:
            cleanup()
            raise SystemExit(0)

        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                signal.signal(sig, _handle_signal)
            except Exception:
                pass
    try:
        server.run()
    finally:
        if callable(cleanup):
            cleanup()


if __name__ == "__main__":
    main()
