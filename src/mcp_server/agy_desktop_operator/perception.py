"""Hybrid Token-Lean Perception Engine: Window-Scoped AT-SPI2, Snapshot Cache, Semantic Diff, SoM & OCR."""

from __future__ import annotations

import csv
import io
import os
import shutil
import subprocess
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from PIL import Image, ImageDraw

from .input.coordinates import calibrate_atspi_bbox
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
    "tab",
    "link",
    "list item",
    "tree item",
    "switch",
    "search box",
    "autocomplete",
    "option",
}

PASSIVE_CONTAINER_ROLES = {
    "frame",
    "window",
    "panel",
    "filler",
    "section",
    "grouping",
    "paragraph",
    "separator",
    "document web",
    "scroll pane",
    "viewport",
    "tool bar",
    "status bar",
    "menu bar",
    "page tab list",
    "list",
    "tree",
    "table",
    "form",
    "landmark",
    "heading",
    "label",
    "static",
    "image",
    "canvas",
}

NOISE_ACTIONS = {"clickancestor", "showcontextmenu", "dodefault"}

TEXT_VALUE_ROLES = {"text", "entry", "spin button", "combo box", "search box", "autocomplete"}
NUMERIC_VALUE_ROLES = {"slider", "spin button", "progress bar", "scroll bar"}
WINDOW_CONTAINER_ROLES = {"frame", "window", "dialog", "alert"}

HIGH_SIGNAL_STATES = {
    "focused",
    "checked",
    "selected",
    "editable",
    "expanded",
    "active",
    "pressed",
    "busy",
    "read-only",
    "required",
    "invalid-entry",
}


@dataclass
class ElementSnapshot:
    snapshot_id: str
    window_id: str
    window_rect: tuple[int, int, int, int] = (0, 0, 0, 0)
    consumed: bool = False
    elements: list[UIElement] = field(default_factory=list)
    node_refs: dict[int, Any] = field(default_factory=dict)
    created_at: float = field(default_factory=time.time)

    @property
    def observation_id(self) -> str:
        return self.snapshot_id


def image_dhash(image_path: Path | str, hash_size: int = 8) -> str:
    """Compute a fast 64-bit perceptual difference hash for no-change short-circuiting."""
    with Image.open(image_path) as im:
        gray = im.convert("L").resize((hash_size + 1, hash_size), Image.Resampling.BILINEAR)
        pixels = gray.tobytes()
    bits = 0
    for row in range(hash_size):
        row_start = row * (hash_size + 1)
        for col in range(hash_size):
            bits = (bits << 1) | (1 if pixels[row_start + col] > pixels[row_start + col + 1] else 0)
    return f"{bits:016x}"


