"""Hybrid Perception Engine: AT-SPI2 tree walker, Set-of-Mark renderer, and Tesseract OCR fallback."""

from __future__ import annotations

import csv
import io
import subprocess
from pathlib import Path

from PIL import Image, ImageDraw

from .input.coordinates import screen_bbox_to_window_norm
from .models import UIElement, WindowInfo

INTERACTIVE_ROLES = {
    "push button",
    "button",
    "toggle button",
    "check box",
    "radio button",
    "combo box",
    "menu item",
    "check menu item",
    "radio menu item",
    "text",
    "password text",
    "entry",
    "spin button",
    "slider",
    "page tab",
    "link",
    "list item",
    "tree item",
}


class PerceptionEngine:
    def __init__(self, captures_dir: Path, max_captures: int = 30) -> None:
        self.captures_dir = Path(captures_dir)
        self.captures_dir.mkdir(parents=True, exist_ok=True)
        self.max_captures = max_captures

    def _prune_captures(self) -> None:
        files = sorted(self.captures_dir.glob("*.png"), key=lambda p: p.stat().st_mtime, reverse=True)
        for old in files[self.max_captures :]:
            old.unlink(missing_ok=True)

    def _get_atspi_app(self, win: WindowInfo):
        import gi

        gi.require_version("Atspi", "2.0")
        from gi.repository import Atspi

        desktop = Atspi.get_desktop(0)
        for i in range(desktop.get_child_count()):
            app = desktop.get_child_at_index(i)
            if not app:
                continue
            try:
                if win.pid and app.get_process_id() == win.pid:
                    return app, Atspi
            except Exception:
                pass
            name = (app.get_name() or "").lower()
            if name and (name in win.window_class.lower() or win.window_class.lower() in name):
                return app, Atspi
        return None, Atspi

    def inspect_ui(
        self, win: WindowInfo, max_depth: int = 12, max_nodes: int = 400
    ) -> list[UIElement]:
        app, Atspi = self._get_atspi_app(win)
        if not app:
            return []

        elements: list[UIElement] = []
        visited = 0

        def walk(node, depth: int) -> None:
            nonlocal visited
            if not node or depth > max_depth or visited >= max_nodes or len(elements) >= max_nodes:
                return
            visited += 1
            try:
                role = node.get_role_name() or ""
                name = node.get_name() or ""
                comp = node.get_component_iface()
                bbox = (0, 0, 0, 0)
                visible = True
                if comp:
                    ext = comp.get_extents(Atspi.CoordType.SCREEN)
                    if ext.width <= 0 or ext.height <= 0:
                        visible = False
                    else:
                        bbox = screen_bbox_to_window_norm(ext.x, ext.y, ext.width, ext.height, win)

                act_iface = node.get_action_iface()
                actions: list[str] = []
                if act_iface:
                    for ai in range(act_iface.get_n_actions()):
                        aname = act_iface.get_action_name(ai)
                        if aname:
                            actions.append(aname)

                if visible and (role in INTERACTIVE_ROLES or actions or name):
                    if role in INTERACTIVE_ROLES or actions:
                        elements.append(
                            UIElement(
                                element_id=len(elements) + 1,
                                role=role,
                                name=name[:120],
                                actions=actions,
                                norm_bbox=bbox,
                            )
                        )
            except Exception:
                pass

            try:
                cc = min(node.get_child_count(), 60)
                for i in range(cc):
                    walk(node.get_child_at_index(i), depth + 1)
            except Exception:
                pass

        walk(app, 0)
        return elements

    def do_atspi_action(self, win: WindowInfo, element_id: int, action_name: str = "click") -> str:
        """Execute an AT-SPI2 action on the element matching element_id from inspect_ui."""
        app, Atspi = self._get_atspi_app(win)
        if not app:
            raise RuntimeError(f"AT-SPI2 app not found for {win.window_class}")

        matched_nodes: list = []

        def collect(node, depth: int) -> None:
            if not node or depth > 12 or len(matched_nodes) >= 400:
                return
            try:
                role = node.get_role_name() or ""
                comp = node.get_component_iface()
                visible = True
                if comp:
                    ext = comp.get_extents(Atspi.CoordType.SCREEN)
                    if ext.width <= 0 or ext.height <= 0:
                        visible = False
                act_iface = node.get_action_iface()
                has_actions = bool(act_iface and act_iface.get_n_actions() > 0)
                if visible and (role in INTERACTIVE_ROLES or has_actions):
                    matched_nodes.append(node)
            except Exception:
                pass
            try:
                for i in range(min(node.get_child_count(), 60)):
                    collect(node.get_child_at_index(i), depth + 1)
            except Exception:
                pass

        collect(app, 0)
        if element_id < 1 or element_id > len(matched_nodes):
            raise ValueError(f"element_id {element_id} out of range (1..{len(matched_nodes)})")

        target = matched_nodes[element_id - 1]
        act_iface = target.get_action_iface()
        if not act_iface:
            raise RuntimeError(f"Element {element_id} has no AT-SPI2 action interface")

        n = act_iface.get_n_actions()
        for idx in range(n):
            if (act_iface.get_action_name(idx) or "").lower() == action_name.lower():
                act_iface.do_action(idx)
                return target.get_name() or target.get_role_name() or str(element_id)

        if n > 0:
            act_iface.do_action(0)
            return target.get_name() or target.get_role_name() or str(element_id)
        raise RuntimeError(f"Element {element_id} has 0 actions")

    def ocr_elements(self, image_path: Path, start_id: int = 1) -> list[UIElement]:
        res = subprocess.run(
            ["tesseract", str(image_path), "stdout", "--psm", "11", "tsv"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if res.returncode != 0:
            return []

        with Image.open(image_path) as im:
            w, h = im.size
        if w <= 0 or h <= 0:
            return []

        elements: list[UIElement] = []
        reader = csv.DictReader(io.StringIO(res.stdout), delimiter="\t")
        for row in reader:
            txt = (row.get("text") or "").strip()
            try:
                conf = float(row.get("conf", -1))
                left = int(row.get("left", 0))
                top = int(row.get("top", 0))
                bw = int(row.get("width", 0))
                bh = int(row.get("height", 0))
            except ValueError:
                continue
            if not txt or conf < 55 or bw <= 2 or bh <= 2:
                continue
            x1 = max(0, min(1000, round((left / w) * 1000)))
            y1 = max(0, min(1000, round((top / h) * 1000)))
            x2 = max(x1, min(1000, round(((left + bw) / w) * 1000)))
            y2 = max(y1, min(1000, round(((top + bh) / h) * 1000)))
            elements.append(
                UIElement(
                    element_id=start_id + len(elements),
                    role="ocr_text",
                    name=txt[:80],
                    actions=["click"],
                    norm_bbox=(x1, y1, x2, y2),
                )
            )
            if len(elements) >= 120:
                break
        return elements

    def render_som(
        self, image_path: Path, elements: list[UIElement], out_path: Path, max_width: int = 1280
    ) -> Path:
        with Image.open(image_path) as im:
            img = im.convert("RGB")
            if img.width > max_width:
                ratio = max_width / img.width
                img = img.resize((max_width, max(1, round(img.height * ratio))), Image.Resampling.LANCZOS)

            draw = ImageDraw.Draw(img)
            w, h = img.size
            for el in elements:
                x1, y1, x2, y2 = el.norm_bbox
                px1 = round((x1 / 1000.0) * w)
                py1 = round((y1 / 1000.0) * h)
                px2 = round((x2 / 1000.0) * w)
                py2 = round((y2 / 1000.0) * h)
                draw.rectangle([px1, py1, px2, py2], outline="#ff3b30", width=2)
                label = str(el.element_id)
                lw = 8 * len(label) + 6
                draw.rectangle([px1, max(0, py1 - 14), px1 + lw, py1], fill="#ff3b30")
                draw.text((px1 + 3, max(0, py1 - 13)), label, fill="#ffffff")

            out_path.parent.mkdir(parents=True, exist_ok=True)
            img.save(out_path, format="PNG", optimize=True)
        self._prune_captures()
        return out_path

    def render_approval_crop(
        self, image_path: Path, nx: float, ny: float, out_path: Path, crop_size: int = 320
    ) -> Path:
        """Crop around normalized (nx, ny) and draw a red target crosshair for Level 1 approval."""
        with Image.open(image_path) as im:
            img = im.convert("RGB")
            w, h = img.size
            cx = max(0, min(w - 1, round((max(0.0, min(1000.0, nx)) / 1000.0) * w)))
            cy = max(0, min(h - 1, round((max(0.0, min(1000.0, ny)) / 1000.0) * h)))

            half = crop_size // 2
            x1 = max(0, min(max(0, w - crop_size), cx - half))
            y1 = max(0, min(max(0, h - crop_size), cy - half))
            x2 = min(w, x1 + crop_size)
            y2 = min(h, y1 + crop_size)

            crop = img.crop((x1, y1, x2, y2))
            tx = cx - x1
            ty = cy - y1
            draw = ImageDraw.Draw(crop)
            draw.ellipse([tx - 12, ty - 12, tx + 12, ty + 12], outline="#ff3b30", width=3)
            draw.line([tx - 18, ty, tx + 18, ty], fill="#ff3b30", width=2)
            draw.line([tx, ty - 18, tx, ty + 18], fill="#ff3b30", width=2)

            out_path.parent.mkdir(parents=True, exist_ok=True)
            crop.save(out_path, format="JPEG", quality=80)
        return out_path
