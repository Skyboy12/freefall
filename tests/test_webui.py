"""Offline tests for Freefall WebUI, strided frame streaming, and MP4 recording."""

from __future__ import annotations

import asyncio
import io
import shutil
from pathlib import Path

from PIL import Image
from starlette.testclient import TestClient

from freefall.cli import build_parser, cmd_webui
from freefall.config import Config
from freefall.types import Frame
from freefall.webui.recorder import (
    SessionRecorder,
    delete_recording,
    is_valid_session_id,
    list_recordings,
    load_recording,
)
from freefall.webui.server import create_app


def _make_jpeg(color=(30, 80, 140), size=(160, 90)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="JPEG", quality=75)
    return buf.getvalue()


def test_cli_defaults_to_webui_and_parses_webui_flags():
    bare = build_parser().parse_args([])
    assert bare.func is cmd_webui
    assert bare.host == "127.0.0.1"
    assert bare.port == 8780
    assert bare.frame_stride == 3

    explicit = build_parser().parse_args(["webui", "--port", "9090", "--frame-stride", "2", "--no-browser"])
    assert explicit.func is cmd_webui
    assert explicit.port == 9090
    assert explicit.frame_stride == 2
    assert explicit.no_browser is True


def test_session_id_validation():
    assert is_valid_session_id("20261230-120000-abc123")
    assert not is_valid_session_id("../secret")
    assert not is_valid_session_id("a/b")
    assert not is_valid_session_id("")
    assert not is_valid_session_id("bad id!")


def test_recorder_streams_every_nth_frame_and_records_mp4(tmp_path: Path):
    emitted: list[dict] = []

    async def capture(payload: dict) -> None:
        emitted.append(payload)

    rec = SessionRecorder(
        "20261230-000001-test01",
        tmp_path,
        frame_stride=3,
        record=True,
        on_stream_frame=capture,
    )
    jpeg = _make_jpeg()

    async def run() -> dict:
        rec.note_action("click 80 45", x=80, y=45)
        for i in range(1, 8):
            await rec.on_frame(Frame(jpeg=jpeg, width=160, height=90, t=i * 0.25, seq=i))
        return await rec.finalize({"task": "demo", "mode": "dry-run", "status": "done"})

    meta = asyncio.run(run())
    # Stride 3 over frames 1..7 emits frames 1, 4, 7.
    assert [e["seq"] for e in emitted] == [1, 4, 7]
    assert emitted[0]["action"] == "click 80 45"
    assert meta["captured_frames"] == 7
    assert meta["streamed_frames"] == 3
    assert meta["recorded_frames"] == 3
    assert meta["has_thumb"] is True

    if shutil.which("ffmpeg"):
        assert meta["has_video"] is True
        assert (tmp_path / "20261230-000001-test01" / "session.mp4").is_file()
    else:
        assert meta["has_video"] is False

    listed = list_recordings(tmp_path)
    assert len(listed) == 1 and listed[0]["session_id"] == "20261230-000001-test01"
    loaded = load_recording(tmp_path, "20261230-000001-test01")
    assert loaded is not None and loaded["task"] == "demo"
    assert delete_recording(tmp_path, "20261230-000001-test01") is True
    assert list_recordings(tmp_path) == []


def test_webui_status_never_leaks_api_key_and_blocks_traversal(tmp_path: Path, monkeypatch):
    secret = "sk-test-secret-value-never-expose-999999"
    monkeypatch.setenv("ROUTER_API_KEY", secret)
    cfg = Config(provider="openai-compatible:gemini-3.5-flash-lite", decider="local", runs_dir=str(tmp_path))
    app = create_app(cfg, recordings_dir=tmp_path / "recordings")
    client = TestClient(app)

    r = client.get("/")
    assert r.status_code == 200
    assert "Freefall" in r.text and "Live Feed" in r.text

    status = client.get("/api/status")
    assert status.status_code == 200
    assert secret not in status.text
    assert status.json()["defaults"]["has_key"] is True

    bad = client.get("/api/recordings/..%2Fetc/video.mp4")
    assert bad.status_code in (400, 404)
    bad_del = client.delete("/api/recordings/bad!id")
    assert bad_del.status_code == 400


def test_webui_ws_stream_steer_confirm_and_stop(tmp_path: Path):
    jpeg = _make_jpeg((10, 40, 80))

    async def fake_runner(*, runtime, session_id, prompt, recorder, stop_event, **_kw):
        from freefall.commands import parse_line
        from freefall.safety.gate import Verdict

        class DummyBrain:
            def __init__(self):
                self.guidance: list[str] = []

            def inject_guidance(self, text: str) -> bool:
                self.guidance.append(text)
                return True

        brain = DummyBrain()
        runtime.active_brain = brain
        await recorder.on_frame(Frame(jpeg=jpeg, width=160, height=90, t=0.1, seq=1))
        await recorder.on_frame(Frame(jpeg=jpeg, width=160, height=90, t=0.2, seq=2))
        await recorder.on_frame(Frame(jpeg=jpeg, width=160, height=90, t=0.3, seq=3))
        allowed = await runtime.request_confirm(parse_line("press return"), Verdict("confirm", "test confirm"))
        return {
            "status": "done" if allowed else "denied",
            "summary": f"allowed={allowed}, guidance={brain.guidance}",
        }

    cfg = Config(provider="fake:demo", decider="local", runs_dir=str(tmp_path))
    app = create_app(cfg, recordings_dir=tmp_path / "recordings", frame_stride=2, runner_factory=fake_runner)

    with TestClient(app) as client:
        with client.websocket_connect("/ws") as ws:
            initial = ws.receive_json()
            assert initial["type"] == "status" and initial["running"] is False

            run_resp = client.post("/api/tasks/run", json={"task": "Test UI run", "mode": "live", "frame_stride": 2})
            assert run_resp.status_code == 202

            seen_frames = []
            done_msg = None
            confirm_msg = None
            for _ in range(25):
                msg = ws.receive_json()
                if msg["type"] == "frame":
                    seen_frames.append(msg["seq"])
                elif msg["type"] == "confirm_request":
                    confirm_msg = msg
                    steer = client.post("/api/tasks/steer", json={"text": "Use the OK button"})
                    assert steer.status_code == 200
                    ans = client.post("/api/tasks/confirm", json={"id": msg["id"], "allow": True})
                    assert ans.status_code == 200
                elif msg["type"] == "done":
                    done_msg = msg
                    break

            assert confirm_msg is not None
            assert seen_frames == [1, 3]
            assert done_msg is not None
            assert done_msg["status"] == "done"
            assert "Use the OK button" in done_msg["summary"]

        recs = client.get("/api/recordings").json()["recordings"]
        assert len(recs) == 1
        assert recs[0]["streamed_frames"] == 2
