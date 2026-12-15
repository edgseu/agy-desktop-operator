"""Crash-safe multi-agent task ownership locks (independent locks for watch vs background mode)."""

from __future__ import annotations

import fcntl
import json
import os
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from .recovery import make_recovery


def _pid_alive(pid: int) -> bool:
    if pid <= 1:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except Exception:
        return False


class TaskLockManager:
    """Manages independent crash-safe locks for `watch` (Hyprland) and `background` (Headless Sway)."""

    def __init__(self, runtime_dir: Path | str) -> None:
        self.runtime_dir = Path(runtime_dir)
        self.runtime_dir.mkdir(parents=True, exist_ok=True)

    def _mode_key(self, mode: str) -> str:
        return "background" if mode == "background" else "watch"

    def _data_path(self, mode: str) -> Path:
        return self.runtime_dir / f"task_lock_{self._mode_key(mode)}.json"

    def _flock_path(self, mode: str) -> Path:
        return self.runtime_dir / f"task_lock_{self._mode_key(mode)}.lock"

    @contextmanager
    def _locked(self, mode: str) -> Iterator[None]:
        fp = self._flock_path(mode)
        fp.parent.mkdir(parents=True, exist_ok=True)
        with fp.open("a+", encoding="utf-8") as fh:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)

    def _read_raw(self, mode: str) -> dict[str, Any] | None:
        p = self._data_path(mode)
        if not p.exists():
            return None
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                return None
            now = time.time()
            owner_pid = int(data.get("owner_pid") or 0)
            expires_at = float(data.get("expires_at") or 0.0)
            if expires_at <= now or not _pid_alive(owner_pid):
                p.unlink(missing_ok=True)
                return None
            return data
        except Exception:
            p.unlink(missing_ok=True)
            return None

    def _write_raw(self, mode: str, payload: dict[str, Any]) -> None:
        p = self._data_path(mode)
        tmp = p.with_suffix(f".{os.getpid()}.tmp")
        tmp.write_text(json.dumps(payload), encoding="utf-8")
        tmp.replace(p)

    def acquire(
        self,
        mode: str,
        *,
        owner_pid: int | None = None,
        host_kind: str = "desktop",
        label: str = "",
        ttl_seconds: float = 60.0,
        wait_seconds: float = 0.0,
        explicit: bool = False,
    ) -> dict[str, Any]:
        """Acquire or refresh the mode-specific lock; reclaims dead/expired owners automatically."""
        m = self._mode_key(mode)
        pid = os.getpid() if owner_pid is None else int(owner_pid)
        deadline = time.monotonic() + max(0.0, float(wait_seconds))

        while True:
            with self._locked(m):
                existing = self._read_raw(m)
                now = time.time()
                if existing is None or int(existing.get("owner_pid", 0)) == pid:
                    token = (
                        str(existing["task_token"])
                        if existing and existing.get("task_token")
                        else f"task-{uuid.uuid4().hex[:10]}"
                    )
                    is_explicit = bool(explicit or (existing and existing.get("explicit")))
                    rec = {
                        "task_token": token,
                        "owner_pid": pid,
                        "host_kind": host_kind,
                        "mode": m,
                        "explicit": is_explicit,
                        "label": (label or (existing.get("label") if existing else "") or "")[:120],
                        "acquired_at": float(existing.get("acquired_at", now)) if existing else now,
                        "expires_at": now + max(5.0, float(ttl_seconds)),
                    }
                    self._write_raw(m, rec)
                    return {"ok": True, "lock": rec}

                conflict = existing

            if time.monotonic() >= deadline:
                return {
                    "ok": False,
                    "allowed": False,
                    "reason": "TASK_OWNED",
                    "owner": conflict,
                    "recovery": make_recovery("TASK_OWNED", owner=conflict),
                }
            time.sleep(min(0.25, max(0.05, deadline - time.monotonic())))

    def release(
        self,
        mode: str,
        *,
        owner_pid: int | None = None,
        force: bool = False,
        only_if_transient: bool = False,
    ) -> dict[str, Any]:
        m = self._mode_key(mode)
        pid = os.getpid() if owner_pid is None else int(owner_pid)
        with self._locked(m):
            existing = self._read_raw(m)
            if existing is None:
                return {"ok": True, "released": False}
            if only_if_transient and bool(existing.get("explicit")) and not force:
                return {"ok": True, "released": False, "preserved_explicit": True}
            if force or int(existing.get("owner_pid", 0)) == pid:
                self._data_path(m).unlink(missing_ok=True)
                return {"ok": True, "released": True, "mode": m}
            return {"ok": False, "released": False, "reason": "TASK_OWNED", "owner": existing}

    def release_all_for_pid(self, owner_pid: int | None = None, force: bool = False) -> None:
        for m in ("watch", "background"):
            try:
                self.release(m, owner_pid=owner_pid, force=force)
            except Exception:
                pass

    def status(self) -> dict[str, dict[str, Any] | None]:
        out: dict[str, dict[str, Any] | None] = {}
        for m in ("watch", "background"):
            with self._locked(m):
                out[m] = self._read_raw(m)
        return out
