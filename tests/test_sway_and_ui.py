"""Tests for MCP App UI bundle, metadata visibility, and Global Kill Switch."""

from pathlib import Path

from agy_desktop_operator.policy import PolicyGate, global_stop_file
from agy_desktop_operator.server import APP_URI, create_server


REPO_ROOT = Path(__file__).resolve().parents[1]


def test_ui_bundle_exists_and_under_1mb() -> None:
    html = REPO_ROOT / "src" / "ui" / "dist" / "index.html"
    assert html.exists()
    content = html.read_text(encoding="utf-8")
    assert len(content.encode("utf-8")) < 1_048_576
    assert "ui/initialize" in content


def test_global_stop_file_cross_datadir(tmp_path: Path) -> None:
    gate = PolicyGate(data_dir=tmp_path)
    gate.set_policy(freedom_level=3)
    assert gate.is_stopped() is False

    gstop = global_stop_file()
    gstop.parent.mkdir(parents=True, exist_ok=True)
    gstop.write_text("STOP\n", encoding="utf-8")
    try:
        assert gate.is_stopped() is True
    finally:
        gate.resume()
    assert gate.is_stopped() is False


def test_mcp_app_metadata_and_visibility(tmp_path: Path) -> None:
    mcp = create_server(data_dir=tmp_path)
    # FastMCP 4.x registers tools/resources; verify server builds cleanly
    assert mcp.name == "agy-desktop-operator"
    assert APP_URI == "ui://desktop-use/control.html"
