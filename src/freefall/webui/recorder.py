"""ARTEMIS-inspired strided frame streamer and MP4 session recorder.

Watches Freefall's existing `FrameRing` without duplicating screen capture,
emits every Nth frame (`frame_stride`) over a callback (WebSocket), optionally
draws a subtle red action marker overlay (without mutating the original Frame),
saves frames + JSONL metadata during the run, and encodes `session.mp4` via
`ffmpeg` when the session ends.
"""

from __future__ import annotations

import asyncio
import base64
import io
import json
import re
import shutil
import subprocess
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from ..typed_text import scrub_obj
from ..types import Frame

_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def is_valid_session_id(session_id: str) -> bool:
    return bool(isinstance(session_id, str) and _SESSION_ID_RE.fullmatch(session_id))


def _render_overlay(jpeg_bytes: bytes, label: str, x: int | None, y: int | None) -> bytes:
    """Draw a subtle action badge / crosshair onto a copy of the frame JPEG."""
    try:
        from PIL import Image, ImageDraw
    except Exception:
        return jpeg_bytes
    try:
        with Image.open(io.BytesIO(jpeg_bytes)) as img:
            canvas = img.convert("RGB")
            draw = ImageDraw.Draw(canvas)
            w, h = canvas.size
            if x is not None and y is not None and 0 <= x < w and 0 <= y < h:
                r = 16
                draw.ellipse((x - r, y - r, x + r, y + r), outline=(248, 113, 113), width=3)
                draw.ellipse((x - 4, y - 4, x + 4, y + 4), fill=(248, 113, 113))
            if label:
                text = label[:64]
                pad = 8
                box_w = min(w - 16, max(120, len(text) * 7 + pad * 2))
                draw.rounded_rectangle((10, 10, 10 + box_w, 38), radius=6, fill=(15, 23, 42))
                draw.rectangle((10, 10, 14, 38), fill=(248, 113, 113))
                draw.text((22, 18), text, fill=(248, 250, 252))
            buf = io.BytesIO()
            canvas.save(buf, format="JPEG", quality=82)
            return buf.getvalue()
    except Exception:
        return jpeg_bytes