def compute_semantic_diff(prev: list[UIElement], curr: list[UIElement], limit: int = 30) -> dict[str, Any]:
    """Compute a compact semantic diff between two UI snapshots (~30 tokens instead of ~3000)."""
    def _key(e: UIElement) -> tuple[str, str, int, int]:
        # Coarse bbox bucketing (nearest 20 in 0..1000) prevents jitter noise
        return (e.role, e.name, e.norm_bbox[0] // 20, e.norm_bbox[1] // 20)

    prev_map = {_key(e): e for e in prev}
    curr_map = {_key(e): e for e in curr}

    added: list[str] = []
    removed: list[str] = []
    changed: list[str] = []

    for k, e in curr_map.items():
        if k not in prev_map:
            added.append(e.to_compact_line())
        else:
            old = prev_map[k]
            if old.states != e.states or old.value != e.value:
                changed.append(e.to_compact_line())

    for k, old in prev_map.items():
        if k not in curr_map:
            removed.append(old.to_compact_line())

    return {
        "changed": bool(added or removed or changed),
        "added": added[:limit],
        "removed": removed[:limit],
        "modified": changed[:limit],
        "counts": {"added": len(added), "removed": len(removed), "modified": len(changed)},
    }


def filter_elements(
    elements: list[UIElement],
    *,
    query: str | None = None,
    limit: int = 80,
) -> list[UIElement]:
    if not query:
        return elements[:limit]
    q = query.strip().lower()
    if not q:
        return elements[:limit]
    matched = [
        e
        for e in elements
        if q in e.name.lower() or q in e.role.lower() or q in e.value.lower()
    ]
    return matched[:limit]


class PerceptionEngine:
    def __init__(self, captures_dir: Path, max_captures: int = 30) -> None:
        self.captures_dir = Path(captures_dir)
        self.captures_dir.mkdir(parents=True, exist_ok=True)
        self.max_captures = max_captures
        self._snapshots: dict[str, ElementSnapshot] = {}
        self._observations: dict[str, ElementSnapshot] = {}
        self._obs_seq = 0
        self._last_dhash: dict[str, tuple[str, str]] = {}  # window_id -> (dhash, image_path)
        self._a11y_ensured = False
        self._atspi_timeout_configured = False

    def _next_observation_id(self) -> str:
        self._obs_seq += 1
        return f"obs-{self._obs_seq}"

    def _store_snapshot(self, snap: ElementSnapshot) -> ElementSnapshot:
        self._snapshots[snap.window_id] = snap
        self._observations[snap.snapshot_id] = snap
        if len(self._observations) > 200:
            oldest = list(self._observations.keys())[:-100]
            for k in oldest:
                self._observations.pop(k, None)
        return snap

    def issue_observation(
        self, win: WindowInfo, *, elements: list[UIElement] | None = None, node_refs: dict[int, Any] | None = None
    ) -> ElementSnapshot:
        """Issue a fresh monotonic observation_id bound to the window's current geometry."""
        snap = ElementSnapshot(
            snapshot_id=self._next_observation_id(),
            window_id=win.stable_id,
            window_rect=(win.x, win.y, win.width, win.height),
            consumed=False,
            elements=list(elements) if elements is not None else [],
            node_refs=dict(node_refs) if node_refs is not None else {},
        )
        return self._store_snapshot(snap)

    def validate_and_consume_observation(
        self,
        win: WindowInfo,
        observation_id: str | None,
        *,
        require_id: bool = False,
        consume: bool = True,
    ) -> tuple[bool, str | None, str | None]:
        """Validate observation_id freshness & window geometry, optionally consuming it.

        Returns (ok, error_reason, detail_hint).
        """
        if not observation_id:
            if require_id:
                return (
                    False,
                    "MISSING_OBSERVATION_ID",
                    "Actions using element_id require observation_id from your latest inspect_ui or capture_window.",
                )
            return (True, None, None)

        obs = self._observations.get(observation_id)
        if not obs:
            return (False, "STALE_OBSERVATION", f"Unknown or expired observation_id '{observation_id}'.")
        if obs.window_id != win.stable_id:
            return (
                False,
                "STALE_OBSERVATION",
                f"observation_id '{observation_id}' belongs to window '{obs.window_id}', not '{win.stable_id}'.",
            )
        if obs.consumed:
            return (
                False,
                "STALE_OBSERVATION",
                f"observation_id '{observation_id}' was already consumed by a prior action.",
            )
        latest = self._snapshots.get(win.stable_id)
        if latest and latest.snapshot_id != observation_id:
            return (
                False,
                "STALE_OBSERVATION",
                f"observation_id '{observation_id}' was superseded by '{latest.snapshot_id}'.",
            )
        ox, oy, ow, oh = obs.window_rect
        if ow > 0 and oh > 0:
            if (
                abs(win.x - ox) > 4
                or abs(win.y - oy) > 4
                or abs(win.width - ow) > 4
                or abs(win.height - oh) > 4
            ):
                return (
                    False,
                    "STALE_OBSERVATION",
                    f"Window geometry shifted since '{observation_id}' ({(ox, oy, ow, oh)} -> {(win.x, win.y, win.width, win.height)}).",
                )
        if consume:
            obs.consumed = True
        return (True, None, None)

    def ensure_a11y_bus_enabled(self) -> None:
        """Enable org.a11y.Status.IsEnabled live over session D-Bus once so Firefox/Zen/GTK/Qt publish AT-SPI2 trees."""
        if self._a11y_ensured or os.environ.get("AGY_DESKTOP_NO_A11Y_DBUS") == "1":
            return
        self._a11y_ensured = True
        gdbus = shutil.which("gdbus")
        if not gdbus:
            return
        try:
            subprocess.run(
                [
                    gdbus,
                    "call",
                    "--session",
                    "--dest",
                    "org.a11y.Bus",
                    "--object-path",
                    "/org/a11y/bus",
                    "--method",
                    "org.freedesktop.DBus.Properties.Set",
                    "org.a11y.Status",
                    "IsEnabled",
                    "<true>",
                ],
                capture_output=True,
                text=True,
                timeout=2,
            )
        except Exception:
            pass

    def get_snapshot(self, window_id: str) -> ElementSnapshot | None:
        return self._snapshots.get(window_id)

    def last_capture_hash(self, window_id: str) -> tuple[str, str] | None:
        return self._last_dhash.get(window_id)

    def record_capture_hash(self, window_id: str, dhash: str, image_path: str) -> None:
        self._last_dhash[window_id] = (dhash, image_path)

    def _prune_captures(self) -> None:
        pngs = sorted(self.captures_dir.glob("*.png"), key=lambda p: p.stat().st_mtime, reverse=True)
        for old in pngs[self.max_captures :]:
            old.unlink(missing_ok=True)
        jpgs = sorted(self.captures_dir.glob("approval_*.jpg"), key=lambda p: p.stat().st_mtime, reverse=True)
        for old in jpgs[self.max_captures :]:
            old.unlink(missing_ok=True)

    def _get_atspi_app(self, win: WindowInfo):
        import gi

        gi.require_version("Atspi", "2.0")
        from gi.repository import Atspi

        if not self._atspi_timeout_configured:
            self._atspi_timeout_configured = True
            try:
                Atspi.set_timeout(800, 2000)
            except Exception:
                pass

        desktop = Atspi.get_desktop(0)
        fallback = None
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
                fallback = app
        return fallback, Atspi

    def _get_atspi_window_root(self, win: WindowInfo):
        """Scope AT-SPI2 traversal to the matching frame/window child instead of walking all windows of a PID."""
        app, Atspi = self._get_atspi_app(win)
        if not app:
            return None, None, Atspi

        best_node = None
        best_rect: tuple[float, float, float, float] | None = None
        best_score = -1
        target_title = (win.title or "").strip().lower()

        try:
            cc = min(app.get_child_count(), 32)
            for i in range(cc):
                child = app.get_child_at_index(i)
                if not child:
                    continue
                role = (child.get_role_name() or "").lower()
                if role not in WINDOW_CONTAINER_ROLES:
                    continue
                cname = (child.get_name() or "").strip().lower()
                score = 1
                if target_title and cname:
                    if cname == target_title:
                        score += 100
                    elif target_title in cname or cname in target_title:
                        score += 60
                rect = None
                try:
                    comp = child.get_component_iface()
                    if comp:
                        ext = comp.get_extents(Atspi.CoordType.SCREEN)
                        if ext.width > 0 and ext.height > 0:
                            rect = (float(ext.x), float(ext.y), float(ext.width), float(ext.height))
                            # Prefer visible, similarly proportioned windows
                            if abs(ext.width - win.width) < 40 and abs(ext.height - win.height) < 40:
                                score += 25
                            elif ext.width > 50 and ext.height > 50:
                                score += 5
                except Exception:
                    pass
                if score > best_score:
                    best_score = score
                    best_node = child
                    best_rect = rect
        except Exception:
            pass

        if best_node is not None:
            return best_node, best_rect, Atspi
        return app, None, Atspi

    def _extract_states(self, node) -> list[str]:
        states: list[str] = []
        try:
            ss = node.get_state_set()
            if not ss:
                return states
            raw = ss.get_states()
            names = {getattr(s, "value_nick", str(s)).lower() for s in raw}
            for s in HIGH_SIGNAL_STATES:
                if s in names:
                    states.append(s)
            if "sensitive" not in names and "enabled" not in names:
                states.append("disabled")
        except Exception:
            pass
        return states

    def _extract_value(self, node, role: str) -> str:
        if role in TEXT_VALUE_ROLES:
            try:
                ti = node.get_text_iface()
                if ti:
                    n = min(ti.get_character_count(), 80)
                    if n > 0:
                        return (ti.get_text(0, n) or "").strip()
            except Exception:
                pass
        if role in NUMERIC_VALUE_ROLES:
            try:
                vi = node.get_value_iface()
                if vi:
                    return f"{vi.get_current_value():.2f}".rstrip("0").rstrip(".")
            except Exception:
                pass
        return ""

    def inspect_ui(
        self,
        win: WindowInfo,
        max_depth: int = 20,
        max_nodes: int = 150,
        max_visited: int = 2500,
        max_seconds: float = 2.5,
    ) -> list[UIElement]:
        self.ensure_a11y_bus_enabled()
        root_node, frame_rect, Atspi = self._get_atspi_window_root(win)
        if not root_node:
            self.issue_observation(win)
            return []

        elements: list[UIElement] = []
        node_refs: dict[int, Any] = {}
        visited = 0
        deadline = time.monotonic() + max(0.05, float(max_seconds))

        def walk(node, depth: int) -> None:
            nonlocal visited
            if (
                not node
                or depth > max_depth
                or visited >= max_visited
                or len(elements) >= max_nodes
                or time.monotonic() >= deadline
            ):
                return
            visited += 1
            try:
                role = (node.get_role_name() or "").lower()
                name = (node.get_name() or "").strip()

                # Skip offscreen / hidden subtrees cleanly when state-set reports non-showing
                ss = None
                try:
                    ss = node.get_state_set()
                    if ss and depth > 1 and not ss.contains(Atspi.StateType.VISIBLE):
                        return
                except Exception:
                    ss = None

                comp = node.get_component_iface()
                bbox = (0, 0, 0, 0)
                visible = True
                if comp:
                    ext = comp.get_extents(Atspi.CoordType.SCREEN)
                    if ext.width <= 0 or ext.height <= 0:
                        visible = False
                    else:
                        bbox = calibrate_atspi_bbox(
                            ext.x, ext.y, ext.width, ext.height, win, frame_rect=frame_rect
                        )
                        if bbox[2] <= bbox[0] or bbox[3] <= bbox[1]:
                            visible = False
                else:
                    visible = False

                act_iface = node.get_action_iface()
                actions: list[str] = []
                if act_iface:
                    for ai in range(act_iface.get_n_actions()):
                        aname = act_iface.get_action_name(ai)
                        if aname:
                            actions.append(aname)

                meaningful_actions = [a for a in actions if a.lower() not in NOISE_ACTIONS]
                is_interactive = (role in INTERACTIVE_ROLES) or (
                    bool(meaningful_actions) and role not in PASSIVE_CONTAINER_ROLES
                )

                if visible and is_interactive:
                    # Skip unlabeled non-input widgets with tiny/useless footprints unless they have a value
                    val = self._extract_value(node, role)
                    if name or val or role in TEXT_VALUE_ROLES or role in NUMERIC_VALUE_ROLES:
                        eid = len(elements) + 1
                        el = UIElement(
                            element_id=eid,
                            role=role,
                            name=name[:120],
                            states=self._extract_states(node),
                            actions=meaningful_actions or actions,
                            norm_bbox=bbox,
                            value=val,
                            source="atspi",
                        )
                        elements.append(el)
                        node_refs[eid] = node
            except Exception:
                pass

            try:
                cc = min(node.get_child_count(), 80)
                for i in range(cc):
                    if time.monotonic() >= deadline:
                        break
                    walk(node.get_child_at_index(i), depth + 1)
            except Exception:
                pass

        walk(root_node, 0)
        self.issue_observation(win, elements=elements, node_refs=node_refs)
        return elements

    def append_ocr_to_snapshot(self, win: WindowInfo, ocr_items: list[UIElement]) -> list[UIElement]:
        snap = self._snapshots.get(win.stable_id)
        if not snap or snap.consumed:
            snap = self.issue_observation(win)
        snap.elements.extend(ocr_items)
        return snap.elements

    def do_atspi_action(self, win: WindowInfo, element_id: int, action_name: str = "click") -> str:
        """Execute an AT-SPI2 action using the cached live node reference (zero index drift)."""
        snap = self._snapshots.get(win.stable_id)
        if snap:
            matched_el = next((e for e in snap.elements if e.element_id == element_id), None)
            if matched_el and matched_el.source == "ocr":
                raise ValueError(
                    f"element_id {element_id} ('{matched_el.name}') is an OCR element — use click(element_id={element_id}) instead of ui_do_action"
                )
        if not snap or element_id not in snap.node_refs:
            # Refresh snapshot once if not cached yet
            self.inspect_ui(win)
            snap = self._snapshots.get(win.stable_id)

        if not snap:
            raise RuntimeError(f"AT-SPI2 snapshot unavailable for {win.window_class}")

        target = snap.node_refs.get(element_id)
        if target is None:
            raise ValueError(f"element_id {element_id} not found in AT-SPI2 snapshot for {win.window_class}")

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

    def wait_for_ui(
        self,
        win: WindowInfo,
        *,
        text: str | None = None,
        role: str | None = None,
        timeout_ms: int = 5000,
        poll_ms: int = 200,
        stop_check: Callable[[], bool] | None = None,
    ) -> UIElement | None:
        """Poll AT-SPI2 locally (zero LLM tokens) until a matching element appears."""
        deadline = time.monotonic() + max(0.1, timeout_ms / 1000.0)
        q_text = (text or "").strip().lower()
        q_role = (role or "").strip().lower()
        while True:
            if stop_check and stop_check():
                return None
            elements = self.inspect_ui(win)
            for el in elements:
                text_ok = (not q_text) or (q_text in el.name.lower()) or (q_text in el.value.lower())
                role_ok = (not q_role) or (q_role in el.role.lower())
                if text_ok and role_ok:
                    return el
            if time.monotonic() >= deadline:
                return None
            time.sleep(min(poll_ms / 1000.0, max(0.02, deadline - time.monotonic())))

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
                    source="ocr",
                )
            )
            if len(elements) >= 120:
                break
        return elements

    def render_som(
        self,
        image_path: Path,
        elements: list[UIElement],
        out_path: Path,
        max_width: int = 1024,
        region: tuple[float, float, float, float] | None = None,
    ) -> Path:
        with Image.open(image_path) as im:
            img = im.convert("RGB")
            orig_w, orig_h = img.size

            rx1, ry1, rx2, ry2 = (0.0, 0.0, 1000.0, 1000.0)
            if region is not None:
                rx1 = max(0.0, min(999.0, float(region[0])))
                ry1 = max(0.0, min(999.0, float(region[1])))
                rx2 = max(rx1 + 1.0, min(1000.0, float(region[2])))
                ry2 = max(ry1 + 1.0, min(1000.0, float(region[3])))
                cx1 = round((rx1 / 1000.0) * orig_w)
                cy1 = round((ry1 / 1000.0) * orig_h)
                cx2 = max(cx1 + 1, round((rx2 / 1000.0) * orig_w))
                cy2 = max(cy1 + 1, round((ry2 / 1000.0) * orig_h))
                img = img.crop((cx1, cy1, cx2, cy2))

            if img.width > max_width:
                ratio = max_width / img.width
                img = img.resize((max_width, max(1, round(img.height * ratio))), Image.Resampling.LANCZOS)

            draw = ImageDraw.Draw(img)
            w, h = img.size
            span_x = max(1.0, rx2 - rx1)
            span_y = max(1.0, ry2 - ry1)

            for el in elements:
                x1, y1, x2, y2 = el.norm_bbox
                if x2 < rx1 or x1 > rx2 or y2 < ry1 or y1 > ry2:
                    continue
                px1 = max(0, min(w - 1, round(((x1 - rx1) / span_x) * w)))
                py1 = max(0, min(h - 1, round(((y1 - ry1) / span_y) * h)))
                px2 = max(px1, min(w - 1, round(((x2 - rx1) / span_x) * w)))
                py2 = max(py1, min(h - 1, round(((y2 - ry1) / span_y) * h)))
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
        self._prune_captures()
        return out_path

    def render_burst_contact_sheet(
        self,
        frames: list[tuple[int, Path]],
        out_path: Path,
        max_width: int = 1280,
    ) -> Path:
        """Stitch 1..6 timed capture frames into ONE labeled contact-sheet PNG (1 vision read instead of N)."""
        valid: list[tuple[int, Image.Image]] = []
        try:
            for offset_ms, fpath in frames:
                if fpath.exists():
                    with Image.open(fpath) as im:
                        valid.append((offset_ms, im.convert("RGB")))
            if not valid:
                raise ValueError("No valid burst frames to stitch")

            count = len(valid)
            cols = 1 if count == 1 else (2 if count in (2, 4) else 3)
            rows = (count + cols - 1) // cols
            pad = 6
            tile_w = max(120, (max_width - pad * (cols + 1)) // cols)
            src_w, src_h = valid[0][1].size
            tile_h = max(80, round(tile_w * (src_h / max(1, src_w))))

            sheet_w = cols * tile_w + pad * (cols + 1)
            sheet_h = rows * tile_h + pad * (rows + 1)
            sheet = Image.new("RGB", (sheet_w, sheet_h), "#111216")
            draw = ImageDraw.Draw(sheet)

            for idx, (offset_ms, im) in enumerate(valid):
                r, c = divmod(idx, cols)
                resized = im.resize((tile_w, tile_h), Image.Resampling.LANCZOS)
                ox = pad + c * (tile_w + pad)
                oy = pad + r * (tile_h + pad)
                sheet.paste(resized, (ox, oy))
                tag = f"+{offset_ms}ms"
                tw = 7 * len(tag) + 10
                draw.rectangle([ox + 4, oy + 4, ox + 4 + tw, oy + 20], fill="#000000")
                draw.text((ox + 9, oy + 7), tag, fill="#ffffff")

            out_path.parent.mkdir(parents=True, exist_ok=True)
            sheet.save(out_path, format="PNG", optimize=True)
        finally:
            for _, im in valid:
                try:
                    im.close()
                except Exception:
                    pass
        self._prune_captures()
        return out_path
