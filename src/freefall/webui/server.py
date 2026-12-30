"""Local Starlette + WebSocket server for the Freefall WebUI.

Serves the single-page dashboard at `/`, streams strided frames and live
execution events over `/ws`, supports mid-run steering (`/api/tasks/steer`),
interactive confirmation cards (`/api/tasks/confirm`), kill-switch stop
(`/api/tasks/stop`), and MP4 session recording/replay (`/api/recordings`).

Never returns API key values from any endpoint or WebSocket message.
"""

from __future__ import annotations

import asyncio
import copy
import datetime as dt
import os
import sys
import uuid
import webbrowser
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import FileResponse, HTMLResponse, JSONResponse, Response
from starlette.routing import Route, WebSocketRoute
from starlette.websockets import WebSocket, WebSocketDisconnect

from .. import __version__
from ..config import Config, load_config, split_spec
from ..redact import redact, safe_error
from .recorder import SessionRecorder, delete_recording, is_valid_session_id, list_recordings, load_recording

STATIC_INDEX = Path(__file__).parent / "static" / "index.html"


def _read_win_user_env(name: str) -> str | None:
    """Read a Windows User environment variable if unset in the current process."""
    if sys.platform != "win32":
        return None
    val = os.environ.get(name)
    if val:
        return val
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as key:
            raw, _ = winreg.QueryValueEx(key, name)
            return str(raw) if raw else None
    except Exception:
        return None


def _default_provider_settings(cfg: Config) -> dict[str, Any]:
    """Compute safe defaults without ever returning a secret value."""
    user_url = _read_win_user_env("PUBLIC_BASE_URL")
    has_router_key = bool(os.environ.get("ROUTER_API_KEY") or _read_win_user_env("ROUTER_API_KEY"))
    vendor = split_spec(cfg.provider)[0]
    base_url = cfg.base_urls.get(vendor) or ""
    if not base_url and user_url and vendor == "openai-compatible":
        base_url = user_url
    key_env = (cfg.key_envs.get(vendor) or [""])[0]
    if vendor == "openai-compatible" and (not key_env or key_env == "OPENAI_COMPATIBLE_API_KEY") and has_router_key:
        key_env = "ROUTER_API_KEY"
    return {
        "provider": cfg.provider,
        "decider": cfg.decider,
        "base_url": base_url or user_url or "",
        "key_env": key_env or ("ROUTER_API_KEY" if has_router_key else "OPENAI_COMPATIBLE_API_KEY"),
        "has_key": bool(
            (key_env and (os.environ.get(key_env) or _read_win_user_env(key_env)))
            or cfg.api_key(vendor)
        ),
    }


def _apply_run_overrides(base_cfg: Config, params: dict[str, Any]) -> tuple[Config, str, bool, bool]:
    """Build a fresh Config for one task run from validated UI parameters."""
    cfg = copy.deepcopy(base_cfg)
    mode = str(params.get("mode") or "dry-run").strip().lower()
    if mode not in ("dry-run", "live", "turbo"):
        raise ValueError(f"invalid mode {mode!r}; expected dry-run, live, or turbo")
    live = mode in ("live", "turbo")
    turbo = mode == "turbo"
    cfg.dry_run = not live

    provider = str(params.get("provider") or "").strip()
    if provider:
        cfg.provider = provider
    decider = str(params.get("decider") or "").strip()
    if decider:
        cfg.decider = decider

    vendor = split_spec(cfg.provider)[0]
    base_url = str(params.get("base_url") or "").strip().rstrip("/")
    if base_url:
        if not base_url.startswith(("http://", "https://")):
            raise ValueError("base_url must start with http:// or https://")
        if vendor in ("openai-compatible", "ollama", "lmstudio", "vllm"):
            cfg.base_urls[vendor] = base_url
        else:
            cfg.base_urls["openai-compatible"] = base_url

    key_env = str(params.get("key_env") or "").strip()
    if key_env:
        if not all(ch.isalnum() or ch == "_" for ch in key_env):
            raise ValueError("key_env must be a valid environment variable name")
        if key_env not in os.environ:
            user_val = _read_win_user_env(key_env)
            if user_val:
                os.environ[key_env] = user_val
        target_vendor = vendor if vendor in cfg.key_envs else "openai-compatible"
        cfg.set_key_env(target_vendor, key_env)
        if decider and "openai-compatible" in decider:
            cfg.set_key_env("openai-compatible", key_env)

    max_turns = params.get("max_turns")
    if max_turns is not None:
        cfg.max_turns = max(1, min(30, int(max_turns)))
    return cfg, mode, live, turbo


