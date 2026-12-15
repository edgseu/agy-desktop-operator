"""Human-side CLI for agy-desktop-operator (used by Omarchy HUD, Hyprland keybinds, and terminal users)."""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any

from .control import send_control_command


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="agy-desktop", description="Human control plane for agy-desktop-operator")
    parser.add_argument("--data-dir", default=None, help="Override canonical data directory")
    parser.add_argument("--runtime-dir", default=None, help="Override runtime directory")
    parser.add_argument("--quiet", action="store_true", help="Suppress desktop notifications")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("status", help="Show current policy, stop state, and active session status")
    sub.add_parser("stop", help="Trigger EMERGENCY STOP immediately")
    sub.add_parser("resume", help="Clear EMERGENCY STOP and human takeover hold")

    p_level = sub.add_parser("level", help="Set Freedom Level (0..3)")
    p_level.add_argument("value", type=int, choices=[0, 1, 2, 3])

    p_mode = sub.add_parser("mode", help="Set execution mode (watch|background)")
    p_mode.add_argument("value", choices=["watch", "background"])

    p_model = sub.add_parser("model", help="Set desktop-operator subagent model (inherit|flash|pro)")
    p_model.add_argument("value", choices=["inherit", "flash", "pro"])

    p_clip = sub.add_parser("clipboard-level", help="Set read_clipboard min level (0 or 1)")
    p_clip.add_argument("value", type=int, choices=[0, 1])

    p_scope_toggle = sub.add_parser("scope-toggle", help="Toggle a window/class in Level 2 scoped_windows")
    p_scope_toggle.add_argument("target")
    p_scope_toggle.add_argument("alt_targets", nargs="*")

    sub.add_parser("refresh-windows", help="Refresh cached open window summaries for HUD Level 2 scoping")

    p_scope_set = sub.add_parser("scope-set", help="Replace Level 2 scoped_windows allowlist")
    p_scope_set.add_argument("targets", nargs="*")

    p_approve = sub.add_parser("approve", help="Approve pending Level 1 action")
    p_approve.add_argument("approval_id", nargs="?", default=None)

    p_trust = sub.add_parser("trust-app", help="Approve pending action and promote target app to Level 2 scope")
    p_trust.add_argument("approval_id", nargs="?", default=None)

    p_deny = sub.add_parser("deny", help="Deny pending Level 1 action")
    p_deny.add_argument("approval_id", nargs="?", default=None)

    sub.add_parser("stop-bg", help="Stop Headless Sway Background session")
    sub.add_parser("preview", help="Generate fresh preview thumbnail in runtime dir")
    sub.add_parser("takeover", help="Start 1-click on-demand Take Over / Peek Window for Background Sway")
    sub.add_parser("takeover-stop", help="Stop Take Over / Peek Window and release human hold")
    p_cancel = sub.add_parser("cancel-plan", help="Cancel a running execute_plan job")
    p_cancel.add_argument("job_id", nargs="?", default=None)

    args = parser.parse_args(argv)

    cmd_map: dict[str, tuple[str, dict[str, Any]]] = {
        "status": ("status", {}),
        "stop": ("stop", {}),
        "resume": ("resume", {}),
        "stop-bg": ("stop_background", {}),
        "preview": ("preview", {}),
        "takeover": ("takeover_start", {}),
        "takeover-stop": ("takeover_stop", {}),
        "refresh-windows": ("refresh_windows", {}),
    }

    if args.command in cmd_map:
        c, payload = cmd_map[args.command]
    elif args.command == "level":
        c, payload = "set_policy", {"freedom_level": args.value}
    elif args.command == "mode":
        c, payload = "set_policy", {"mode": args.value}
    elif args.command == "model":
        c, payload = "set_policy", {"subagent_model": args.value}
    elif args.command == "clipboard-level":
        c, payload = "set_policy", {"read_clipboard_level": args.value}
    elif args.command == "scope-toggle":
        c, payload = "toggle_scope", {"scope": args.target, "alt_keys": list(args.alt_targets or [])}
    elif args.command == "scope-set":
        c, payload = "set_policy", {"scoped_windows": args.targets}
    elif args.command == "approve":
        c, payload = "approve", {"approval_id": args.approval_id}
    elif args.command == "trust-app":
        c, payload = "trust_app", {"approval_id": args.approval_id}
    elif args.command == "deny":
        c, payload = "deny", {"approval_id": args.approval_id}
    elif args.command == "cancel-plan":
        c, payload = "cancel_plan", {"job_id": args.job_id}
    else:
        parser.error(f"Unhandled command: {args.command}")
        return 2

    res = send_control_command(
        c,
        payload,
        data_dir=args.data_dir,
        runtime_dir=args.runtime_dir,
        notify=not args.quiet,
    )
    print(json.dumps(res))
    return 0 if res.get("ok", False) else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