class SessionRecorder:
    """Streams every Nth captured frame and records a replayable MP4 session."""

    def __init__(
        self,
        session_id: str,
        recordings_dir: Path,
        *,
        frame_stride: int = 3,
        record: bool = True,
        on_stream_frame: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
        overlay_actions: bool = True,
    ) -> None:
        if not is_valid_session_id(session_id):
            raise ValueError(f"invalid session_id: {session_id!r}")
        self.session_id = session_id
        self.recordings_dir = Path(recordings_dir)
        self.session_dir = self.recordings_dir / session_id
        self.frames_dir = self.session_dir / "frames"
        self.frame_stride = max(1, int(frame_stride))
        self.record = bool(record)
        self.on_stream_frame = on_stream_frame
        self.overlay_actions = bool(overlay_actions)

        self.captured_count = 0
        self.streamed_count = 0
        self.recorded_count = 0
        self._first_t: float | None = None
        self._last_t: float | None = None
        self._last_action: tuple[str, int | None, int | None] | None = None
        self._events: list[dict[str, Any]] = []

        if self.record:
            self.frames_dir.mkdir(parents=True, exist_ok=True)

    def note_action(self, label: str, x: int | None = None, y: int | None = None) -> None:
        """Store an action marker to draw on the next streamed/recorded frame."""
        cleaned = (label or "").strip()
        if cleaned:
            self._last_action = (cleaned[:80], x, y)

    def record_event(self, event: dict[str, Any]) -> None:
        """Keep a redacted copy of key timeline events for replay."""
        self._events.append(scrub_obj(event))

    async def on_frame(self, frame: Frame) -> bool:
        """Process one captured frame. Returns True if it was streamed/recorded."""
        self.captured_count += 1
        should_emit = self.captured_count == 1 or (self.captured_count - 1) % self.frame_stride == 0
        if not should_emit:
            return False

        if self._first_t is None:
            self._first_t = float(frame.t)
        self._last_t = float(frame.t)

        action_info = self._last_action
        self._last_action = None
        jpeg = frame.jpeg
        action_label = ""
        if self.overlay_actions and action_info is not None:
            action_label, ax, ay = action_info
            jpeg = _render_overlay(jpeg, action_label, ax, ay)

        self.streamed_count += 1

        if self.record:
            self.recorded_count += 1
            frame_name = f"frame_{self.recorded_count:05d}.jpg"
            (self.frames_dir / frame_name).write_bytes(jpeg)
            if self.recorded_count == 1:
                (self.session_dir / "thumb.jpg").write_bytes(jpeg)
            entry = {
                "index": self.recorded_count,
                "file": frame_name,
                "seq": int(frame.seq),
                "t": round(float(frame.t), 3),
                "width": int(frame.width),
                "height": int(frame.height),
                "action": action_label,
            }
            with (self.session_dir / "frames.jsonl").open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(entry) + "\n")

        if self.on_stream_frame is not None:
            payload: dict[str, Any] = {
                "type": "frame",
                "session_id": self.session_id,
                "seq": int(frame.seq),
                "t": round(float(frame.t), 3),
                "width": int(frame.width),
                "height": int(frame.height),
                "stride": self.frame_stride,
                "captured": self.captured_count,
                "streamed": self.streamed_count,
                "recording": self.record,
                "action": action_label,
                "jpeg_b64": base64.b64encode(jpeg).decode("ascii"),
            }
            await self.on_stream_frame(payload)
        return True

    async def watch_ring(
        self,
        ring: Any,
        stop_event: asyncio.Event,
        *,
        poll_s: float = 0.08,
    ) -> None:
        """Poll `ring.newest()` without duplicating capture and forward new frames."""
        last_seq = -1
        while not stop_event.is_set():
            frame = ring.newest() if hasattr(ring, "newest") else None
            if frame is not None and int(frame.seq) > last_seq:
                last_seq = int(frame.seq)
                await self.on_frame(frame)
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=poll_s)
            except TimeoutError:
                continue
        # Flush one final frame if a newer one arrived right as stop was set.
        frame = ring.newest() if hasattr(ring, "newest") else None
        if frame is not None and int(frame.seq) > last_seq:
            await self.on_frame(frame)

    def _encode_mp4(self, fps: float) -> bool:
        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg or self.recorded_count <= 0:
            return False
        out_mp4 = self.session_dir / "session.mp4"
        safe_fps = max(0.5, min(15.0, float(fps)))
        cmd = [
            ffmpeg,
            "-y",
            "-framerate",
            f"{safe_fps:.2f}",
            "-i",
            str(self.frames_dir / "frame_%05d.jpg"),
            "-vf",
            "scale=trunc(iw/2)*2:trunc(ih/2)*2",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-movflags",
            "+faststart",
            str(out_mp4),
        ]
        try:
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
            return res.returncode == 0 and out_mp4.is_file() and out_mp4.stat().st_size > 0
        except Exception:
            return False

    async def finalize(self, extra_meta: dict[str, Any] | None = None) -> dict[str, Any]:
        """Write redacted `meta.json` and encode `session.mp4` when recording."""
        duration_s = 0.0
        if self._first_t is not None and self._last_t is not None and self._last_t > self._first_t:
            duration_s = round(self._last_t - self._first_t, 3)

        has_video = False
        if self.record and self.recorded_count > 0:
            if duration_s > 0.2:
                fps = self.recorded_count / duration_s
            else:
                fps = 2.0
            has_video = await asyncio.to_thread(self._encode_mp4, fps)
            if has_video and self.frames_dir.is_dir():
                shutil.rmtree(self.frames_dir, ignore_errors=True)

        meta: dict[str, Any] = {
            "session_id": self.session_id,
            "captured_frames": self.captured_count,
            "streamed_frames": self.streamed_count,
            "recorded_frames": self.recorded_count,
            "frame_stride": self.frame_stride,
            "duration_s": duration_s,
            "has_video": has_video,
            "has_thumb": (self.session_dir / "thumb.jpg").is_file(),
            "events": self._events[-200:],
        }
        if extra_meta:
            meta.update(scrub_obj(extra_meta))

        if self.record:
            self.session_dir.mkdir(parents=True, exist_ok=True)
            (self.session_dir / "meta.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
        return meta


def list_recordings(recordings_dir: Path) -> list[dict[str, Any]]:
    base = Path(recordings_dir)
    if not base.is_dir():
        return []
    out: list[dict[str, Any]] = []
    for child in base.iterdir():
        if not child.is_dir() or not is_valid_session_id(child.name):
            continue
        meta_path = child / "meta.json"
        if not meta_path.is_file():
            continue
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except Exception:
            continue
        meta["session_id"] = child.name
        meta["has_video"] = (child / "session.mp4").is_file()
        meta["has_thumb"] = (child / "thumb.jpg").is_file()
        # Omit full event log in list view to keep payload compact.
        summary = {k: v for k, v in meta.items() if k != "events"}
        summary["event_count"] = len(meta.get("events") or [])
        out.append(summary)
    out.sort(key=lambda m: m.get("created_at") or m.get("session_id") or "", reverse=True)
    return out


def load_recording(recordings_dir: Path, session_id: str) -> dict[str, Any] | None:
    if not is_valid_session_id(session_id):
        return None
    meta_path = Path(recordings_dir) / session_id / "meta.json"
    if not meta_path.is_file():
        return None
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except Exception:
        return None
    meta["session_id"] = session_id
    meta["has_video"] = (Path(recordings_dir) / session_id / "session.mp4").is_file()
    meta["has_thumb"] = (Path(recordings_dir) / session_id / "thumb.jpg").is_file()
    frames_path = Path(recordings_dir) / session_id / "frames.jsonl"
    frames: list[dict[str, Any]] = []
    if frames_path.is_file():
        for line in frames_path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                try:
                    frames.append(json.loads(line))
                except Exception:
                    continue
    meta["frames"] = frames
    return meta


def delete_recording(recordings_dir: Path, session_id: str) -> bool:
    if not is_valid_session_id(session_id):
        return False
    target = (Path(recordings_dir) / session_id).resolve()
    base = Path(recordings_dir).resolve()
    if base not in target.parents or not target.is_dir():
        return False
    shutil.rmtree(target)
    return True