class WebUIRuntime:
    """Owns the active run, WebSocket subscribers, recorder, and confirmations."""

    def __init__(
        self,
        cfg: Config,
        *,
        recordings_dir: Path | None = None,
        frame_stride: int = 3,
        record_default: bool = True,
        runner_factory: Callable[..., Awaitable[dict[str, Any]]] | None = None,
    ) -> None:
        self.base_cfg = cfg
        self.recordings_dir = Path(recordings_dir or (Path(cfg.runs_dir) / "recordings"))
        self.recordings_dir.mkdir(parents=True, exist_ok=True)
        self.default_frame_stride = max(1, min(30, int(frame_stride)))
        self.default_record = bool(record_default)
        self.runner_factory = runner_factory

        self.clients: set[WebSocket] = set()
        self.active_task: asyncio.Task[None] | None = None
        self.active_session_id: str | None = None
        self.active_mode: str = "dry-run"
        self.active_prompt: str = ""
        self.active_brain: Any = None
        self.active_killswitch: Any = None
        self.active_recorder: SessionRecorder | None = None
        self._pending_confirms: dict[str, asyncio.Future[bool]] = {}
        self._stop_event: asyncio.Event | None = None
        self._last_result: dict[str, Any] | None = None

    @property
    def is_running(self) -> bool:
        return self.active_task is not None and not self.active_task.done()

    def status_snapshot(self) -> dict[str, Any]:
        defaults = _default_provider_settings(self.base_cfg)
        rec = self.active_recorder
        return {
            "version": __version__,
            "running": self.is_running,
            "session_id": self.active_session_id,
            "mode": self.active_mode,
            "task": self.active_prompt,
            "frame_stride": rec.frame_stride if rec else self.default_frame_stride,
            "recording": rec.record if rec else self.default_record,
            "captured_frames": rec.captured_count if rec else 0,
            "streamed_frames": rec.streamed_count if rec else 0,
            "defaults": defaults,
            "last_result": self._last_result,
        }

    async def broadcast(self, message: dict[str, Any]) -> None:
        dead: list[WebSocket] = []
        for ws in list(self.clients):
            try:
                await ws.send_json(message)
            except Exception:
                dead.append(ws)
        for ws in dead:
            self.clients.discard(ws)

    def _emit_sync(self, loop: asyncio.AbstractEventLoop, message: dict[str, Any]) -> None:
        if self.active_recorder is not None and message.get("type") != "frame":
            self.active_recorder.record_event(message)
        try:
            loop.call_soon_threadsafe(lambda: asyncio.create_task(self.broadcast(message)))
        except RuntimeError:
            pass

    async def request_confirm(self, cmd: Any, verdict: Any) -> bool:
        """Ask the connected WebUI user to allow or deny a command."""
        from ..safety.gate import describe_command

        confirm_id = uuid.uuid4().hex[:12]
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[bool] = loop.create_future()
        self._pending_confirms[confirm_id] = fut
        await self.broadcast(
            {
                "type": "confirm_request",
                "id": confirm_id,
                "command": describe_command(cmd),
                "reason": str(getattr(verdict, "reason", "")),
                "into": str(getattr(verdict, "into", "") or ""),
            }
        )
        try:
            async with asyncio.timeout(60):
                return await fut
        except Exception:
            return False
        finally:
            self._pending_confirms.pop(confirm_id, None)

    def resolve_confirm(self, confirm_id: str, allow: bool) -> bool:
        fut = self._pending_confirms.get(confirm_id)
        if fut is None or fut.done():
            return False
        fut.set_result(bool(allow))
        return True

    async def start_task(self, params: dict[str, Any]) -> dict[str, Any]:
        if self.is_running:
            raise RuntimeError("a task is already running; stop it first")
        prompt = str(params.get("task") or "").strip()
        if not prompt:
            raise ValueError("task text is required")

        cfg, mode, live, turbo = _apply_run_overrides(self.base_cfg, params)
        frame_stride = max(1, min(30, int(params.get("frame_stride") or self.default_frame_stride)))
        record = self.default_record if params.get("record") is None else bool(params.get("record"))

        stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%d-%H%M%S")
        session_id = f"{stamp}-{uuid.uuid4().hex[:6]}"
        self.active_session_id = session_id
        self.active_mode = mode
        self.active_prompt = prompt
        self._stop_event = asyncio.Event()

        recorder = SessionRecorder(
            session_id,
            self.recordings_dir,
            frame_stride=frame_stride,
            record=record,
            on_stream_frame=self.broadcast,
        )
        self.active_recorder = recorder
        self.active_task = asyncio.create_task(
            self._run_session(session_id, prompt, cfg, mode, live, turbo, recorder)
        )
        await self.broadcast(
            {
                "type": "status",
                "running": True,
                "session_id": session_id,
                "mode": mode,
                "task": prompt,
                "frame_stride": frame_stride,
                "recording": record,
            }
        )
        return {"session_id": session_id, "mode": mode, "frame_stride": frame_stride, "recording": record}

    async def _run_session(
        self,
        session_id: str,
        prompt: str,
        cfg: Config,
        mode: str,
        live: bool,
        turbo: bool,
        recorder: SessionRecorder,
    ) -> None:
        loop = asyncio.get_running_loop()
        started_at = dt.datetime.now(dt.timezone.utc).isoformat()
        result_meta: dict[str, Any] = {
            "session_id": session_id,
            "created_at": started_at,
            "task": prompt,
            "mode": mode,
            "provider": cfg.provider,
            "decider": cfg.decider,
            "status": "stopped",
            "summary": "",
        }
        try:
            if self.runner_factory is not None:
                res = await self.runner_factory(
                    runtime=self,
                    session_id=session_id,
                    prompt=prompt,
                    cfg=cfg,
                    mode=mode,
                    live=live,
                    turbo=turbo,
                    recorder=recorder,
                    stop_event=self._stop_event,
                )
                if isinstance(res, dict):
                    result_meta.update(res)
            else:
                res = await self._default_runner(prompt, cfg, live, turbo, recorder, loop)
                result_meta.update(res)
        except asyncio.CancelledError:
            result_meta["status"] = "stopped"
            result_meta["summary"] = "stopped by user"
        except Exception as exc:
            err_msg = safe_error(exc)
            result_meta["status"] = "error"
            result_meta["summary"] = err_msg
            await self.broadcast({"type": "error", "session_id": session_id, "text": err_msg})
        finally:
            if self._stop_event is not None:
                self._stop_event.set()
            meta = await recorder.finalize(result_meta)
            self._last_result = {
                "session_id": session_id,
                "status": meta.get("status", "done"),
                "summary": meta.get("summary", ""),
                "has_video": meta.get("has_video", False),
                "captured_frames": meta.get("captured_frames", 0),
                "streamed_frames": meta.get("streamed_frames", 0),
            }
            self.active_brain = None
            self.active_killswitch = None
            self.active_recorder = None
            self.active_session_id = None
            await self.broadcast({"type": "done", **self._last_result})
            await self.broadcast({"type": "status", **self.status_snapshot()})

    async def _default_runner(
        self,
        prompt: str,
        cfg: Config,
        live: bool,
        turbo: bool,
        recorder: SessionRecorder,
        loop: asyncio.AbstractEventLoop,
    ) -> dict[str, Any]:
        from ..act.backend import make_input_backend
        from ..act.executor import Executor
        from ..act.focus import make_front_app
        from ..brain import Brain, BrainConfig
        from ..capture.backends import make_backend
        from ..capture.capturer import Capturer
        from ..capture.displays import cursor_position, pick_display
        from ..capture.gate import ChangeGate
        from ..capture.ring import FrameRing
        from ..cli import _vendor_has_key
        from ..clock import SessionClock
        from ..decide import get_decider
        from ..providers import get_provider
        from ..providers._http import aclose_all
        from ..safety import KillSwitch, SafetyGate
        from ..tasks import TaskStore
        from ..telemetry import Telemetry

        clock = SessionClock()
        tele = Telemetry(cfg.runs_dir, clock)
        provider = get_provider(cfg.provider, cfg)
        decider_spec = cfg.decider
        if not _vendor_has_key(cfg, decider_spec):
            self._emit_sync(
                loop,
                {"type": "log", "level": "warn", "text": f"decider {decider_spec}: key missing, using offline 'local'"},
            )
            decider_spec = "local"
        decider = get_decider(decider_spec, cfg)

        killswitch = KillSwitch()
        self.active_killswitch = killswitch
        exec_backend = make_input_backend(live)
        executor = Executor(exec_backend, clock, killswitch, live=live)

        display = pick_display(cfg.display)
        cap_backend = make_backend("auto", cfg.exclude_bundle_ids)
        ring = FrameRing(cfg.ring_size)

        def capture_lost() -> None:
            killswitch.trigger("screen capture failed")
            loop.call_soon_threadsafe(executor.release_all)

        capturer = Capturer(
            cap_backend,
            display,
            clock,
            ring,
            fps=cfg.fps,
            max_edge=cfg.max_edge,
            jpeg_quality=cfg.jpeg_quality,
            gate=ChangeGate(cfg.change_threshold, cfg.heartbeat_s),
            on_capture_lost=capture_lost,
        )
        capturer.start()

        def emit_line(line: str) -> None:
            safe = redact(str(line))
            level = "info"
            msg_type = "log"
            if "WARNING:" in safe or "Execution incident" in safe:
                level = "warn"
            elif "DENIED" in safe or "REFUSED" in safe or "error" in safe.lower():
                level = "error"
            elif "cmd " in safe:
                msg_type = "cmd"
                cmd_text = safe.split("cmd ", 1)[-1].strip()
                recorder.note_action(cmd_text)
            elif "turn " in safe and "frame #" in safe:
                msg_type = "turn"
            elif "gate:" in safe:
                msg_type = "gate"
            self._emit_sync(loop, {"type": msg_type, "level": level, "text": safe})

        gate = SafetyGate(
            decider,
            threshold=cfg.risk_threshold,
            timeout_s=cfg.risk_timeout_s,
            mode=cfg.risk_check,
            confirm=self.request_confirm,
            live=live,
            confirmations=cfg.confirmations,
            turbo=turbo,
            fast_path=cfg.risk_fast_path,
            profile=cfg.gate_profile,
        )
        tasks = TaskStore(Path(cfg.data_dir) / "tasks.sqlite", session=tele.session_id)
        brain = Brain(
            provider=provider,
            decider=decider,
            ring=ring,
            executor=executor,
            gate=gate,
            clock=clock,
            telemetry=tele,
            tasks=tasks,
            killswitch=killswitch,
            printer=emit_line,
            cursor=cursor_position,
            ax_chain=None,
            front_app=make_front_app() if live else None,
            config=BrainConfig(
                max_turns=cfg.max_turns,
                max_seconds=cfg.max_seconds,
                max_tokens=cfg.max_tokens,
                frames_per_turn=cfg.frames_per_turn,
                app_response_timeout_s=cfg.app_response_timeout_s,
                coordinate_space=cfg.coordinate_space,
                language=cfg.stt_language,
                dry_run=not live,
                show_events=True,
                named_press=getattr(cfg, "named_press", True),
            ),
        )
        self.active_brain = brain

        stop_event = self._stop_event or asyncio.Event()
        watch_task = asyncio.create_task(recorder.watch_ring(ring, stop_event))
        monitor = None
        if live:
            try:
                from ..act.interrupt import UserInputMonitor
                from ..cli import watch_user_input

                on_user_input = watch_user_input(brain, executor, loop)
                monitor = UserInputMonitor(
                    killswitch,
                    on_user_input=on_user_input,
                    on_kill=lambda: self._emit_sync(
                        loop, {"type": "log", "level": "warn", "text": "KILL SWITCH: Esc x2, stopping"}
                    ),
                ).start()
            except Exception as exc:
                self._emit_sync(
                    loop,
                    {"type": "log", "level": "warn", "text": f"input monitor unavailable: {safe_error(exc)}"},
                )

        if turbo:
            emit_line("WARNING: --turbo active — bypassing all confirmation prompts (Esc twice stops everything)")

        try:
            res = await brain.run(prompt)
            return {
                "status": res.status,
                "summary": redact(str(res.summary or "")),
                "turns": res.turns,
                "commands": res.commands,
            }
        finally:
            stop_event.set()
            await asyncio.gather(watch_task, return_exceptions=True)
            if monitor is not None:
                try:
                    monitor.stop()
                except Exception:
                    pass
            try:
                capturer.stop()
            except Exception:
                pass
            tele.close()
            try:
                tasks.close()
            except Exception:
                pass
            await aclose_all()

    async def steer(self, text: str) -> bool:
        cleaned = (text or "").strip()
        if not cleaned or not self.is_running or self.active_brain is None:
            return False
        ok = bool(self.active_brain.inject_guidance(cleaned))
        if ok:
            await self.broadcast({"type": "guidance", "text": cleaned})
        return ok

    async def stop(self) -> bool:
        if self.active_killswitch is not None:
            try:
                self.active_killswitch.trigger("stopped from WebUI")
            except Exception:
                pass
        for cid, fut in list(self._pending_confirms.items()):
            if not fut.done():
                fut.set_result(False)
            self._pending_confirms.pop(cid, None)
        if self._stop_event is not None:
            self._stop_event.set()
        if self.active_task is not None and not self.active_task.done():
            self.active_task.cancel()
            await self.broadcast({"type": "log", "level": "warn", "text": "Stop requested from WebUI"})
            return True
        return False


