"""Hermetic pytest defaults so tests never touch the live desktop control plane or send real notifications."""

from __future__ import annotations

from pathlib import Path
import pytest


@pytest.fixture(autouse=True)
def _isolate_desktop_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGY_DESKTOP_DATA_DIR", str(tmp_path / "global_data"))
    monkeypatch.setenv("AGY_DESKTOP_RUNTIME_DIR", str(tmp_path / "global_runtime"))
    monkeypatch.setenv("AGY_DESKTOP_NO_NOTIFY", "1")
    monkeypatch.setenv("AGY_DESKTOP_NO_A11Y_DBUS", "1")
    monkeypatch.setenv("AGY_DESKTOP_APPROVAL_TIMEOUT", "0")
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
