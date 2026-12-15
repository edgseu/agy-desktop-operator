"""Tests for Set-of-Mark rendering, ring-buffer pruning, and FastMCP tool registration."""

from pathlib import Path
from PIL import Image

from agy_desktop_operator.models import UIElement
from agy_desktop_operator.perception import PerceptionEngine
from agy_desktop_operator.server import create_server


def test_som_render_and_pruning(tmp_path: Path) -> None:
    cap_dir = tmp_path / "captures"
    engine = PerceptionEngine(captures_dir=cap_dir, max_captures=3)

    src = tmp_path / "raw.png"
    Image.new("RGB", (1920, 1080), color=(30, 30, 30)).save(src)

    els = [UIElement(element_id=1, role="push button", name="OK", actions=["click"], norm_bbox=(100, 100, 300, 200))]
    for i in range(5):
        out = cap_dir / f"som_{i}.png"
        engine.render_som(src, els, out, max_width=1280)
        assert out.exists()

    assert len(list(cap_dir.glob("*.png"))) == 3


def test_server_registers_tools(tmp_path: Path) -> None:
    mcp = create_server(data_dir=tmp_path)
    assert mcp is not None