def create_app(
    cfg: Config | None = None,
    *,
    recordings_dir: Path | None = None,
    frame_stride: int = 3,
    record_default: bool = True,
    runner_factory: Callable[..., Awaitable[dict[str, Any]]] | None = None,
) -> Starlette:
    base_cfg = cfg if cfg is not None else load_config()
    runtime = WebUIRuntime(
        base_cfg,
        recordings_dir=recordings_dir,
        frame_stride=frame_stride,
        record_default=record_default,
        runner_factory=runner_factory,
    )

    async def index(_request: Request) -> Response:
        if not STATIC_INDEX.is_file():
            return HTMLResponse("<h1>Freefall WebUI asset missing</h1>", status_code=500)
        return HTMLResponse(STATIC_INDEX.read_text(encoding="utf-8"))

    async def api_status(_request: Request) -> JSONResponse:
        return JSONResponse(runtime.status_snapshot())

    async def api_recordings(_request: Request) -> JSONResponse:
        return JSONResponse({"recordings": list_recordings(runtime.recordings_dir)})

    async def api_recording_detail(request: Request) -> JSONResponse:
        session_id = request.path_params["session_id"]
        if not is_valid_session_id(session_id):
            return JSONResponse({"error": "invalid session_id"}, status_code=400)
        data = load_recording(runtime.recordings_dir, session_id)
        if data is None:
            return JSONResponse({"error": "not found"}, status_code=404)
        return JSONResponse(data)

    async def api_recording_video(request: Request) -> Response:
        session_id = request.path_params["session_id"]
        if not is_valid_session_id(session_id):
            return JSONResponse({"error": "invalid session_id"}, status_code=400)
        mp4 = runtime.recordings_dir / session_id / "session.mp4"
        if not mp4.is_file():
            return JSONResponse({"error": "video not found"}, status_code=404)
        return FileResponse(mp4, media_type="video/mp4")

    async def api_recording_thumb(request: Request) -> Response:
        session_id = request.path_params["session_id"]
        if not is_valid_session_id(session_id):
            return JSONResponse({"error": "invalid session_id"}, status_code=400)
        jpg = runtime.recordings_dir / session_id / "thumb.jpg"
        if not jpg.is_file():
            return JSONResponse({"error": "thumb not found"}, status_code=404)
        return FileResponse(jpg, media_type="image/jpeg")

    async def api_recording_delete(request: Request) -> JSONResponse:
        session_id = request.path_params["session_id"]
        if not is_valid_session_id(session_id):
            return JSONResponse({"error": "invalid session_id"}, status_code=400)
        if delete_recording(runtime.recordings_dir, session_id):
            return JSONResponse({"ok": True, "session_id": session_id})
        return JSONResponse({"error": "not found"}, status_code=404)

    async def api_task_run(request: Request) -> JSONResponse:
        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"error": "invalid JSON body"}, status_code=400)
        try:
            info = await runtime.start_task(body if isinstance(body, dict) else {})
        except RuntimeError as exc:
            return JSONResponse({"error": str(exc)}, status_code=409)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        return JSONResponse({"ok": True, **info}, status_code=202)

    async def api_task_steer(request: Request) -> JSONResponse:
        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"error": "invalid JSON body"}, status_code=400)
        text = str((body or {}).get("text") or "")
        ok = await runtime.steer(text)
        if not ok:
            return JSONResponse({"error": "no running task or empty guidance"}, status_code=409)
        return JSONResponse({"ok": True})

    async def api_task_stop(_request: Request) -> JSONResponse:
        stopped = await runtime.stop()
        return JSONResponse({"ok": True, "stopped": stopped})

    async def api_task_confirm(request: Request) -> JSONResponse:
        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"error": "invalid JSON body"}, status_code=400)
        confirm_id = str((body or {}).get("id") or "")
        allow = bool((body or {}).get("allow", False))
        ok = runtime.resolve_confirm(confirm_id, allow)
        if not ok:
            return JSONResponse({"error": "confirmation not found or expired"}, status_code=404)
        return JSONResponse({"ok": True, "id": confirm_id, "allow": allow})

    async def ws_endpoint(websocket: WebSocket) -> None:
        await websocket.accept()
        runtime.clients.add(websocket)
        try:
            await websocket.send_json({"type": "status", **runtime.status_snapshot()})
            while True:
                await websocket.receive_text()
        except WebSocketDisconnect:
            pass
        except Exception:
            pass
        finally:
            runtime.clients.discard(websocket)

    app = Starlette(
        debug=False,
        routes=[
            Route("/", index, methods=["GET"]),
            Route("/api/status", api_status, methods=["GET"]),
            Route("/api/recordings", api_recordings, methods=["GET"]),
            Route("/api/recordings/{session_id}", api_recording_detail, methods=["GET"]),
            Route("/api/recordings/{session_id}/video.mp4", api_recording_video, methods=["GET"]),
            Route("/api/recordings/{session_id}/thumb.jpg", api_recording_thumb, methods=["GET"]),
            Route("/api/recordings/{session_id}", api_recording_delete, methods=["DELETE"]),
            Route("/api/tasks/run", api_task_run, methods=["POST"]),
            Route("/api/tasks/steer", api_task_steer, methods=["POST"]),
            Route("/api/tasks/stop", api_task_stop, methods=["POST"]),
            Route("/api/tasks/confirm", api_task_confirm, methods=["POST"]),
            WebSocketRoute("/ws", ws_endpoint),
        ],
    )
    app.state.runtime = runtime
    return app


def run_webui(
    cfg: Config | None = None,
    *,
    host: str = "127.0.0.1",
    port: int = 8780,
    open_browser: bool = True,
    recordings_dir: Path | None = None,
    frame_stride: int = 3,
    record_default: bool = True,
) -> int:
    import uvicorn

    app = create_app(
        cfg,
        recordings_dir=recordings_dir,
        frame_stride=frame_stride,
        record_default=record_default,
    )
    url = f"http://{host}:{port}"
    print(f"Freefall WebUI running at {url} (Esc x2 stops live input; Ctrl+C exits)")
    if open_browser:
        try:
            webbrowser.open(url)
        except Exception:
            pass
    uvicorn.run(app, host=host, port=port, log_level="warning")
    return 0
