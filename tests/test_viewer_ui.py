from __future__ import annotations

import asyncio
import base64
import io
import json
import os
import sys
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import aiohttp
import pytest
from PIL import Image, ImageStat
from playwright.async_api import async_playwright

from godot_livemcp.config import ServerConfig
from godot_livemcp.discovery import is_pid_alive
from godot_livemcp.frame_buffer import FrameRingBuffer
from godot_livemcp.godot_client import GodotSessionManager
from godot_livemcp.mcp_server import create_mcp_server
from godot_livemcp.pause_gate import PauseGate
from godot_livemcp.protocol import Gav1Frame, encode_gav1
from godot_livemcp.web_server import ViewerWebServer


def _isolate_sessions_dir(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("GODOT_LIVEMCP_DISABLE", raising=False)
    monkeypatch.delenv("GODOT_LIVEMCP_TOKEN", raising=False)
    monkeypatch.delenv("GODOT_LIVEMCP_PORT", raising=False)
    if sys.platform == "darwin":
        return tmp_path / "Library" / "Caches" / "godot-livemcp" / "sessions"
    return tmp_path / "godot-livemcp" / "sessions"


def _wait_for_pid_exit(pid: int | None, timeout: float = 5.0) -> bool:
    if pid is None or pid <= 0:
        return True
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not is_pid_alive(pid):
            return True
        time.sleep(0.05)
    return not is_pid_alive(pid)


def _make_textured_jpeg(
    size: tuple[int, int] = (320, 180),
    accent: tuple[int, int, int] = (24, 200, 151),
) -> bytes:
    img = Image.new("RGB", size, (18, 24, 34))
    px = img.load()
    assert px is not None
    w, h = size
    for y in range(h):
        for x in range(w):
            if (x // 24 + y // 24) % 2 == 0:
                px[x, y] = (30, 42, 60)
            if w // 4 <= x <= (3 * w) // 4 and h // 4 <= y <= (3 * h) // 4:
                px[x, y] = accent
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=82)
    return buf.getvalue()


def _make_synthetic_frame(
    frame_id: int = 1,
    *,
    width: int = 320,
    height: int = 180,
    view_source: str = "main",
    camera_mode: str = "game_camera",
    preset: str | None = None,
    aspect_preset: str | None = None,
    peek_active: bool = False,
    active_actions: list[str] | None = None,
    accent: tuple[int, int, int] = (24, 200, 151),
) -> Gav1Frame:
    return Gav1Frame(
        frame_id=frame_id,
        timestamp_ms=1_700_000_000_000 + frame_id * 66,
        physics_tick=frame_id * 4,
        width=width,
        height=height,
        meta={
            "view_source": view_source,
            "camera_mode": camera_mode,
            "preset": preset,
            "aspect_preset": aspect_preset,
            "width": width,
            "height": height,
            "fps_actual": 15.0,
            "paused": False,
            "time_scale": 1.0,
            "active_actions": list(active_actions or []),
            "window_minimized": False,
            "peek_active": peek_active,
        },
        jpeg_bytes=_make_textured_jpeg((width, height), accent=accent),
    )


class _StubSessionManager:
    def __init__(self) -> None:
        self.connected = True
        self.on_frame: Any = None
        self.on_event: Any = None
        self.viewer_url: str | None = None
        self.stream_calls: list[bool] = []
        self.rpc_calls: list[tuple[str, dict[str, Any]]] = []
        self.peek_config: dict[str, Any] = {"view_source": "main", "camera_mode": "game_camera"}
        self._session_info: dict[str, Any] = {
            "project_name": "Godot LiveMCP Demo",
            "godot_version": "4.7.2.stable",
            "renderer": "gl_compatibility",
            "headless": False,
            "connected": True,
        }

    @property
    def is_connected(self) -> bool:
        return self.connected

    @property
    def session_info(self) -> dict[str, Any] | None:
        return dict(self._session_info)

    def set_frame_callback(self, cb: Any) -> None:
        self.on_frame = cb

    def set_event_callback(self, cb: Any) -> None:
        self.on_event = cb

    def set_viewer_url(self, url: str | None) -> None:
        self.viewer_url = url

    def get_process_logs(self, since_id: int = 0) -> list[dict[str, Any]]:
        return []

    async def set_stream_enabled(
        self,
        enabled: bool,
        fps: int = 15,
        jpeg_quality: float = 0.75,
    ) -> None:
        self.stream_calls.append(bool(enabled))

    async def rpc(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        timeout: float = 10.0,
    ) -> dict[str, Any]:
        payload = dict(params or {})
        self.rpc_calls.append((method, payload))
        if method == "view.set_peek":
            self.peek_config.update(payload)
            return {
                "ok": True,
                "peek_active": True,
                "human_peek_config": dict(self.peek_config),
                "effective_config": dict(self.peek_config),
            }
        if method == "view.clear_peek":
            self.peek_config = {"view_source": "main", "camera_mode": "game_camera"}
            return {
                "ok": True,
                "peek_active": False,
                "effective_config": dict(self.peek_config),
            }
        if method == "telemetry.snapshot":
            return {
                "physics_tick": 240,
                "timestamp_ms": 1_700_000_001_000,
                "performance": {
                    "FPS": 60.0,
                    "TIME_PROCESS": 0.0164,
                    "TIME_PHYSICS_PROCESS": 0.0021,
                    "MEMORY_STATIC": 48 * 1024 * 1024,
                    "RENDER_TOTAL_DRAW_CALLS_IN_FRAME": 42,
                    "PHYSICS_3D_ACTIVE_OBJECTS": 14,
                    "PHYSICS_2D_ACTIVE_OBJECTS": 0,
                },
                "custom_monitors": {},
                "custom_providers": {
                    "/root/Main3D/Player": {
                        "position": {"x": 1.25, "y": 0.5, "z": -2.4},
                        "velocity": {"x": 0.0, "y": 0.0, "z": 0.0},
                        "on_floor": True,
                        "stamina": 100.0,
                    }
                },
            }
        if method == "logs.get":
            return {
                "engine_logger": True,
                "last_id": 2,
                "entries": [
                    {
                        "id": 1,
                        "timestamp_ms": 1_700_000_000_100,
                        "level": "info",
                        "message": "Demo 3D arena initialized",
                        "function": "_ready",
                        "file": "res://demo/main_3d.gd",
                        "line": 18,
                    },
                    {
                        "id": 2,
                        "timestamp_ms": 1_700_000_000_200,
                        "level": "warning",
                        "message": "Sample warning for filter check",
                        "function": "_physics_process",
                        "file": "res://demo/player_3d.gd",
                        "line": 44,
                    },
                ],
            }
        return {"ok": True}


async def test_viewer_live_stream_pause_peek_snapshot_and_clip(
    godot_bin: Path,
    repo_root: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _isolate_sessions_dir(monkeypatch, tmp_path)
    config = ServerConfig(viewer_port=0)
    frame_buffer = FrameRingBuffer(
        max_frames=config.ring_buffer_frames,
        max_bytes=config.ring_buffer_max_bytes,
    )
    pause_gate = PauseGate()
    session = GodotSessionManager(config, frame_buffer)
    web_server = ViewerWebServer(config, session, frame_buffer, pause_gate)
    mcp = create_mcp_server(session, web_server, frame_buffer, pause_gate)

    managed_pid: int | None = None
    await web_server.start()
    try:
        info = await session.launch(
            project_path=str(repo_root),
            scene="res://demo/main_3d.tscn",
            godot_path=str(godot_bin),
            headless=False,
        )
        managed_pid = session.managed_pid
        assert info["headless"] is False

        async with async_playwright() as p:
            browser = await p.chromium.launch(channel="chrome", headless=True)
            context = await browser.new_context(
                viewport={"width": 1280, "height": 800},
                accept_downloads=True,
            )
            page = await context.new_page()
            try:
                await page.goto(web_server.viewer_url, wait_until="domcontentloaded")

                # Token must be stripped from the visible address bar.
                parsed = urlparse(page.url)
                assert "token=" not in parsed.query

                # Wait for live status badge and non-blank rendered canvas pixels.
                await page.wait_for_function(
                    """() => {
                        const badge = document.querySelector('#status-badge');
                        return badge && /LIVE|AGENT DRIVING/i.test(badge.textContent || '');
                    }""",
                    timeout=12_000,
                )

                await page.wait_for_function(
                    """() => {
                        const c = document.querySelector('#viewport-canvas');
                        if (!c || c.width < 160 || c.height < 120) return false;
                        return c.dataset.hasFrame === 'true';
                    }""",
                    timeout=12_000,
                )

                data_url = await page.evaluate(
                    "() => document.querySelector('#viewport-canvas').toDataURL('image/png')"
                )
                assert data_url.startswith("data:image/png;base64,")
                png_bytes = base64.b64decode(data_url.split(",", 1)[1])
                with Image.open(io.BytesIO(png_bytes)) as img:
                    rgb = img.convert("RGB")
                    stat = ImageStat.Stat(rgb)
                    avg_stddev = sum(stat.stddev) / len(stat.stddev)
                    assert avg_stddev > 1.0, f"Canvas frame looks blank: stddev={stat.stddev}"

                # Trigger MCP calls and verify Activity feed renders them.
                await mcp.call_tool("godot_list_actions", {})
                await mcp.call_tool("godot_telemetry", {})
                await page.wait_for_function(
                    """() => {
                        const list = document.querySelector('#activity-list');
                        return list && list.textContent.includes('godot_telemetry');
                    }""",
                    timeout=8_000,
                )

                # Pause Agent toggle -> badge switches to PAUSED BY YOU, godot_input blocked.
                pause_btn = page.locator("#btn-pause")
                await pause_btn.click()
                await page.wait_for_function(
                    """() => {
                        const badge = document.querySelector('#status-badge');
                        return badge && badge.textContent.includes('PAUSED BY YOU');
                    }""",
                    timeout=6_000,
                )
                assert await pause_btn.get_attribute("aria-pressed") == "true"

                blocked_res = await mcp.call_tool(
                    "godot_input",
                    {"kind": "action", "action": "move_forward", "mode": "tap", "duration_ticks": 2},
                )
                blocked_blocks = blocked_res.content if hasattr(blocked_res, "content") else blocked_res
                blocked_payload = json.loads(blocked_blocks[0].text)
                assert blocked_payload["status"] == "paused_by_user"

                # Resume Agent -> badge returns to LIVE, godot_input works again.
                await pause_btn.click()
                await page.wait_for_function(
                    """() => {
                        const badge = document.querySelector('#status-badge');
                        return badge && /LIVE|AGENT DRIVING/i.test(badge.textContent || '');
                    }""",
                    timeout=6_000,
                )
                assert await pause_btn.get_attribute("aria-pressed") == "false"

                # Quick Camera Peek: Detached 3D + 9:16 portrait -> Return to Agent View appears.
                await page.locator('[data-view-source="detached_3d"]').click()
                await page.locator('[data-aspect="portrait_md"]').click()

                return_btn = page.locator("#btn-return-agent")
                await return_btn.wait_for(state="visible", timeout=6_000)

                # Wait for 540x960 portrait frame to arrive on the canvas.
                await page.wait_for_function(
                    """() => {
                        const c = document.querySelector('#viewport-canvas');
                        return c && c.width === 540 && c.height === 960;
                    }""",
                    timeout=10_000,
                )

                # Click orbit preset and perform pointer drag + wheel zoom on canvas.
                await page.locator('[data-orbit-preset="side_right"]').click()
                box = await page.locator("#viewport-canvas").bounding_box()
                assert box is not None
                cx = box["x"] + box["width"] / 2
                cy = box["y"] + box["height"] / 2
                await page.mouse.move(cx, cy)
                await page.mouse.down()
                await page.mouse.move(cx + 45, cy - 18, steps=4)
                await page.mouse.up()
                await page.mouse.wheel(0, -120)
                await asyncio.sleep(0.15)

                # Save Snapshot download -> valid JPEG.
                async with page.expect_download(timeout=10_000) as snap_dl_info:
                    await page.locator("#btn-snapshot").click()
                snap_dl = await snap_dl_info.value
                snap_path = tmp_path / "snapshot.jpg"
                await snap_dl.save_as(str(snap_path))
                snap_bytes = snap_path.read_bytes()
                assert snap_bytes[:2] == b"\xff\xd8"
                with Image.open(io.BytesIO(snap_bytes)) as snap_img:
                    assert snap_img.format == "JPEG"
                    assert snap_img.size[0] >= 160

                # Record Clip: start -> wait 0.55s -> stop -> valid animated WebP download.
                record_btn = page.locator("#btn-record")
                await record_btn.click()
                await page.wait_for_function(
                    "() => document.querySelector('#btn-record').getAttribute('aria-pressed') === 'true'",
                    timeout=5_000,
                )
                await asyncio.sleep(0.6)
                async with page.expect_download(timeout=12_000) as clip_dl_info:
                    await record_btn.click()
                clip_dl = await clip_dl_info.value
                clip_path = tmp_path / "clip.webp"
                await clip_dl.save_as(str(clip_path))
                clip_bytes = clip_path.read_bytes()
                assert clip_bytes[:4] == b"RIFF"
                assert clip_bytes[8:12] == b"WEBP"
                with Image.open(io.BytesIO(clip_bytes)) as clip_img:
                    assert clip_img.format == "WEBP"
                    assert clip_img.size[0] >= 160

                # Return to Agent View hides button and restores main view.
                await return_btn.click()
                await return_btn.wait_for(state="hidden", timeout=6_000)
                assert pause_gate.peek_active is False

                # Keyboard navigation across Inspector tabs (Activity -> Telemetry -> Logs -> Activity).
                tab_activity = page.locator("#tab-activity")
                tab_telemetry = page.locator("#tab-telemetry")
                tab_logs = page.locator("#tab-logs")
                await tab_activity.focus()
                await page.keyboard.press("ArrowRight")
                assert await tab_telemetry.get_attribute("aria-selected") == "true"
                await page.locator("#panel-telemetry").wait_for(state="visible", timeout=4_000)
                await page.wait_for_function(
                    """() => {
                        const panel = document.querySelector('#panel-telemetry');
                        return panel && panel.textContent.includes('Player');
                    }""",
                    timeout=8_000,
                )

                await page.keyboard.press("ArrowRight")
                assert await tab_logs.get_attribute("aria-selected") == "true"
                await page.locator("#panel-logs").wait_for(state="visible", timeout=4_000)

                # Push a live log event and verify Logs tab renders and custom listbox filters it.
                web_server.broadcast_event(
                    {
                        "method": "event.log",
                        "params": {
                            "id": 9001,
                            "timestamp_ms": int(time.time() * 1000),
                            "level": "warning",
                            "message": "Viewer live warning check",
                            "file": "res://demo/main_3d.gd",
                            "line": 12,
                        },
                    }
                )
                await page.wait_for_function(
                    """() => {
                        const list = document.querySelector('#log-list');
                        return list && list.textContent.includes('Viewer live warning check');
                    }""",
                    timeout=5_000,
                )

                # Keyboard operate custom ARIA listbox filter (zero native <select>).
                assert await page.locator("select").count() == 0
                filter_trigger = page.locator("#log-level-trigger")
                await filter_trigger.focus()
                await page.keyboard.press("Enter")
                assert await filter_trigger.get_attribute("aria-expanded") == "true"
                await page.locator("#log-level-listbox").wait_for(state="visible", timeout=3_000)
                await page.keyboard.press("Escape")
                assert await filter_trigger.get_attribute("aria-expanded") == "false"

                # Home returns to Activity tab, End jumps to Logs tab.
                await tab_logs.focus()
                await page.keyboard.press("Home")
                assert await tab_activity.get_attribute("aria-selected") == "true"
                await page.keyboard.press("End")
                assert await tab_logs.get_attribute("aria-selected") == "true"

                # Optional screenshot capture for visual inspection.
                shot_dir_env = os.environ.get("GODOT_LIVEMCP_SCREENSHOT_DIR", "").strip()
                if shot_dir_env:
                    shot_dir = Path(shot_dir_env)
                    shot_dir.mkdir(parents=True, exist_ok=True)
                    await tab_activity.click()
                    await page.screenshot(path=str(shot_dir / "viewer_live_desktop_1280x800.png"), full_page=False)
                    await tab_telemetry.click()
                    await page.locator('[data-view-source="detached_3d"]').click()
                    await page.locator("#btn-return-agent").wait_for(state="visible", timeout=5_000)
                    await asyncio.sleep(0.25)
                    await page.screenshot(path=str(shot_dir / "viewer_peek_telemetry_1280x800.png"), full_page=False)
                    await return_btn.click()
                    await return_btn.wait_for(state="hidden", timeout=5_000)
                    await tab_activity.click()
                    await page.set_viewport_size({"width": 375, "height": 812})
                    await asyncio.sleep(0.2)
                    await page.screenshot(path=str(shot_dir / "viewer_live_mobile_375x812.png"), full_page=True)
            finally:
                await context.close()
                await browser.close()
    finally:
        await session.stop(force_kill=False)
        await web_server.stop()
        assert _wait_for_pid_exit(managed_pid, timeout=5.0), "Godot process did not exit cleanly"


async def test_viewer_ui_accessibility_and_layout_gates() -> None:
    """Browser-rendered verification gates in real Chrome: mobile-first, responsive,
    target-size (WCAG 2.5.8), state contrast (WCAG AA), keyboard operability,
    reduced motion, overflow/overlap, ARIA semantics, and slop-tell checks."""
    config = ServerConfig(viewer_port=0)
    frame_buffer = FrameRingBuffer()
    pause_gate = PauseGate()
    session = _StubSessionManager()
    web_server = ViewerWebServer(config, session, frame_buffer, pause_gate)  # type: ignore[arg-type]
    await web_server.start()

    try:
        frame = _make_synthetic_frame(
            1,
            width=640,
            height=360,
            active_actions=["move_forward", "sprint"],
        )
        frame_buffer.push(frame)
        web_server.record_activity("godot_look", "jpeg_quality=0.75", 18.4, "ok")
        web_server.record_activity("godot_input", "action=move_forward", 42.1, "ok")

        async with async_playwright() as p:
            browser = await p.chromium.launch(channel="chrome", headless=True)
            try:
                # 1. Mobile-first gate: strip every width @media/@container rule and render at 320px.
                for scale in (1.0, 1.25):
                    page = await browser.new_page(viewport={"width": 320, "height": 568})
                    await page.goto(web_server.viewer_url, wait_until="networkidle")
                    await page.wait_for_function(
                        "() => document.querySelector('#status-badge').dataset.state !== 'connecting'",
                        timeout=5_000,
                    )
                    if scale != 1.0:
                        await page.add_style_tag(content=f"html{{font-size:{16 * scale}px}}")
                    await page.add_style_tag(content="html,body{overflow-x:visible!important}")
                    overflow_info = await page.evaluate(
                        """() => {
                            for (const sheet of document.styleSheets) {
                                let rules;
                                try { rules = sheet.cssRules; } catch { continue; }
                                for (let i = rules.length - 1; i >= 0; i--) {
                                    const r = rules[i];
                                    if (r.type === CSSRule.MEDIA_RULE) {
                                        const q = r.conditionText || r.media?.mediaText || '';
                                        if (/prefers-reduced-motion|print|forced-colors/.test(q)) continue;
                                        sheet.deleteRule(i);
                                    }
                                }
                            }
                            document.documentElement.offsetHeight;
                            return {
                                scrollWidth: document.documentElement.scrollWidth,
                                clientWidth: document.documentElement.clientWidth
                            };
                        }"""
                    )
                    await page.close()
                    assert overflow_info["scrollWidth"] <= overflow_info["clientWidth"] + 1, (
                        f"Mobile-first base overflow at 320px (scale={scale}): {overflow_info}"
                    )

                # 2. Responsive + overflow + control-overlap gate across widths & 1.25x scale.
                for width in (280, 320, 375, 414, 768, 1280):
                    for scale in (1.0, 1.25):
                        page = await browser.new_page(viewport={"width": width, "height": 812})
                        await page.goto(web_server.viewer_url, wait_until="networkidle")
                        await page.wait_for_timeout(150)
                        if scale != 1.0:
                            await page.add_style_tag(content=f"html{{font-size:{16 * scale}px}}")
                        await page.add_style_tag(content="html,body{overflow-x:visible!important}")
                        audit = await page.evaluate(
                            """() => {
                                const de = document.documentElement;
                                const overflowX = Math.max(0, de.scrollWidth - de.clientWidth);
                                const vis = (el) => {
                                    const cs = getComputedStyle(el);
                                    if (cs.display === 'none' || cs.visibility === 'hidden' || Number(cs.opacity) === 0) return false;
                                    const r = el.getBoundingClientRect();
                                    return r.width > 0 && r.height > 0;
                                };
                                const controls = [...document.querySelectorAll('a[href],button,[role="tab"],[role="radio"],[role="option"]')]
                                    .filter(el => vis(el) && !el.disabled && !el.classList.contains('skip-link'))
                                    .map(el => ({
                                        label: (el.id || el.textContent || '').trim().slice(0, 30),
                                        el,
                                        r: el.getBoundingClientRect(),
                                    }));
                                const overlaps = [];
                                for (let i = 0; i < controls.length; i++) {
                                    for (let j = i + 1; j < controls.length; j++) {
                                        const a = controls[i], b = controls[j];
                                        if (a.el.contains(b.el) || b.el.contains(a.el)) continue;
                                        const w = Math.min(a.r.right, b.r.right) - Math.max(a.r.left, b.r.left);
                                        const h = Math.min(a.r.bottom, b.r.bottom) - Math.max(a.r.top, b.r.top);
                                        if (w > 1 && h > 1) {
                                            const area = w * h;
                                            const smaller = Math.min(a.r.width * a.r.height, b.r.width * b.r.height);
                                            if (smaller > 0 && area / smaller > 0.25) {
                                                overlaps.push(`${a.label} overlaps ${b.label}`);
                                            }
                                        }
                                    }
                                }
                                return { overflowX, overlaps };
                            }"""
                        )
                        await page.close()
                        assert audit["overflowX"] <= 1, (
                            f"Horizontal overflow +{audit['overflowX']}px at {width}px scale={scale}"
                        )
                        assert not audit["overlaps"], (
                            f"Overlapping controls at {width}px scale={scale}: {audit['overlaps']}"
                        )

                # 3. Target size (WCAG 2.5.8 >= 24x24), state contrast (default/hover/focus),
                #    keyboard focus ring, ARIA semantics, and slop-tells at desktop & mobile.
                for vp_width, vp_height in ((1280, 800), (375, 812)):
                    page = await browser.new_page(viewport={"width": vp_width, "height": vp_height})
                    await page.goto(web_server.viewer_url, wait_until="networkidle")
                    web_server.broadcast_frame(encode_gav1(frame))
                    await page.wait_for_timeout(200)
                    await page.add_style_tag(content="*{transition:none!important;animation:none!important}")

                    # Target size >= 24x24.
                    undersized = await page.evaluate(
                        """() => {
                            const sel = 'button,[role="tab"],[role="radio"],[role="option"],[role="button"]';
                            const bad = [];
                            for (const el of document.querySelectorAll(sel)) {
                                if (el.disabled) continue;
                                const cs = getComputedStyle(el);
                                if (cs.display === 'none' || cs.visibility === 'hidden' || Number(cs.opacity) === 0) continue;
                                const r = el.getBoundingClientRect();
                                if (r.width === 0 || r.height === 0) continue;
                                if (r.width < 24 || r.height < 24) {
                                    bad.push(`${el.id || el.textContent.trim().slice(0, 20)}: ${r.width.toFixed(1)}x${r.height.toFixed(1)}`);
                                }
                            }
                            return bad;
                        }"""
                    )
                    assert not undersized, f"Undersized targets at {vp_width}px: {undersized}"

                    # State-aware WCAG AA contrast in default, hover, and focus.
                    handles = await page.query_selector_all("button:visible, [role='tab']:visible, [role='radio']:visible")
                    assert len(handles) >= 8
                    contrast_fails: list[str] = []
                    for h in handles:
                        for state in ("default", "hover", "focus"):
                            if state == "hover":
                                await h.hover(force=True)
                            elif state == "focus":
                                await h.focus()
                            res = await h.evaluate(
                                """(el) => {
                                    const parseRgba = (c) => {
                                        const m = String(c).match(/rgba?\\(([^)]+)\\)/);
                                        if (!m) return null;
                                        const parts = m[1].split(/[,\\s/]+/).filter(Boolean).map(Number);
                                        return [parts[0], parts[1], parts[2], parts.length > 3 ? parts[3] : 1];
                                    };
                                    const lin = (c) => { c /= 255; return c <= 0.03928 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4; };
                                    const lum = ([r, g, b]) => 0.2126 * lin(r) + 0.7152 * lin(g) + 0.0722 * lin(b);
                                    const effBg = (n) => {
                                        while (n) {
                                            const rgba = parseRgba(getComputedStyle(n).backgroundColor);
                                            if (rgba && rgba[3] > 0.1) return rgba;
                                            n = n.parentElement;
                                        }
                                        return parseRgba(getComputedStyle(document.body).backgroundColor);
                                    };
                                    const cs = getComputedStyle(el);
                                    const fg = parseRgba(cs.color);
                                    const bg = effBg(el);
                                    if (!fg || !bg) return { ok: true };
                                    const l1 = lum(fg), l2 = lum(bg);
                                    const cr = (Math.max(l1, l2) + 0.05) / (Math.min(l1, l2) + 0.05);
                                    const px = parseFloat(cs.fontSize);
                                    const need = px >= 24 ? 3.0 : 4.5;
                                    return {
                                        ok: cr >= need,
                                        cr: Number(cr.toFixed(2)),
                                        need,
                                        label: (el.textContent || el.getAttribute('aria-label') || '').trim().slice(0, 24),
                                    };
                                }"""
                            )
                            await page.mouse.move(0, 0)
                            if state == "focus":
                                await h.evaluate("el => el.blur()")
                            if not res["ok"]:
                                contrast_fails.append(f"{state} {res['label']}: {res['cr']}:1 < {res['need']}")
                    assert not contrast_fails, f"WCAG contrast failures at {vp_width}px: {contrast_fails}"

                    if vp_width == 1280:
                        # Keyboard focus ring + ARIA + slop-tells + intent checks.
                        await page.keyboard.press("Tab")
                        await page.keyboard.press("Tab")
                        focus_check = await page.evaluate(
                            """() => {
                                const el = document.activeElement;
                                if (!el || el === document.body) return { focused: false };
                                const cs = getComputedStyle(el);
                                return {
                                    focused: true,
                                    tag: el.tagName.toLowerCase(),
                                    outlineStyle: cs.outlineStyle,
                                    outlineWidth: cs.outlineWidth,
                                    boxShadow: cs.boxShadow,
                                };
                            }"""
                        )
                        assert focus_check["focused"] is True
                        assert (
                            focus_check["outlineStyle"] != "none"
                            or focus_check["boxShadow"] != "none"
                        ), f"Missing visible focus ring: {focus_check}"

                        # Structural ARIA & slop-tells check.
                        structural = await page.evaluate(
                            """() => {
                                const selects = document.querySelectorAll('select').length;
                                const mains = document.querySelectorAll('main').length;
                                const headers = document.querySelectorAll('header').length;
                                const footers = document.querySelectorAll('footer').length;
                                const h1s = document.querySelectorAll('h1').length;
                                const unnamedButtons = [...document.querySelectorAll('button')].filter(b => {
                                    const label = (b.getAttribute('aria-label') || b.textContent || '').trim();
                                    return !label;
                                }).length;
                                const brokenControls = [...document.querySelectorAll('[aria-controls]')].filter(el => {
                                    return !document.getElementById(el.getAttribute('aria-controls'));
                                }).length;

                                const parseRgb = (c) => {
                                    const m = String(c).match(/rgba?\\(([^)]+)\\)/);
                                    if (!m) return null;
                                    const p = m[1].split(/[,\\s/]+/).filter(Boolean).map(Number);
                                    return p;
                                };
                                const hue = (r, g, b) => {
                                    r /= 255; g /= 255; b /= 255;
                                    const mx = Math.max(r, g, b), mn = Math.min(r, g, b), d = mx - mn;
                                    if (d < 0.04) return -1;
                                    return 1;
                                };
                                const SIDES = ['Top', 'Right', 'Bottom', 'Left'];
                                const oneSided = [];
                                const radii = new Set();
                                const pads = new Set();
                                const neutrals = new Set();
                                let pureBlackText = 0;

                                for (const el of document.querySelectorAll('body *')) {
                                    const r = el.getBoundingClientRect();
                                    const cs = getComputedStyle(el);
                                    if (r.width <= 1 || r.height <= 1 || cs.display === 'none' || cs.visibility === 'hidden') continue;
                                    if (r.width > 40 && r.height > 20) {
                                        const rad = Math.round(parseFloat(cs.borderTopLeftRadius) || 0);
                                        if (rad > 0) radii.add(rad);
                                        const pt = Math.round(parseFloat(cs.paddingTop) || 0);
                                        if (pt > 0) pads.add(pt);
                                    }
                                    const directText = [...el.childNodes].some(n => n.nodeType === 3 && n.textContent.trim().length > 1);
                                    if (directText && cs.color === 'rgb(0, 0, 0)') pureBlackText++;
                                    const bg = parseRgb(cs.backgroundColor);
                                    if (bg && (bg[3] === undefined || bg[3] > 0.9)) {
                                        if (Math.max(bg[0], bg[1], bg[2]) - Math.min(bg[0], bg[1], bg[2]) < 16) {
                                            neutrals.add(`${bg[0]},${bg[1]},${bg[2]}`);
                                        }
                                    }
                                    if (r.width >= 80 && r.height >= 32 && ['DIV','SECTION','ARTICLE','ASIDE','LI','P'].includes(el.tagName)) {
                                        const w = SIDES.map(s => parseFloat(cs[`border${s}Width`]) || 0);
                                        const col = SIDES.map(s => cs[`border${s}Color`]);
                                        const vis = SIDES.map((s, i) => w[i] > 0 && cs[`border${s}Style`] !== 'none' && col[i] !== 'rgba(0, 0, 0, 0)');
                                        const hued = col.map(x => { const v = parseRgb(x); return v ? hue(v[0], v[1], v[2]) !== -1 : false; });
                                        const thick = w.map((x, i) => vis[i] && hued[i] && x >= 2);
                                        if (thick.filter(Boolean).length === 1) {
                                            const idx = thick.indexOf(true);
                                            if (w.filter((_, j) => j !== idx).every(x => x <= 1)) {
                                                oneSided.push(el.tagName + '#' + el.id);
                                            }
                                        }
                                    }
                                }

                                const ns = [...neutrals].map(s => s.split(',').map(Number));
                                const dupNeutrals = [];
                                for (let i = 0; i < ns.length; i++) {
                                    for (let j = i + 1; j < ns.length; j++) {
                                        const d = Math.abs(ns[i][0]-ns[j][0]) + Math.abs(ns[i][1]-ns[j][1]) + Math.abs(ns[i][2]-ns[j][2]);
                                        if (d > 0 && d <= 9) dupNeutrals.push([ns[i], ns[j]]);
                                    }
                                }

                                return {
                                    selects, mains, headers, footers, h1s, unnamedButtons, brokenControls,
                                    oneSided, radiiCount: radii.size, padsCount: pads.size, pureBlackText, dupNeutrals
                                };
                            }"""
                        )
                        assert structural["selects"] == 0
                        assert structural["mains"] == 1
                        assert structural["headers"] == 1
                        assert structural["footers"] == 1
                        assert structural["h1s"] == 1
                        assert structural["unnamedButtons"] == 0
                        assert structural["brokenControls"] == 0
                        assert not structural["oneSided"], f"One-sided colored borders: {structural['oneSided']}"
                        assert structural["radiiCount"] >= 2, "Single-radius monotony detected"
                        assert structural["padsCount"] >= 2, "Flat spacing monotony detected"
                        assert structural["pureBlackText"] == 0
                        assert not structural["dupNeutrals"], f"Near-duplicate neutrals: {structural['dupNeutrals']}"

                        # Custom listbox keyboard parity (Arrows, Home, End, typeahead, Enter, Escape).
                        await page.locator("#tab-logs").click()
                        trigger = page.locator("#log-level-trigger")
                        await trigger.focus()
                        await page.keyboard.press("ArrowDown")
                        assert await trigger.get_attribute("aria-expanded") == "true"
                        await page.keyboard.press("e")  # typeahead -> Error
                        await page.keyboard.press("Enter")
                        assert await trigger.get_attribute("aria-expanded") == "false"
                        assert "Error" in (await trigger.text_content() or "")
                        await page.keyboard.press("Space")
                        assert await trigger.get_attribute("aria-expanded") == "true"
                        await page.keyboard.press("Home")
                        await page.keyboard.press("Enter")
                        assert "All" in (await trigger.text_content() or "")

                    await page.close()

                # 4. Reduced motion gate: animations/transitions stop and zero elements vanish.
                async def _snapshot_motion(mode: str) -> dict[str, Any]:
                    pg = await browser.new_page(
                        viewport={"width": 1280, "height": 800},
                        reduced_motion=mode,  # type: ignore[arg-type]
                    )
                    await pg.goto(web_server.viewer_url, wait_until="networkidle")
                    await pg.wait_for_timeout(150)
                    snap = await pg.evaluate(
                        """() => {
                            let hasPolicy = false;
                            for (const sheet of document.styleSheets) {
                                let rules;
                                try { rules = sheet.cssRules; } catch { continue; }
                                for (const r of rules) {
                                    if (r.media && String(r.media.mediaText).includes('prefers-reduced-motion')) {
                                        hasPolicy = true;
                                    }
                                }
                            }
                            const visibleIds = [];
                            const moving = [];
                            const els = [...document.querySelectorAll('body *')];
                            els.forEach((el, idx) => {
                                const cs = getComputedStyle(el);
                                const r = el.getBoundingClientRect();
                                const shown = cs.display !== 'none' && cs.visibility !== 'hidden' && Number(cs.opacity) > 0.05 && r.width > 0 && r.height > 0;
                                if (shown) visibleIds.push(idx);
                                const animDur = Math.max(...String(cs.animationDuration).split(',').map(s => parseFloat(s) * (s.includes('ms') ? 0.001 : 1) || 0));
                                const transDur = Math.max(...String(cs.transitionDuration).split(',').map(s => parseFloat(s) * (s.includes('ms') ? 0.001 : 1) || 0));
                                if (shown && cs.animationName !== 'none' && animDur > 0.05) {
                                    moving.push(`anim:${el.tagName}#${el.id}:${animDur}`);
                                }
                                if (shown && cs.transitionProperty !== 'none' && transDur > 0.05) {
                                    moving.push(`trans:${el.tagName}#${el.id}:${transDur}`);
                                }
                            });
                            return { hasPolicy, visibleCount: visibleIds.length, moving };
                        }"""
                    )
                    await pg.close()
                    return snap

                normal_snap = await _snapshot_motion("no-preference")
                reduced_snap = await _snapshot_motion("reduce")
                assert normal_snap["hasPolicy"] is True
                assert not reduced_snap["moving"], f"Elements still animating under reduce: {reduced_snap['moving']}"
                assert reduced_snap["visibleCount"] >= normal_snap["visibleCount"]
            finally:
                await browser.close()
    finally:
        await web_server.stop()


async def test_server_recording_and_activity_feed_protocol() -> None:
    config = ServerConfig(viewer_port=0, clip_fps=10, clip_max_seconds=2)
    frame_buffer = FrameRingBuffer()
    pause_gate = PauseGate()
    session = _StubSessionManager()
    web_server = ViewerWebServer(config, session, frame_buffer, pause_gate)  # type: ignore[arg-type]
    await web_server.start()

    base = f"http://127.0.0.1:{web_server.port}"
    token = web_server.viewer_token
    try:
        entry = web_server.record_activity("godot_look", "jpeg_quality=0.8", 12.5, "ok")
        assert entry["tool"] == "godot_look"
        assert entry["status"] == "ok"

        async with aiohttp.ClientSession() as client:
            async with client.ws_connect(
                f"{base}/ws/viewer?token={token}",
                headers={"Origin": base},
            ) as ws:
                auth_ok = await asyncio.wait_for(ws.receive_json(), timeout=2.0)
                assert auth_ok["type"] == "auth_ok"
                assert len(auth_ok["activity"]) == 1
                assert auth_ok["activity"][0]["tool"] == "godot_look"

                await ws.send_json({"type": "record_start"})
                rec_started = await asyncio.wait_for(ws.receive_json(), timeout=2.0)
                assert rec_started["type"] == "event"
                assert rec_started["event"]["method"] == "event.recording_status"
                assert rec_started["event"]["params"]["recording"] is True

                for idx in range(1, 4):
                    frame = _make_synthetic_frame(idx, accent=(20 * idx, 160, 180))
                    frame_buffer.push(frame)
                    web_server.broadcast_frame(encode_gav1(frame))
                    await asyncio.sleep(0.12)

                await ws.send_json({"type": "record_stop"})
                rec_stopped: dict[str, Any] | None = None
                deadline = asyncio.get_running_loop().time() + 2.0
                while asyncio.get_running_loop().time() < deadline:
                    msg = await asyncio.wait_for(ws.receive(), timeout=2.0)
                    if msg.type == aiohttp.WSMsgType.TEXT:
                        parsed = json.loads(msg.data)
                        if (
                            parsed.get("type") == "event"
                            and parsed.get("event", {}).get("method") == "event.recording_status"
                            and parsed["event"]["params"].get("recording") is False
                        ):
                            rec_stopped = parsed["event"]["params"]
                            break
                assert rec_stopped is not None
                assert rec_stopped["frame_count"] >= 2

            async with client.post(
                f"{base}/api/clip",
                headers={"Authorization": f"Bearer {token}"},
                json={"format": "webp", "use_recording": True},
            ) as resp:
                assert resp.status == 200
                assert resp.content_type == "image/webp"
                data = await resp.read()
                assert data[:4] == b"RIFF"
                assert data[8:12] == b"WEBP"
    finally:
        await web_server.stop()


async def test_open_in_browser_app_window_and_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    config = ServerConfig(viewer_port=0)
    frame_buffer = FrameRingBuffer()
    pause_gate = PauseGate()
    session = _StubSessionManager()
    web_server = ViewerWebServer(config, session, frame_buffer, pause_gate)  # type: ignore[arg-type]
    await web_server.start()
    try:
        launched: list[list[str]] = []

        def fake_popen(cmd: list[str], **_kwargs: Any) -> Any:
            launched.append(cmd)
            return object()

        monkeypatch.setattr("godot_livemcp.web_server._find_app_browser", lambda: Path("C:/Fake/chrome.exe"))
        monkeypatch.setattr("godot_livemcp.web_server.subprocess.Popen", fake_popen)
        res_app = web_server.open_in_browser()
        assert res_app["opened"] is True
        assert res_app["method"] == "app_window"
        assert res_app["url"] == web_server.viewer_public_url
        assert launched and launched[0][1].startswith(f"--app={web_server.viewer_public_url}?code=")
        assert web_server.viewer_token not in launched[0][1]

        opened_urls: list[str] = []
        monkeypatch.setattr("godot_livemcp.web_server._find_app_browser", lambda: None)
        monkeypatch.setattr(
            "godot_livemcp.web_server.webbrowser.open",
            lambda url, new=1: opened_urls.append(url) or True,
        )
        res_fb = web_server.open_in_browser()
        assert res_fb["opened"] is True
        assert res_fb["method"] == "webbrowser"
        assert res_fb["url"] == web_server.viewer_public_url
        assert len(opened_urls) == 1
        assert opened_urls[0].startswith(f"{web_server.viewer_public_url}?code=")
        assert web_server.viewer_token not in opened_urls[0]
    finally:
        await web_server.stop()


async def test_viewer_mobile_listbox_unclipped_headless_reset_and_peek_error_rollback() -> None:
    """Covers Round 1 review fixes:
    1. Open ARIA listbox in empty Logs panel is unclipped at mobile 375px.
    2. event.session_info(connected=False) clears HEADLESS badge and notice.
    3. WS error response to camera_peek rolls back peek state and renders error alert icon.
    """
    config = ServerConfig(viewer_port=0)
    frame_buffer = FrameRingBuffer()
    pause_gate = PauseGate()
    session = _StubSessionManager()
    session._session_info["headless"] = True
    web_server = ViewerWebServer(config, session, frame_buffer, pause_gate)  # type: ignore[arg-type]

    # Empty logs stub so Logs panel starts with 0 entries.
    orig_rpc = session.rpc

    async def empty_logs_rpc(
        method: str,
        params: dict[str, Any] | None = None,
        timeout: float = 10.0,
    ) -> dict[str, Any]:
        if method == "logs.get":
            return {"engine_logger": True, "last_id": 0, "entries": []}
        return await orig_rpc(method, params, timeout=timeout)

    session.rpc = empty_logs_rpc  # type: ignore[method-assign]

    await web_server.start()
    try:
        async with async_playwright() as p:
            browser = await p.chromium.launch(channel="chrome", headless=True)
            page = await browser.new_page(viewport={"width": 375, "height": 812})
            try:
                await page.goto(web_server.viewer_url, wait_until="networkidle")

                # Initially connected in headless mode -> HEADLESS badge + stage notice visible.
                await page.wait_for_function(
                    """() => {
                        const badge = document.querySelector('#status-badge');
                        return badge && badge.textContent.includes('HEADLESS');
                    }""",
                    timeout=5_000,
                )
                assert await page.locator("#stage-notice").is_visible()

                # 1. Open custom ARIA listbox in EMPTY Logs panel at mobile 375px -> all options unclipped.
                await page.locator("#tab-logs").click()
                await page.locator("#logs-empty").wait_for(state="visible", timeout=3_000)
                await page.locator("#log-level-trigger").click()
                await page.locator("#log-level-listbox").wait_for(state="visible", timeout=3_000)
                await page.locator("#log-level-listbox").scroll_into_view_if_needed()

                clip_report = await page.evaluate(
                    """() => {
                        const menu = document.querySelector('#log-level-listbox');
                        const opts = [...menu.querySelectorAll('[role="option"]')];
                        const vw = document.documentElement.clientWidth;
                        const clipped = [];
                        for (const opt of opts) {
                            const r = opt.getBoundingClientRect();
                            if (r.width <= 0 || r.height <= 0) {
                                clipped.push(opt.id + ': zero size');
                                continue;
                            }
                            if (r.left < 0 || r.right > vw + 1) {
                                clipped.push(`${opt.id}: horizontal bounds [${r.left}, ${r.right}] vs ${vw}`);
                                continue;
                            }
                            for (let a = menu.parentElement; a && a !== document.body; a = a.parentElement) {
                                const cs = getComputedStyle(a);
                                const clipsY = ['hidden', 'clip', 'auto', 'scroll'].includes(cs.overflowY);
                                const clipsX = ['hidden', 'clip', 'auto', 'scroll'].includes(cs.overflowX);
                                const ar = a.getBoundingClientRect();
                                if (clipsY && (r.bottom > ar.bottom + 1 || r.top < ar.top - 1)) {
                                    clipped.push(`${opt.id}: clipped vertically by ${a.className}`);
                                }
                                if (clipsX && (r.right > ar.right + 1 || r.left < ar.left - 1)) {
                                    clipped.push(`${opt.id}: clipped horizontally by ${a.className}`);
                                }
                            }
                            const cx = r.left + r.width / 2;
                            const cy = r.top + r.height / 2;
                            const hit = document.elementFromPoint(cx, cy);
                            if (!hit || (hit !== opt && !opt.contains(hit))) {
                                clipped.push(`${opt.id}: obscured at center by ${hit ? hit.tagName + '#' + hit.id : 'none'}`);
                            }
                        }
                        return { optionCount: opts.length, clipped };
                    }"""
                )
                assert clip_report["optionCount"] == 4
                assert not clip_report["clipped"], f"Listbox options clipped on mobile 375px: {clip_report['clipped']}"
                await page.keyboard.press("Escape")

                # 2. event.session_info(connected=False) clears HEADLESS badge and stale notice.
                session.connected = False
                web_server.broadcast_event(
                    {
                        "method": "event.session_info",
                        "params": {"connected": False},
                    }
                )
                await page.wait_for_function(
                    """() => {
                        const badge = document.querySelector('#status-badge');
                        return badge && badge.textContent.includes('WAITING FOR GODOT') && badge.dataset.state !== 'headless';
                    }""",
                    timeout=5_000,
                )
                assert await page.locator("#stage-notice").is_hidden()
                assert "waiting" in (await page.locator("#footer-session").text_content() or "").lower()

                # 3. camera_peek while disconnected returns WS error -> rolls back peek state & shows alert icon.
                await page.locator('[data-view-source="detached_3d"]').click()
                await page.locator("#viewer-toast").wait_for(state="visible", timeout=5_000)
                assert await page.locator("#viewer-toast").get_attribute("data-tone") == "error"
                assert await page.locator("#viewer-toast-icon-error").is_visible()
                assert await page.locator("#viewer-toast-icon-ok").is_hidden()
                assert await page.locator("#btn-return-agent").is_hidden()
                assert await page.locator("#peek-indicator").is_hidden()
                assert await page.locator('[data-view-source="main"]').get_attribute("aria-checked") == "true"
                assert await page.locator('[data-view-source="detached_3d"]').get_attribute("aria-checked") == "false"
            finally:
                await browser.close()
    finally:
        await web_server.stop()


async def test_viewer_session_info_clears_peek_and_stale_canvas_frame() -> None:
    config = ServerConfig(viewer_port=0)
    frame_buffer = FrameRingBuffer()
    pause_gate = PauseGate()
    session = _StubSessionManager()
    session._session_info["headless"] = False
    web_server = ViewerWebServer(config, session, frame_buffer, pause_gate)  # type: ignore[arg-type]

    await web_server.start()
    try:
        async with async_playwright() as p:
            browser = await p.chromium.launch(channel="chrome", headless=True)
            page = await browser.new_page(viewport={"width": 1280, "height": 800})
            try:
                await page.goto(web_server.viewer_url, wait_until="networkidle")
                web_server.broadcast_frame(encode_gav1(_make_synthetic_frame(1)))
                await page.wait_for_function(
                    "() => document.querySelector('#viewport-canvas').dataset.hasFrame === 'true'",
                    timeout=5_000,
                )
                await page.locator('[data-view-source="detached_3d"]').click()
                await page.locator("#btn-return-agent").wait_for(state="visible", timeout=5_000)
                assert pause_gate.peek_active is True

                # Transition windowed -> headless via event.session_info clears peek and stale canvas flag.
                web_server.broadcast_event(
                    {
                        "method": "event.session_info",
                        "params": {
                            "connected": True,
                            "headless": True,
                            "project_name": "Headless Demo",
                            "renderer": "headless",
                            "godot_version": "4.7.2.stable",
                        },
                    }
                )
                await page.wait_for_function(
                    """() => {
                        const c = document.querySelector('#viewport-canvas');
                        const ret = document.querySelector('#btn-return-agent');
                        const badge = document.querySelector('#status-badge');
                        return c && c.dataset.hasFrame === 'false' && ret.hidden === true && badge.textContent.includes('HEADLESS');
                    }""",
                    timeout=5_000,
                )
                assert pause_gate.peek_active is False
                assert await page.locator("#peek-indicator").is_hidden()
                assert await page.locator("#stage-empty").is_visible()

                # Switching back to windowed before the next frame must stay on empty state (not stale canvas).
                web_server.broadcast_event(
                    {
                        "method": "event.session_info",
                        "params": {
                            "connected": True,
                            "headless": False,
                            "project_name": "Windowed Demo",
                            "renderer": "gl_compatibility",
                            "godot_version": "4.7.2.stable",
                        },
                    }
                )
                await page.wait_for_function(
                    "() => document.querySelector('#stage-heading').textContent.includes('Starting stream')",
                    timeout=5_000,
                )
                assert await page.evaluate("() => document.querySelector('#viewport-canvas').dataset.hasFrame") == "false"
            finally:
                await browser.close()
    finally:
        await web_server.stop()

