#!/usr/bin/env python3
from __future__ import annotations

import argparse
import base64
import contextlib
import copy
import dataclasses
import http.client
import http.server
import json
import os
import re
import shlex
import signal
import socket
import subprocess
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlsplit


DEFAULT_VLM_PROMPT = """Analyze the attached image(s) for a coding/tool agent.
Return concise structured notes in Japanese:
- visible text/OCR, error messages, code snippets, and UI labels
- UI layout, visual state, selected controls, and important spatial relationships
- details relevant to debugging, implementation, testing, or tool use
- uncertainties if something is not readable
Do not invent missing details."""

HOP_BY_HOP_HEADERS = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailer",
    "trailers",
    "transfer-encoding",
    "upgrade",
}


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def read_int(name: str, default: int) -> int:
    value = os.environ.get(name)
    if value is None or value == "":
        return default
    return int(value)


def read_float(name: str, default: float) -> float:
    value = os.environ.get(name)
    if value is None or value == "":
        return default
    return float(value)


def read_bool(name: str, default: bool) -> bool:
    value = os.environ.get(name)
    if value is None or value == "":
        return default
    return value.lower() not in {"0", "false", "no", "off"}


def load_env_defaults(path: Path) -> None:
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("export "):
            stripped = stripped.removeprefix("export ").strip()
        if "=" not in stripped:
            continue
        key, value = stripped.split("=", 1)
        key = key.strip()
        value = value.strip()
        if not key:
            continue
        if (value.startswith("'") and value.endswith("'")) or (value.startswith('"') and value.endswith('"')):
            value = value[1:-1]
        os.environ.setdefault(key, value)


def configure_project_model_cache(workspace: Path) -> None:
    raw_models_dir = os.environ.get("DFLASH_MODELS_DIR")
    models_dir = Path(raw_models_dir).expanduser() if raw_models_dir else workspace / ".models"
    if not models_dir.is_absolute():
        models_dir = workspace / models_dir
    os.environ["DFLASH_MODELS_DIR"] = str(models_dir)
    os.environ.setdefault("HF_HOME", str(models_dir / "huggingface"))
    os.environ.setdefault("HF_HUB_CACHE", str(Path(os.environ["HF_HOME"]).expanduser() / "hub"))
    os.environ.setdefault("HF_XET_CACHE", str(Path(os.environ["HF_HOME"]).expanduser() / "xet"))
    os.environ.setdefault("HF_HUB_OFFLINE", "1")
    os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")


@dataclasses.dataclass(frozen=True)
class ModelSpec:
    id: str
    draft: str
    owned_by: str = "dflash"


def model_cache_dir(cache_root: Path, model_id: str) -> Path:
    return cache_root / f"models--{model_id.replace('/', '--')}"


def model_id_from_cache_dir(path: Path) -> str | None:
    name = path.name
    if not name.startswith("models--"):
        return None
    parts = name.removeprefix("models--").split("--", 1)
    if len(parts) != 2 or not parts[0] or not parts[1]:
        return None
    return f"{parts[0]}/{parts[1]}"


def has_hf_snapshot(path: Path) -> bool:
    snapshots = path / "snapshots"
    if not snapshots.is_dir():
        return False
    return any(child.is_dir() for child in snapshots.iterdir())


def hf_hub_cache_root() -> Path:
    hf_hub_cache = os.environ.get("HF_HUB_CACHE")
    if hf_hub_cache:
        return Path(hf_hub_cache).expanduser()
    hf_home = os.environ.get("HF_HOME")
    if hf_home:
        return Path(hf_home).expanduser() / "hub"
    return Path("~/.cache/huggingface/hub").expanduser()


def infer_draft_model(model_id: str) -> str | None:
    lowered = model_id.lower()
    if "dflash" in lowered:
        return None
    if "mxfp4" in lowered or "nvfp4" in lowered:
        return None
    if "qwen3.6-35b-a3b" in lowered:
        return "z-lab/Qwen3.6-35B-A3B-DFlash"
    if "qwen3.6-27b" in lowered:
        return "z-lab/Qwen3.6-27B-DFlash"
    if "gemma-4-26" in lowered or "gemma4-26" in lowered:
        return "z-lab/gemma-4-26B-A4B-it-DFlash"
    return None


def parse_model_specs_json(raw: str) -> tuple[ModelSpec, ...]:
    data = json.loads(raw)
    if isinstance(data, dict):
        iterable = [
            {"id": key, **value} if isinstance(value, dict) else {"id": key, "draft": value}
            for key, value in data.items()
        ]
    elif isinstance(data, list):
        iterable = data
    else:
        raise ValueError("DFLASH_GATEWAY_MODELS_JSON must be a list or object")

    specs: list[ModelSpec] = []
    for item in iterable:
        if isinstance(item, str):
            draft = infer_draft_model(item)
            if draft is None:
                raise ValueError(f"Cannot infer DFlash draft for model: {item}")
            specs.append(ModelSpec(id=item, draft=draft))
            continue
        if not isinstance(item, dict):
            raise ValueError("Each model spec must be a string or object")
        model_id = item.get("id") or item.get("model")
        draft = item.get("draft")
        if not isinstance(model_id, str) or not model_id:
            raise ValueError("Model spec requires id")
        if not isinstance(draft, str) or not draft:
            inferred = infer_draft_model(model_id)
            if inferred is None:
                raise ValueError(f"Model spec requires draft: {model_id}")
            draft = inferred
        owned_by = item.get("owned_by", "dflash")
        specs.append(ModelSpec(id=model_id, draft=draft, owned_by=str(owned_by)))
    return dedupe_model_specs(specs)


def parse_model_specs_pairs(raw: str) -> tuple[ModelSpec, ...]:
    specs: list[ModelSpec] = []
    for chunk in raw.replace("\n", ",").split(","):
        item = chunk.strip()
        if not item:
            continue
        if "=" in item:
            model_id, draft = item.split("=", 1)
            specs.append(ModelSpec(id=model_id.strip(), draft=draft.strip()))
            continue
        draft = infer_draft_model(item)
        if draft is None:
            raise ValueError(f"Cannot infer DFlash draft for model: {item}")
        specs.append(ModelSpec(id=item, draft=draft))
    return dedupe_model_specs(specs)


def read_env_file_value(path: Path, name: str) -> str | None:
    if not path.is_file():
        return None
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("export "):
            stripped = stripped.removeprefix("export ").strip()
        prefix = f"{name}="
        if not stripped.startswith(prefix):
            continue
        value = stripped[len(prefix):].strip()
        if (value.startswith("'") and value.endswith("'")) or (value.startswith('"') and value.endswith('"')):
            return value[1:-1]
        return value
    return None


def dedupe_model_specs(specs: list[ModelSpec]) -> tuple[ModelSpec, ...]:
    seen: set[str] = set()
    deduped: list[ModelSpec] = []
    for spec in specs:
        if spec.id in seen:
            continue
        seen.add(spec.id)
        deduped.append(spec)
    return tuple(deduped)


def discover_local_model_specs(workspace: Path) -> tuple[ModelSpec, ...]:
    raw_json = os.environ.get("DFLASH_GATEWAY_MODELS_JSON")
    if raw_json:
        return parse_model_specs_json(raw_json)

    raw_pairs = os.environ.get("DFLASH_GATEWAY_MODEL_SPECS")
    if raw_pairs:
        return parse_model_specs_pairs(raw_pairs)

    cache_root = hf_hub_cache_root()
    specs: list[ModelSpec] = []
    if cache_root.is_dir():
        for path in sorted(cache_root.glob("models--*")):
            if not path.is_dir() or not has_hf_snapshot(path):
                continue
            model_id = model_id_from_cache_dir(path)
            if model_id is None:
                continue
            draft = infer_draft_model(model_id)
            if draft is None:
                continue
            if not has_hf_snapshot(model_cache_dir(cache_root, draft)):
                continue
            specs.append(ModelSpec(id=model_id, draft=draft))

    if specs:
        return dedupe_model_specs(specs)

    model_id = os.environ.get("DFLASH_MODEL") or read_env_file_value(workspace / ".env", "DFLASH_MODEL")
    draft = os.environ.get("DFLASH_DRAFT") or read_env_file_value(workspace / ".env", "DFLASH_DRAFT")
    if model_id and draft:
        return (ModelSpec(id=model_id, draft=draft),)
    return ()


def models_payload(specs: tuple[ModelSpec, ...]) -> dict[str, object]:
    return {
        "object": "list",
        "data": [
            {
                "id": spec.id,
                "object": "model",
                "created": 0,
                "owned_by": spec.owned_by,
            }
            for spec in specs
        ],
    }


@dataclasses.dataclass(frozen=True)
class GatewayConfig:
    workspace: Path
    models: tuple[ModelSpec, ...]
    host: str
    port: int
    backend_host: str
    backend_port: int
    backend_command: str
    start_backend: bool
    start_timeout_s: float
    idle_timeout_s: float
    shutdown_grace_s: float
    request_timeout_s: float
    ready_timeout_s: float
    poll_interval_s: float
    max_backend_crashes: int
    crash_window_s: float
    crash_cooldown_s: float
    default_chat_max_tokens: int
    force_disable_thinking: bool
    vlm_enabled: bool
    vlm_model: str
    vlm_python: Path
    vlm_summarizer: Path
    vlm_timeout_s: float
    vlm_max_tokens: int
    vlm_temperature: float
    vlm_prompt: str
    vlm_input_dir: Path
    log_path: Path
    backend_log_path: Path

    @property
    def backend_base_url(self) -> str:
        return f"http://{self.backend_host}:{self.backend_port}"

    @property
    def default_model(self) -> ModelSpec | None:
        return self.models[0] if self.models else None

    def model_spec(self, model_id: str | None) -> ModelSpec | None:
        if model_id is None or model_id == "":
            return self.default_model
        for spec in self.models:
            if spec.id == model_id:
                return spec
        return None

    @classmethod
    def from_env(cls, script_dir: Path) -> "GatewayConfig":
        workspace = Path(os.environ.get("DFLASH_GATEWAY_WORKSPACE", str(script_dir))).expanduser().resolve()
        load_env_defaults(workspace / ".env")
        configure_project_model_cache(workspace)
        log_path = Path(
            os.environ.get("DFLASH_GATEWAY_LOG", str(workspace / ".artifacts/dflash/gateway/events.jsonl"))
        ).expanduser()
        backend_log_path = Path(
            os.environ.get("DFLASH_GATEWAY_BACKEND_LOG", str(workspace / ".artifacts/dflash/gateway/backend.log"))
        ).expanduser()
        backend_command = os.environ.get("DFLASH_GATEWAY_BACKEND_COMMAND", "")
        return cls(
            workspace=workspace,
            models=discover_local_model_specs(workspace),
            host=os.environ.get("DFLASH_GATEWAY_HOST", "127.0.0.1"),
            port=read_int("DFLASH_GATEWAY_PORT", 8000),
            backend_host=os.environ.get("DFLASH_BACKEND_HOST", "127.0.0.1"),
            backend_port=read_int("DFLASH_BACKEND_PORT", 8001),
            backend_command=backend_command,
            start_backend=read_bool("DFLASH_GATEWAY_START_BACKEND", True),
            start_timeout_s=read_float("DFLASH_GATEWAY_START_TIMEOUT", 900.0),
            idle_timeout_s=read_float("DFLASH_GATEWAY_IDLE_SECONDS", 1800.0),
            shutdown_grace_s=read_float("DFLASH_GATEWAY_SHUTDOWN_GRACE", 30.0),
            request_timeout_s=read_float("DFLASH_GATEWAY_REQUEST_TIMEOUT", 3600.0),
            ready_timeout_s=read_float("DFLASH_GATEWAY_READY_TIMEOUT", 3.0),
            poll_interval_s=read_float("DFLASH_GATEWAY_POLL_INTERVAL", 1.0),
            max_backend_crashes=read_int("DFLASH_GATEWAY_MAX_BACKEND_CRASHES", 3),
            crash_window_s=read_float("DFLASH_GATEWAY_CRASH_WINDOW_SECONDS", 300.0),
            crash_cooldown_s=read_float("DFLASH_GATEWAY_CRASH_COOLDOWN_SECONDS", 1800.0),
            default_chat_max_tokens=read_int("DFLASH_GATEWAY_DEFAULT_CHAT_MAX_TOKENS", 4096),
            force_disable_thinking=read_bool("DFLASH_GATEWAY_FORCE_DISABLE_THINKING", True),
            vlm_enabled=read_bool("DFLASH_VLM_ENABLED", True),
            vlm_model=os.environ.get("DFLASH_VLM_MODEL", "mlx-community/Qwen3.6-35B-A3B-nvfp4"),
            vlm_python=Path(os.environ.get("DFLASH_VLM_PYTHON", str(workspace / ".venv/bin/python"))).expanduser(),
            vlm_summarizer=Path(os.environ.get("DFLASH_VLM_SUMMARIZER", str(workspace / "vlm_image_summarizer.py"))).expanduser(),
            vlm_timeout_s=read_float("DFLASH_VLM_TIMEOUT", 900.0),
            vlm_max_tokens=read_int("DFLASH_VLM_MAX_TOKENS", 768),
            vlm_temperature=read_float("DFLASH_VLM_TEMPERATURE", 0.0),
            vlm_prompt=os.environ.get("DFLASH_VLM_PROMPT", DEFAULT_VLM_PROMPT),
            vlm_input_dir=Path(
                os.environ.get("DFLASH_VLM_INPUT_DIR", str(workspace / ".artifacts/dflash/vlm-inputs"))
            ).expanduser(),
            log_path=log_path,
            backend_log_path=backend_log_path,
        )


class JsonLogger:
    def __init__(self, path: Path):
        self.path = path
        self.lock = threading.Lock()
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def write(self, level: str, event: str, **fields: object) -> None:
        record = {"ts": utc_now(), "level": level, "event": event, **fields}
        line = json.dumps(record, ensure_ascii=True, separators=(",", ":"))
        with self.lock:
            with self.path.open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")


class GatewayError(RuntimeError):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


class BackendManager:
    def __init__(self, config: GatewayConfig, logger: JsonLogger):
        self.config = config
        self.logger = logger
        self.process: subprocess.Popen[bytes] | None = None
        self.active_model: ModelSpec | None = None
        self.state = "stopped"
        self.last_activity = time.monotonic()
        self.in_flight = 0
        self.crash_times: list[float] = []
        self.crash_block_until: float | None = None
        self.lock = threading.RLock()
        self.start_lock = threading.Lock()
        self.stop_event = threading.Event()
        self.idle_thread = threading.Thread(target=self._idle_loop, name="dflash-gateway-idle", daemon=True)
        self.idle_thread.start()

    def shutdown(self) -> None:
        self.stop_event.set()
        self.stop_backend(reason="gateway_shutdown")

    def mark_request_start(self) -> None:
        with self.lock:
            self.in_flight += 1

    def mark_request_end(self) -> None:
        with self.lock:
            self.in_flight = max(0, self.in_flight - 1)
            self.last_activity = time.monotonic()

    def snapshot(self) -> dict[str, object]:
        with self.lock:
            process = self.process
            pid = process.pid if process and process.poll() is None else None
            last_idle_s = round(time.monotonic() - self.last_activity, 3)
            cooldown_remaining_s = self._crash_cooldown_remaining_locked(time.monotonic())
            return {
                "state": self.state,
                "gateway": f"http://{self.config.host}:{self.config.port}",
                "backend": self.config.backend_base_url,
                "backend_pid": pid,
                "backend_owned": process is not None,
                "active_model": self.active_model.id if self.active_model else None,
                "active_draft": self.active_model.draft if self.active_model else None,
                "available_models": [spec.id for spec in self.config.models],
                "in_flight": self.in_flight,
                "idle_seconds": last_idle_s,
                "idle_timeout_seconds": self.config.idle_timeout_s,
                "start_backend": self.config.start_backend,
                "vlm_enabled": self.config.vlm_enabled,
                "vlm_model": self.config.vlm_model,
                "backend_crash_count": len(self.crash_times),
                "backend_crash_window_seconds": self.config.crash_window_s,
                "backend_crash_cooldown_remaining_seconds": cooldown_remaining_s,
            }

    def ensure_ready(self, request_id: str, model: ModelSpec) -> None:
        with self.lock:
            running_different_model = (
                self.process is not None
                and self.process.poll() is None
                and self.active_model is not None
                and self.active_model != model
            )
            active_model = self.active_model.id if self.active_model else None
            in_flight = self.in_flight
        if running_different_model:
            if in_flight > 1:
                raise GatewayError(409, "Cannot switch models while another request is in flight")
            self.logger.write(
                "INFO",
                "backend_model_switch",
                request_id=request_id,
                from_model=active_model,
                to_model=model.id,
                to_draft=model.draft,
            )
            self.stop_backend(reason="model_switch", force=True)

        if self._probe_backend() and self._backend_matches(model):
            self._set_ready_from_probe()
            return

        with self.start_lock:
            if self._probe_backend() and self._backend_matches(model):
                self._set_ready_from_probe()
                return

            if self._probe_backend() and not self._backend_matches(model):
                with self.lock:
                    active_model = self.active_model.id if self.active_model else None
                    in_flight = self.in_flight
                if active_model is None:
                    raise GatewayError(
                        409,
                        "A backend is already running but the gateway does not own its model state; stop it before switching models",
                    )
                if in_flight > 1:
                    raise GatewayError(409, "Cannot switch models while another request is in flight")
                self.logger.write(
                    "INFO",
                    "backend_model_switch",
                    request_id=request_id,
                    from_model=active_model,
                    to_model=model.id,
                    to_draft=model.draft,
                )
                self.stop_backend(reason="model_switch", force=True)

            with self.lock:
                process = self.process
                if process is not None and process.poll() is not None:
                    self._record_backend_exit_locked(
                        request_id=request_id,
                        event="backend_exited_before_ready",
                        process=process,
                    )
                    self.process = None
                    self.active_model = None
                    self.state = "failed"

            self._raise_if_crash_circuit_open(request_id)

            if not self.config.start_backend:
                raise GatewayError(503, "Backend is not running and gateway auto-start is disabled")

            with self.lock:
                should_spawn = self.process is None or self.process.poll() is not None
            if should_spawn:
                self._spawn_backend(request_id, model)

            deadline = time.monotonic() + self.config.start_timeout_s
            last_log = 0.0
            while time.monotonic() < deadline:
                if self._probe_backend():
                    with self.lock:
                        self.state = "ready"
                        self.active_model = model
                        pid = self.process.pid if self.process else None
                    self.logger.write(
                        "SUCCESS",
                        "backend_ready",
                        request_id=request_id,
                        pid=pid,
                        model=model.id,
                        draft=model.draft,
                    )
                    return

                with self.lock:
                    process = self.process
                    if process is None:
                        self.state = "failed"
                        self.logger.write(
                            "ERROR",
                            "backend_missing_during_start",
                            request_id=request_id,
                        )
                        raise GatewayError(503, "Backend exited during startup")
                    if process.poll() is not None:
                        self.state = "failed"
                        self._record_backend_exit_locked(
                            request_id=request_id,
                            event="backend_exited_during_start",
                            process=process,
                        )
                        self.process = None
                        self.active_model = None
                        raise GatewayError(503, "Backend exited during startup")

                now = time.monotonic()
                if now - last_log >= 15:
                    self.logger.write("INFO", "backend_start_wait", request_id=request_id)
                    last_log = now
                time.sleep(self.config.poll_interval_s)

            with self.lock:
                self.state = "failed"
            raise GatewayError(503, "Backend did not become ready before startup timeout")

    def backend_is_ready(self) -> bool:
        if not self._probe_backend():
            return False
        self._set_ready_from_probe()
        return True

    def stop_backend(self, reason: str, force: bool = False) -> dict[str, object]:
        with self.lock:
            process = self.process
            if process is None:
                self.state = "stopped" if self.state != "external_ready" else "external_ready"
                return {"stopped": False, "reason": "no_owned_backend"}
            if self.in_flight > 0 and reason != "gateway_shutdown" and not force:
                return {"stopped": False, "reason": "requests_in_flight", "in_flight": self.in_flight}
            self.state = "stopping"
            pid = process.pid

        self.logger.write("INFO", "backend_stop_start", reason=reason, pid=pid, force=force)
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=self.config.shutdown_grace_s)
            except subprocess.TimeoutExpired:
                self.logger.write("WARNING", "backend_stop_kill", reason=reason, pid=pid, force=force)
                process.kill()
                process.wait(timeout=10)

        exit_code = process.returncode
        with self.lock:
            if self.process is process:
                self.process = None
                self.active_model = None
                self.state = "stopped"
                self.last_activity = time.monotonic()
        self.logger.write("SUCCESS", "backend_stop_end", reason=reason, pid=pid, exit_code=exit_code, force=force)
        return {"stopped": True, "pid": pid, "exit_code": exit_code}

    def _spawn_backend(self, request_id: str, model: ModelSpec) -> None:
        command = shlex.split(self.config.backend_command) if self.config.backend_command else self._internal_backend_command(model)
        if not command:
            raise GatewayError(500, "DFLASH_GATEWAY_BACKEND_COMMAND is empty")

        env = os.environ.copy()
        env["DFLASH_HOST"] = self.config.backend_host
        env["DFLASH_PORT"] = str(self.config.backend_port)
        env["DFLASH_MODEL"] = model.id
        env["DFLASH_DRAFT"] = model.draft
        self.config.backend_log_path.parent.mkdir(parents=True, exist_ok=True)
        backend_log = self.config.backend_log_path.open("ab")
        try:
            process = subprocess.Popen(
                command,
                cwd=str(self.config.workspace),
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=backend_log,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        except OSError as exc:
            backend_log.close()
            self.logger.write(
                "ERROR",
                "backend_spawn_failed",
                request_id=request_id,
                command=command,
                error=repr(exc),
            )
            raise GatewayError(500, f"Failed to spawn backend: {exc}") from exc

        backend_log.close()
        with self.lock:
            self.process = process
            self.active_model = model
            self.state = "starting"
            self.last_activity = time.monotonic()
        self.logger.write(
            "INFO",
            "backend_spawned",
            request_id=request_id,
            pid=process.pid,
            command=command,
            model=model.id,
            draft=model.draft,
        )

    def _internal_backend_command(self, model: ModelSpec) -> list[str]:
        workspace = self.config.workspace
        dflash_bin = os.environ.get("DFLASH_BIN", str(workspace / ".venv/bin/dflash"))
        profile = os.environ.get("DFLASH_PROFILE", "balanced")
        diagnostics = os.environ.get("DFLASH_DIAGNOSTICS", "basic")
        max_ctx = os.environ.get("DFLASH_MAX_CTX", "24000")
        prefill_step_size = os.environ.get("DFLASH_PREFILL_STEP_SIZE", "4096")
        prefix_cache_max_entries = os.environ.get("DFLASH_PREFIX_CACHE_MAX_ENTRIES", "4")
        prefix_cache_max_bytes = os.environ.get("DFLASH_PREFIX_CACHE_MAX_BYTES", "8589934592")
        command = [
            dflash_bin,
            "serve",
            "--model",
            model.id,
            "--draft",
            model.draft,
            "--host",
            self.config.backend_host,
            "--port",
            str(self.config.backend_port),
            "--profile",
            profile,
            "--diagnostics",
            diagnostics,
            "--dflash-max-ctx",
            max_ctx,
            "--prefill-step-size",
            prefill_step_size,
            "--prefix-cache-max-entries",
            prefix_cache_max_entries,
            "--prefix-cache-max-bytes",
            prefix_cache_max_bytes,
            "--fastpath-max-tokens",
            "0",
        ]
        prefix_cache_l2 = os.environ.get("DFLASH_PREFIX_CACHE_L2", "0").lower()
        if prefix_cache_l2 in {"1", "true", "yes", "on"}:
            command.extend(
                [
                    "--prefix-cache-l2",
                    "--prefix-cache-l2-dir",
                    os.environ.get("DFLASH_PREFIX_CACHE_L2_DIR", str(workspace / ".artifacts/dflash/prefix-l2")),
                    "--prefix-cache-l2-max-bytes",
                    os.environ.get("DFLASH_PREFIX_CACHE_L2_MAX_BYTES", "53687091200"),
                ]
            )
        return command

    def _set_ready_from_probe(self) -> None:
        with self.lock:
            if self.process is not None and self.process.poll() is None:
                self.state = "ready"
            else:
                self.state = "external_ready"
            self.last_activity = time.monotonic()

    def _probe_backend(self) -> bool:
        try:
            conn = http.client.HTTPConnection(
                self.config.backend_host,
                self.config.backend_port,
                timeout=self.config.ready_timeout_s,
            )
            conn.request("GET", "/v1/models", headers={"Connection": "close"})
            response = conn.getresponse()
            response.read()
            return 200 <= response.status < 300
        except OSError:
            return False
        finally:
            with contextlib.suppress(Exception):
                conn.close()  # type: ignore[name-defined]

    def _backend_matches(self, model: ModelSpec) -> bool:
        with self.lock:
            return self.active_model == model

    def _idle_loop(self) -> None:
        while not self.stop_event.wait(5):
            with self.lock:
                process = self.process
                if process is None or process.poll() is not None:
                    if process is not None:
                        self._record_backend_exit_locked(
                            request_id=None,
                            event="backend_process_exited",
                            process=process,
                        )
                        self.process = None
                        self.active_model = None
                        self.state = "failed" if self.state == "starting" else "stopped"
                    continue
                if self.state not in {"ready", "failed"}:
                    continue
                idle_s = time.monotonic() - self.last_activity
                if self.in_flight > 0 or idle_s < self.config.idle_timeout_s:
                    continue
            self.stop_backend(reason="idle_timeout")

    def _crash_cooldown_remaining_locked(self, now: float) -> float:
        if self.crash_block_until is None:
            return 0.0
        remaining = self.crash_block_until - now
        if remaining <= 0:
            self.crash_block_until = None
            self._prune_crashes_locked(now)
            return 0.0
        return round(remaining, 3)

    def _raise_if_crash_circuit_open(self, request_id: str) -> None:
        with self.lock:
            remaining = self._crash_cooldown_remaining_locked(time.monotonic())
            crash_count = len(self.crash_times)
        if remaining <= 0:
            return
        self.logger.write(
            "ERROR",
            "backend_crash_circuit_reject",
            request_id=request_id,
            crash_count=crash_count,
            crash_window_s=self.config.crash_window_s,
            cooldown_remaining_s=remaining,
        )
        raise GatewayError(
            503,
            f"Backend auto-start paused after repeated crashes; retry after {remaining:.1f}s",
        )

    def _record_backend_exit_locked(
        self,
        request_id: str | None,
        event: str,
        process: subprocess.Popen[bytes],
    ) -> None:
        exit_code = process.returncode
        level = "ERROR" if exit_code not in {0, None} else "INFO"
        self.logger.write(
            level,
            event,
            request_id=request_id,
            pid=process.pid,
            exit_code=exit_code,
            state=self.state,
        )
        if exit_code in {0, None} or self.config.max_backend_crashes <= 0:
            return

        now = time.monotonic()
        self.crash_times.append(now)
        self._prune_crashes_locked(now)
        crash_count = len(self.crash_times)
        self.logger.write(
            "ERROR",
            "backend_crash_recorded",
            request_id=request_id,
            pid=process.pid,
            exit_code=exit_code,
            crash_count=crash_count,
            max_backend_crashes=self.config.max_backend_crashes,
            crash_window_s=self.config.crash_window_s,
        )
        if crash_count >= self.config.max_backend_crashes:
            self.crash_block_until = now + self.config.crash_cooldown_s
            self.logger.write(
                "ERROR",
                "backend_crash_circuit_open",
                request_id=request_id,
                crash_count=crash_count,
                crash_window_s=self.config.crash_window_s,
                cooldown_s=self.config.crash_cooldown_s,
            )

    def _prune_crashes_locked(self, now: float) -> None:
        cutoff = now - self.config.crash_window_s
        self.crash_times = [ts for ts in self.crash_times if ts >= cutoff]


class GatewayServer(http.server.ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address: tuple[str, int], handler: type[http.server.BaseHTTPRequestHandler], manager: BackendManager, logger: JsonLogger):
        super().__init__(address, handler)
        self.manager = manager
        self.logger = logger
        self.config = manager.config


class GatewayHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "DFlashOnDemandGateway/1.0"

    def do_GET(self) -> None:
        self._handle()

    def do_POST(self) -> None:
        self._handle()

    def do_PUT(self) -> None:
        self._handle()

    def do_PATCH(self) -> None:
        self._handle()

    def do_DELETE(self) -> None:
        self._handle()

    def do_OPTIONS(self) -> None:
        if self.path.startswith("/gateway/"):
            self._send_json(200, {})
            return
        self._handle()

    def do_HEAD(self) -> None:
        self._handle()

    @property
    def manager(self) -> BackendManager:
        return self.server.manager  # type: ignore[attr-defined]

    @property
    def logger(self) -> JsonLogger:
        return self.server.logger  # type: ignore[attr-defined]

    @property
    def config(self) -> GatewayConfig:
        return self.server.config  # type: ignore[attr-defined]

    def log_message(self, fmt: str, *args: object) -> None:
        self.logger.write("DEBUG", "http_access", client=self.client_address[0], message=fmt % args)

    def _select_model_for_request(
        self,
        request_id: str,
        route: str,
        content_type: str,
        body: bytes | None,
    ) -> ModelSpec:
        requested_model: str | None = None
        if route in {"/v1/chat/completions", "/v1/responses"} and body and "application/json" in content_type.lower():
            try:
                payload = json.loads(body)
            except json.JSONDecodeError as exc:
                raise GatewayError(400, f"Invalid JSON request body: {exc}") from exc
            if isinstance(payload, dict):
                value = payload.get("model")
                if isinstance(value, str):
                    requested_model = value

        model = self.config.model_spec(requested_model)
        if model is None:
            self.logger.write(
                "ERROR",
                "unsupported_model",
                request_id=request_id,
                requested_model=requested_model,
                available_models=[spec.id for spec in self.config.models],
            )
            raise GatewayError(404, f"Unsupported DFlash model: {requested_model}")

        self.logger.write(
            "INFO",
            "request_model_selected",
            request_id=request_id,
            requested_model=requested_model,
            model=model.id,
            draft=model.draft,
        )
        return model

    def _handle(self) -> None:
        request_id = self.headers.get("X-Request-ID") or str(uuid.uuid4())
        started = time.monotonic()
        route = urlsplit(self.path).path
        if route == "/" or route == "/gateway/health":
            self._send_json(200, {"ok": True, **self.manager.snapshot()}, request_id=request_id)
            return
        if route == "/gateway/metrics":
            self._send_json(200, self.manager.snapshot(), request_id=request_id)
            return
        if route == "/v1/models" and self.command in {"GET", "HEAD"}:
            self._send_json(200, models_payload(self.config.models), request_id=request_id)
            return
        if route == "/gateway/stop" and self.command == "POST":
            params = parse_qs(urlsplit(self.path).query)
            force = (params.get("force") or ["0"])[0].lower() in {"1", "true", "yes", "on"}
            result = self.manager.stop_backend(reason="manual", force=force)
            self._send_json(200, {"ok": True, **result, **self.manager.snapshot()}, request_id=request_id)
            return

        self.manager.mark_request_start()
        request_bytes = 0
        response_status = 0
        try:
            self.logger.write(
                "INFO",
                "request_start",
                request_id=request_id,
                method=self.command,
                path=self.path,
                client=self.client_address[0],
            )
            request_bytes = self._content_length()
            body = self.rfile.read(request_bytes) if request_bytes > 0 else None
            body = self._prepare_multimodal_request(
                request_id=request_id,
                route=route,
                content_type=self.headers.get("Content-Type", ""),
                body=body,
            )
            if route == "/metrics":
                if not self.manager.backend_is_ready():
                    raise GatewayError(503, "Backend metrics unavailable because backend is not ready")
            else:
                model = self._select_model_for_request(
                    request_id=request_id,
                    route=route,
                    content_type=self.headers.get("Content-Type", ""),
                    body=body,
                )
                self.manager.ensure_ready(request_id, model)
            if route == "/v1/responses" and self.command == "POST":
                response_status = self._responses_proxy(request_id, body)
            else:
                response_status = self._proxy(request_id, body)
        except GatewayError as exc:
            response_status = exc.status
            self.logger.write("ERROR", "request_gateway_error", request_id=request_id, status=exc.status, error=exc.message)
            self._send_json(exc.status, {"error": exc.message, "request_id": request_id}, request_id=request_id)
        except Exception as exc:
            response_status = 502
            self.logger.write("ERROR", "request_unhandled_error", request_id=request_id, error=repr(exc))
            self._send_json(502, {"error": "Gateway proxy failed", "request_id": request_id}, request_id=request_id)
        finally:
            self.manager.mark_request_end()
            duration_ms = round((time.monotonic() - started) * 1000, 3)
            self.logger.write(
                "SUCCESS" if 200 <= response_status < 500 else "ERROR",
                "request_end",
                request_id=request_id,
                method=self.command,
                path=self.path,
                request_bytes=request_bytes,
                status=response_status,
                duration_ms=duration_ms,
            )

    def _prepare_multimodal_request(
        self,
        request_id: str,
        route: str,
        content_type: str,
        body: bytes | None,
    ) -> bytes | None:
        if route not in {"/v1/chat/completions", "/v1/responses"}:
            return body
        if body is None or "application/json" not in content_type.lower():
            return body

        try:
            payload = json.loads(body)
        except json.JSONDecodeError:
            return body
        if not isinstance(payload, dict):
            return body

        image_refs = self._image_refs_from_payload(route, payload)
        if not image_refs:
            return body
        if not self.config.vlm_enabled:
            raise GatewayError(400, "Image input was provided but DFLASH_VLM_ENABLED is disabled")

        request_text = self._text_from_payload(payload)
        self.logger.write(
            "INFO",
            "vlm_preprocess_start",
            request_id=request_id,
            model=self.config.vlm_model,
            image_count=len(image_refs),
            request_text_chars=len(request_text),
        )
        self.manager.stop_backend(reason="vlm_preprocess", force=True)
        images = self._materialize_image_refs(request_id, image_refs)
        summary = self._run_vlm_summary(request_id, images, request_text)

        rewritten_payload = copy.deepcopy(payload)
        rewritten_payload = self._drop_image_parts(route, rewritten_payload)
        self._append_vision_summary(route, rewritten_payload, summary)
        rewritten = json.dumps(rewritten_payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self.logger.write(
            "SUCCESS",
            "vlm_preprocess_end",
            request_id=request_id,
            model=self.config.vlm_model,
            image_count=len(images),
            summary_chars=len(summary),
            original_bytes=len(body),
            rewritten_bytes=len(rewritten),
        )
        return rewritten

    def _image_refs_from_payload(self, route: str, payload: dict[str, object]) -> list[str]:
        refs: list[str] = []
        if route == "/v1/chat/completions":
            messages = payload.get("messages")
            if isinstance(messages, list):
                for message in messages:
                    if isinstance(message, dict):
                        refs.extend(self._image_refs_from_content(message.get("content")))
            return refs

        response_input = payload.get("input")
        if isinstance(response_input, list):
            for item in response_input:
                if isinstance(item, dict):
                    refs.extend(self._image_refs_from_content(item.get("content")))
                else:
                    refs.extend(self._image_refs_from_content(item))
        elif isinstance(response_input, dict):
            refs.extend(self._image_refs_from_content(response_input.get("content")))
        return refs

    def _image_refs_from_content(self, content: object) -> list[str]:
        if isinstance(content, list):
            refs: list[str] = []
            for item in content:
                refs.extend(self._image_refs_from_content(item))
            return refs
        if not isinstance(content, dict):
            return []

        item_type = content.get("type")
        if item_type not in {"input_image", "image_url"}:
            nested = content.get("content")
            return self._image_refs_from_content(nested) if nested is not None else []

        value = content.get("image_url") or content.get("url") or content.get("image")
        if isinstance(value, dict):
            value = value.get("url")
        return [value] if isinstance(value, str) and value else []

    def _text_from_payload(self, payload: dict[str, object]) -> str:
        pieces: list[str] = []
        instructions = payload.get("instructions")
        if isinstance(instructions, str) and instructions:
            pieces.append(instructions)
        for key in ("input", "messages"):
            value = payload.get(key)
            text = self._responses_content_to_text(value)
            if text:
                pieces.append(text)
        return "\n\n".join(pieces)

    def _materialize_image_refs(self, request_id: str, refs: list[str]) -> list[str]:
        images: list[str] = []
        request_dir = self.config.vlm_input_dir
        if not request_dir.is_absolute():
            request_dir = self.config.workspace / request_dir
        request_dir = request_dir / request_id

        for index, ref in enumerate(refs, start=1):
            if ref.startswith("data:"):
                request_dir.mkdir(parents=True, exist_ok=True)
                images.append(str(self._write_data_url_image(request_dir, index, ref)))
                continue
            if ref.startswith("file://"):
                images.append(urlsplit(ref).path)
                continue
            if "://" in ref:
                images.append(ref)
                continue
            path = Path(ref).expanduser()
            if not path.is_absolute():
                path = self.config.workspace / path
            images.append(str(path))
        return images

    def _write_data_url_image(self, directory: Path, index: int, data_url: str) -> Path:
        header, separator, payload = data_url.partition(",")
        if separator != "," or ";base64" not in header:
            raise GatewayError(400, "Only base64 data URL image inputs are supported")
        mime = header.removeprefix("data:").split(";", 1)[0].lower()
        extension = {
            "image/jpeg": "jpg",
            "image/jpg": "jpg",
            "image/png": "png",
            "image/webp": "webp",
            "image/gif": "gif",
        }.get(mime, "img")
        try:
            raw = base64.b64decode(payload, validate=True)
        except ValueError as exc:
            raise GatewayError(400, "Invalid base64 image data URL") from exc
        path = directory / f"image-{index}.{extension}"
        path.write_bytes(raw)
        return path

    def _run_vlm_summary(self, request_id: str, images: list[str], request_text: str) -> str:
        model_dir = model_cache_dir(hf_hub_cache_root(), self.config.vlm_model)
        if not has_hf_snapshot(model_dir):
            raise GatewayError(
                424,
                f"VLM model is not downloaded in the project cache: {self.config.vlm_model}",
            )
        if not self.config.vlm_python.is_file():
            raise GatewayError(500, f"VLM Python executable not found: {self.config.vlm_python}")
        if not self.config.vlm_summarizer.is_file():
            raise GatewayError(500, f"VLM summarizer script not found: {self.config.vlm_summarizer}")

        prompt = self.config.vlm_prompt
        if request_text:
            prompt = f"{prompt}\n\nUser request/context:\n{request_text}"
        request = {
            "model": self.config.vlm_model,
            "images": images,
            "prompt": prompt,
            "max_tokens": self.config.vlm_max_tokens,
            "temperature": self.config.vlm_temperature,
        }
        started = time.monotonic()
        try:
            completed = subprocess.run(
                [str(self.config.vlm_python), str(self.config.vlm_summarizer)],
                input=json.dumps(request, ensure_ascii=False).encode("utf-8"),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                cwd=str(self.config.workspace),
                env=os.environ.copy(),
                timeout=self.config.vlm_timeout_s,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            self.logger.write("ERROR", "vlm_timeout", request_id=request_id, timeout_s=self.config.vlm_timeout_s)
            raise GatewayError(504, "VLM preprocessing timed out") from exc

        duration_ms = round((time.monotonic() - started) * 1000, 3)
        if completed.returncode != 0:
            stderr = completed.stderr.decode("utf-8", "replace")[-4000:]
            self.logger.write(
                "ERROR",
                "vlm_failed",
                request_id=request_id,
                returncode=completed.returncode,
                duration_ms=duration_ms,
                stderr=stderr,
            )
            raise GatewayError(502, f"VLM preprocessing failed: {stderr}")

        try:
            result = json.loads(completed.stdout)
        except json.JSONDecodeError as exc:
            stdout = completed.stdout.decode("utf-8", "replace")[-4000:]
            self.logger.write("ERROR", "vlm_invalid_json", request_id=request_id, duration_ms=duration_ms, stdout=stdout)
            raise GatewayError(502, "VLM preprocessing returned invalid JSON") from exc
        text = result.get("text") if isinstance(result, dict) else None
        if not isinstance(text, str) or not text:
            raise GatewayError(502, "VLM preprocessing returned an empty summary")
        self.logger.write("SUCCESS", "vlm_summary", request_id=request_id, duration_ms=duration_ms, summary_chars=len(text))
        return text

    def _drop_image_parts(self, route: str, payload: dict[str, object]) -> dict[str, object]:
        if route == "/v1/chat/completions":
            messages = payload.get("messages")
            if isinstance(messages, list):
                for message in messages:
                    if isinstance(message, dict):
                        message["content"] = self._drop_image_parts_from_content(message.get("content"))
            return payload

        response_input = payload.get("input")
        if isinstance(response_input, list):
            for item in response_input:
                if isinstance(item, dict):
                    item["content"] = self._drop_image_parts_from_content(item.get("content"))
        elif isinstance(response_input, dict):
            response_input["content"] = self._drop_image_parts_from_content(response_input.get("content"))
        return payload

    def _drop_image_parts_from_content(self, content: object) -> object:
        if isinstance(content, list):
            kept = []
            for item in content:
                if isinstance(item, dict) and item.get("type") in {"input_image", "image_url"}:
                    continue
                kept.append(self._drop_image_parts_from_content(item))
            return kept
        if isinstance(content, dict) and content.get("type") not in {"input_image", "image_url"}:
            rewritten = dict(content)
            if "content" in rewritten:
                rewritten["content"] = self._drop_image_parts_from_content(rewritten["content"])
            return rewritten
        return content

    def _append_vision_summary(self, route: str, payload: dict[str, object], summary: str) -> None:
        summary_text = f"画像解析結果（{self.config.vlm_model}）:\n{summary}"
        if route == "/v1/chat/completions":
            messages = payload.setdefault("messages", [])
            if not isinstance(messages, list):
                payload["messages"] = messages = []
            messages.append({"role": "user", "content": summary_text})
            return

        response_input = payload.setdefault("input", [])
        summary_item = {"role": "user", "content": [{"type": "input_text", "text": summary_text}]}
        if isinstance(response_input, list):
            response_input.append(summary_item)
        else:
            payload["input"] = [response_input, summary_item]

    def _responses_proxy(self, request_id: str, body: bytes | None) -> int:
        payload = self._read_json_object(body)
        tools = self._responses_tools_from_payload(payload)
        tool_choice = payload.get("tool_choice")
        tools_enabled = bool(tools) and not self._tool_choice_disables_tools(tool_choice)
        if tools:
            self.logger.write(
                "INFO",
                "responses_tools_received",
                request_id=request_id,
                tools_count=len(tools),
                tools_enabled=tools_enabled,
                tool_names=[self._tool_name(tool) for tool in tools],
            )
        chat_payload = self._responses_payload_to_chat(payload, tools=tools if tools_enabled else [], tool_choice=tool_choice)
        stream_requested = bool(payload.get("stream", False))
        if tools_enabled:
            # Tool calls have to be parsed from the full backend response before
            # they can be emitted as Responses API output items.
            chat_payload["stream"] = False
        if stream_requested:
            if tools_enabled:
                return self._responses_tool_aware_stream_proxy(request_id, chat_payload, tools)
            return self._responses_stream_proxy(request_id, chat_payload)
        return self._responses_json_proxy(request_id, chat_payload, tools if tools_enabled else [])

    def _read_json_object(self, body: bytes | None) -> dict[str, object]:
        if body is None or body == b"":
            return {}
        try:
            value = json.loads(body)
        except json.JSONDecodeError as exc:
            raise GatewayError(400, f"Invalid JSON request body: {exc}") from exc
        if not isinstance(value, dict):
            raise GatewayError(400, "JSON request body must be an object")
        return value

    def _responses_payload_to_chat(
        self,
        payload: dict[str, object],
        tools: list[dict[str, object]] | None = None,
        tool_choice: object = None,
    ) -> dict[str, object]:
        model = payload.get("model")
        if not isinstance(model, str) or not model:
            default_model = self.config.default_model
            if default_model is None:
                raise GatewayError(404, "No DFlash model is configured")
            model = default_model.id

        messages: list[dict[str, str]] = []
        instructions = payload.get("instructions")
        if isinstance(instructions, str) and instructions:
            messages.append({"role": "system", "content": instructions})
        if tools:
            messages.append({"role": "system", "content": self._responses_tool_prompt(tools, tool_choice)})

        if isinstance(payload.get("messages"), list):
            for item in payload["messages"]:  # type: ignore[index]
                message = self._responses_item_to_chat_message(item)
                if message is not None:
                    messages.append(message)
        else:
            response_input = payload.get("input")
            if response_input is None:
                response_input = ""
            if isinstance(response_input, list):
                for item in response_input:
                    message = self._responses_item_to_chat_message(item)
                    if message is not None:
                        messages.append(message)
            else:
                text = self._responses_content_to_text(response_input)
                if text:
                    messages.append({"role": "user", "content": text})

        if not messages:
            messages.append({"role": "user", "content": ""})

        chat_payload: dict[str, object] = {
            "model": model,
            "messages": messages,
            "stream": bool(payload.get("stream", False)),
        }
        if "max_output_tokens" in payload:
            chat_payload["max_tokens"] = payload["max_output_tokens"]
        elif "max_tokens" in payload:
            chat_payload["max_tokens"] = payload["max_tokens"]
        else:
            chat_payload["max_tokens"] = self.config.default_chat_max_tokens
        for key in ("temperature", "top_p", "stop", "presence_penalty", "frequency_penalty"):
            if key in payload:
                chat_payload[key] = payload[key]
        if tools:
            self._cap_tool_max_tokens(chat_payload)
        return chat_payload

    def _responses_item_to_chat_message(self, item: object) -> dict[str, str] | None:
        if isinstance(item, str):
            return {"role": "user", "content": item}
        if not isinstance(item, dict):
            text = self._responses_content_to_text(item)
            return {"role": "user", "content": text} if text else None

        role_value = item.get("role", "user")
        role = role_value if isinstance(role_value, str) else "user"
        if role not in {"system", "user", "assistant", "tool"}:
            role = "user"

        item_type = item.get("type")
        if item_type == "function_call_output":
            call_id = item.get("call_id")
            output = self._responses_content_to_text(item.get("output", ""))
            text = f"Tool result for call_id={call_id}:\n{output}" if call_id else f"Tool result:\n{output}"
            return {"role": "user", "content": text}
        if item_type == "custom_tool_call_output":
            call_id = item.get("call_id")
            output = self._responses_content_to_text(item.get("output", ""))
            text = f"Custom tool result for call_id={call_id}:\n{output}" if call_id else f"Custom tool result:\n{output}"
            return {"role": "user", "content": text}
        if item_type == "function_call":
            name = item.get("name", "")
            arguments = item.get("arguments", "")
            return {"role": "assistant", "content": f"Tool call requested: {name}\nArguments: {arguments}"}
        if item_type == "custom_tool_call":
            name = item.get("name", "")
            tool_input = item.get("input", "")
            return {"role": "assistant", "content": f"Custom tool call requested: {name}\nInput: {tool_input}"}
        if item_type in {"mcp_call", "shell_call", "code_interpreter_call"}:
            name = item.get("name", item_type)
            output = item.get("output", item.get("error", ""))
            text = self._responses_content_to_text(output)
            return {"role": "user", "content": f"Tool result for {name}:\n{text}"}
        if role == "tool":
            content = item.get("content", item.get("text", item.get("output", "")))
            text = self._responses_content_to_text(content)
            return {"role": "user", "content": f"Tool result:\n{text}"}
        else:
            content = item.get("content", item.get("text", item.get("output", "")))
        text = self._responses_content_to_text(content)
        return {"role": role, "content": text} if text or role == "user" else None

    def _responses_content_to_text(self, content: object) -> str:
        if content is None:
            return ""
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            parts = [self._responses_content_to_text(item) for item in content]
            return "\n".join(part for part in parts if part)
        if isinstance(content, dict):
            for key in ("text", "output", "content"):
                value = content.get(key)
                if isinstance(value, (str, list, dict)):
                    text = self._responses_content_to_text(value)
                    if text:
                        return text
            return ""
        return str(content)

    def _responses_tools_from_payload(self, payload: dict[str, object]) -> list[dict[str, object]]:
        raw_tools = payload.get("tools")
        if not isinstance(raw_tools, list):
            return []
        tools: list[dict[str, object]] = []
        for raw_tool in raw_tools:
            if not isinstance(raw_tool, dict):
                continue
            if self._tool_name(raw_tool):
                tools.append(raw_tool)
        return tools

    def _tool_choice_disables_tools(self, tool_choice: object) -> bool:
        return isinstance(tool_choice, str) and tool_choice == "none"

    def _cap_tool_max_tokens(self, chat_payload: dict[str, object]) -> None:
        cap = read_int("DFLASH_GATEWAY_TOOL_MAX_TOKENS", 1024)
        if cap <= 0:
            return
        value = chat_payload.get("max_tokens")
        if isinstance(value, bool):
            return
        if isinstance(value, (int, float)) and value > cap:
            chat_payload["max_tokens"] = cap

    def _tool_name(self, tool: dict[str, object]) -> str | None:
        name = tool.get("name")
        if isinstance(name, str) and name:
            return name
        function = tool.get("function")
        if isinstance(function, dict):
            function_name = function.get("name")
            if isinstance(function_name, str) and function_name:
                return function_name
        return None

    def _tool_kind(self, tool: dict[str, object]) -> str:
        raw_type = tool.get("type")
        if isinstance(raw_type, str) and raw_type in {"custom", "custom_tool", "custom_tool_call"}:
            return "custom"
        return "function"

    def _responses_tool_prompt(self, tools: list[dict[str, object]], tool_choice: object) -> str:
        compact_tools = [self._compact_tool_for_prompt(tool) for tool in tools]
        choice_text = "auto"
        if isinstance(tool_choice, str):
            choice_text = tool_choice
        elif isinstance(tool_choice, dict):
            choice_text = json.dumps(tool_choice, ensure_ascii=False, separators=(",", ":"))
        tools_json = self._tools_json_for_prompt(compact_tools)
        example = self._tool_call_example_for_prompt(compact_tools)
        return (
            "You can request tools. When a tool is needed, output exactly one JSON object and no markdown.\n"
            'Use this format: {"tool_calls":[{"name":"tool_name","arguments":{}}]}\n'
            "Never output shell commands, file paths, <tool_code>, <tool_call>, or prose when a tool should run.\n"
            "If the user asks to inspect files, list directories, run a command, check local state, or verify something on this machine, request a tool first.\n"
            "If no tool is needed, answer normally in plain text.\n"
            "After receiving a tool result in the conversation, continue with the final answer or request another tool.\n"
            f"{example}\n"
            f"tool_choice={choice_text}\n"
            f"available_tools={tools_json}"
        )

    def _tool_call_example_for_prompt(self, compact_tools: list[dict[str, object]]) -> str:
        for tool in compact_tools:
            name = tool.get("name")
            if not isinstance(name, str) or not name:
                continue
            lowered = name.lower()
            if not any(marker in lowered for marker in ("exec", "shell", "bash", "command", "terminal")):
                continue
            argument_name = "cmd"
            parameters = tool.get("parameters")
            if isinstance(parameters, dict):
                properties = parameters.get("properties")
                if isinstance(properties, dict):
                    for candidate in ("cmd", "command", "script", "input"):
                        if candidate in properties:
                            argument_name = candidate
                            break
            return f'Example for running pwd: {{"tool_calls":[{{"name":"{name}","arguments":{{"{argument_name}":"pwd"}}}}]}}'
        return 'Example: {"tool_calls":[{"name":"tool_name","arguments":{}}]}'

    def _compact_tool_for_prompt(self, tool: dict[str, object]) -> dict[str, object]:
        name = self._tool_name(tool)
        compact: dict[str, object] = {"type": self._tool_kind(tool), "name": name or ""}
        description = tool.get("description")
        parameters = tool.get("parameters", tool.get("input_schema"))
        function = tool.get("function")
        if isinstance(function, dict):
            description = function.get("description", description)
            parameters = function.get("parameters", parameters)
        if isinstance(description, str) and description:
            compact["description"] = self._shorten_text(description, read_int("DFLASH_GATEWAY_TOOL_DESCRIPTION_CHARS", 180))
        if isinstance(parameters, dict):
            compact["parameters"] = self._compact_json_schema(parameters)
        return compact

    def _tools_json_for_prompt(self, compact_tools: list[dict[str, object]]) -> str:
        max_chars = read_int("DFLASH_GATEWAY_TOOL_PROMPT_CHARS", 12000)
        tools_json = json.dumps(compact_tools, ensure_ascii=False, separators=(",", ":"))
        if len(tools_json) <= max_chars:
            return tools_json

        without_descriptions = [{key: value for key, value in tool.items() if key != "description"} for tool in compact_tools]
        tools_json = json.dumps(without_descriptions, ensure_ascii=False, separators=(",", ":"))
        if len(tools_json) <= max_chars:
            return tools_json

        slim_tools = [self._slim_tool_for_prompt(tool) for tool in without_descriptions]
        kept: list[dict[str, object]] = []
        for tool in slim_tools:
            candidate = [*kept, tool]
            candidate_json = json.dumps(candidate, ensure_ascii=False, separators=(",", ":"))
            if len(candidate_json) > max_chars:
                break
            kept = candidate
        return json.dumps(kept, ensure_ascii=False, separators=(",", ":"))

    def _slim_tool_for_prompt(self, tool: dict[str, object]) -> dict[str, object]:
        slim: dict[str, object] = {"type": tool.get("type", "function"), "name": tool.get("name", "")}
        parameters = tool.get("parameters")
        if isinstance(parameters, dict):
            required = parameters.get("required")
            properties = parameters.get("properties")
            slim_parameters: dict[str, object] = {"type": parameters.get("type", "object")}
            if isinstance(required, list):
                slim_parameters["required"] = [item for item in required if isinstance(item, str)]
            if isinstance(properties, dict):
                slim_parameters["properties"] = {
                    key: self._slim_property_schema(value)
                    for key, value in properties.items()
                    if isinstance(key, str) and isinstance(value, dict)
                }
            slim["parameters"] = slim_parameters
        return slim

    def _slim_property_schema(self, value: dict[str, object]) -> dict[str, object]:
        slim: dict[str, object] = {}
        prop_type = value.get("type")
        if isinstance(prop_type, str):
            slim["type"] = prop_type
        enum = value.get("enum")
        if isinstance(enum, list) and len(enum) <= 20:
            slim["enum"] = enum
        return slim

    def _compact_json_schema(self, schema: dict[str, object], depth: int = 0) -> dict[str, object]:
        compact: dict[str, object] = {}
        for key in ("type", "required", "enum", "const"):
            value = schema.get(key)
            if value is not None:
                compact[key] = value
        properties = schema.get("properties")
        if isinstance(properties, dict):
            compact_properties: dict[str, object] = {}
            for prop_name, prop_schema in properties.items():
                if not isinstance(prop_name, str) or not isinstance(prop_schema, dict):
                    continue
                compact_properties[prop_name] = self._compact_json_schema(prop_schema, depth + 1)
            compact["properties"] = compact_properties
        items = schema.get("items")
        if isinstance(items, dict) and depth < 3:
            compact["items"] = self._compact_json_schema(items, depth + 1)
        additional = schema.get("additionalProperties")
        if isinstance(additional, bool):
            compact["additionalProperties"] = additional
        elif isinstance(additional, dict) and depth < 2:
            compact["additionalProperties"] = self._compact_json_schema(additional, depth + 1)
        return compact

    def _shorten_text(self, text: str, max_chars: int) -> str:
        if max_chars <= 0 or len(text) <= max_chars:
            return text
        if max_chars <= 3:
            return text[:max_chars]
        return text[: max_chars - 3].rstrip() + "..."

    def _response_output_items_from_chat(
        self,
        chat_response: dict[str, object],
        text: str,
        tools: list[dict[str, object]],
    ) -> tuple[list[dict[str, object]] | None, str, str]:
        chat_tool_items = self._chat_completion_tool_call_items(chat_response, tools)
        if chat_tool_items:
            return chat_tool_items, "", "chat_tool_calls"
        text_tool_items = self._parse_tool_call_items_from_text(text, tools)
        if text_tool_items:
            return text_tool_items, "", "text_tool_json"
        return None, text, "message"

    def _chat_completion_tool_call_items(
        self,
        chat_response: dict[str, object],
        tools: list[dict[str, object]],
    ) -> list[dict[str, object]]:
        choices = chat_response.get("choices")
        if not isinstance(choices, list) or not choices:
            return []
        first = choices[0]
        if not isinstance(first, dict):
            return []
        message = first.get("message")
        if not isinstance(message, dict):
            return []
        raw_tool_calls = message.get("tool_calls")
        if not isinstance(raw_tool_calls, list):
            return []
        items: list[dict[str, object]] = []
        for raw_call in raw_tool_calls:
            item = self._tool_call_item_from_raw(raw_call, tools)
            if item is not None:
                items.append(item)
        return items

    def _parse_tool_call_items_from_text(self, text: str, tools: list[dict[str, object]]) -> list[dict[str, object]]:
        if not tools or not text.strip():
            return []
        for candidate in self._json_candidates_from_text(text):
            try:
                parsed = json.loads(candidate)
            except json.JSONDecodeError:
                continue
            raw_calls = self._raw_tool_calls_from_json(parsed)
            items = [item for raw_call in raw_calls if (item := self._tool_call_item_from_raw(raw_call, tools)) is not None]
            if items:
                return items
        return []

    def _json_candidates_from_text(self, text: str) -> list[str]:
        stripped = text.strip()
        candidates: list[str] = []
        if stripped:
            candidates.append(self._strip_markdown_fence(stripped))
        candidates.extend(match.group(1).strip() for match in re.finditer(r"```(?:json)?\s*(.*?)```", text, flags=re.DOTALL | re.IGNORECASE))
        candidates.extend(match.group(1).strip() for match in re.finditer(r"<tool_calls?>(.*?)</tool_calls?>", text, flags=re.DOTALL | re.IGNORECASE))
        candidates.extend(self._balanced_json_substrings(text))
        deduped: list[str] = []
        seen: set[str] = set()
        for candidate in candidates:
            candidate = candidate.strip()
            if not candidate or candidate in seen:
                continue
            seen.add(candidate)
            deduped.append(candidate)
        return deduped

    def _strip_markdown_fence(self, text: str) -> str:
        match = re.fullmatch(r"```(?:json)?\s*(.*?)```", text, flags=re.DOTALL | re.IGNORECASE)
        return match.group(1).strip() if match else text

    def _balanced_json_substrings(self, text: str) -> list[str]:
        substrings: list[str] = []
        for opening, closing in (("{", "}"), ("[", "]")):
            start = text.find(opening)
            while start != -1:
                depth = 0
                in_string = False
                escaped = False
                for index in range(start, len(text)):
                    char = text[index]
                    if in_string:
                        if escaped:
                            escaped = False
                        elif char == "\\":
                            escaped = True
                        elif char == '"':
                            in_string = False
                        continue
                    if char == '"':
                        in_string = True
                    elif char == opening:
                        depth += 1
                    elif char == closing:
                        depth -= 1
                        if depth == 0:
                            substrings.append(text[start : index + 1])
                            break
                start = text.find(opening, start + 1)
        return substrings

    def _raw_tool_calls_from_json(self, value: object) -> list[object]:
        if isinstance(value, list):
            return value
        if not isinstance(value, dict):
            return []
        for key in ("tool_calls", "tools"):
            raw = value.get(key)
            if isinstance(raw, list):
                return raw
        raw = value.get("tool_call")
        if raw is not None:
            return [raw]
        if self._raw_tool_call_name(value):
            return [value]
        return []

    def _tool_call_item_from_raw(self, raw_call: object, tools: list[dict[str, object]]) -> dict[str, object] | None:
        if not isinstance(raw_call, dict):
            return None
        name = self._raw_tool_call_name(raw_call)
        if not name:
            return None
        tool = self._tool_by_name(tools, name)
        if tool is None:
            return None
        call_id = raw_call.get("call_id", raw_call.get("id"))
        if not isinstance(call_id, str) or not call_id:
            call_id = f"call_{uuid.uuid4().hex[:24]}"
        function = raw_call.get("function")
        if self._tool_kind(tool) == "custom":
            raw_input = raw_call.get("input", raw_call.get("arguments", raw_call.get("args", "")))
            if isinstance(function, dict):
                raw_input = function.get("arguments", raw_input)
            return {
                "type": "custom_tool_call",
                "id": f"ctc_{uuid.uuid4().hex}",
                "call_id": call_id,
                "name": name,
                "input": self._tool_input_to_string(raw_input),
            }
        raw_arguments = raw_call.get("arguments", raw_call.get("args", raw_call.get("input", {})))
        if isinstance(function, dict):
            raw_arguments = function.get("arguments", raw_arguments)
        return {
            "type": "function_call",
            "id": f"fc_{uuid.uuid4().hex}",
            "call_id": call_id,
            "name": name,
            "arguments": self._tool_arguments_to_json_string(raw_arguments),
            "status": "completed",
        }

    def _raw_tool_call_name(self, raw_call: dict[str, object]) -> str | None:
        name = raw_call.get("name", raw_call.get("tool"))
        if isinstance(name, str) and name:
            return name
        function = raw_call.get("function")
        if isinstance(function, dict):
            function_name = function.get("name")
            if isinstance(function_name, str) and function_name:
                return function_name
        return None

    def _tool_by_name(self, tools: list[dict[str, object]], name: str) -> dict[str, object] | None:
        for tool in tools:
            if self._tool_name(tool) == name:
                return tool
        return None

    def _tool_arguments_to_json_string(self, value: object) -> str:
        if isinstance(value, str):
            try:
                parsed = json.loads(value)
            except json.JSONDecodeError:
                parsed = {"input": value}
            return json.dumps(parsed, ensure_ascii=False, separators=(",", ":"))
        if isinstance(value, dict):
            return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
        if value is None:
            return "{}"
        return json.dumps({"input": value}, ensure_ascii=False, separators=(",", ":"))

    def _tool_input_to_string(self, value: object) -> str:
        if isinstance(value, str):
            return value
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))

    def _responses_json_proxy(self, request_id: str, chat_payload: dict[str, object], tools: list[dict[str, object]] | None = None) -> int:
        body = json.dumps(chat_payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "Content-Length": str(len(body)),
            "Connection": "close",
            "X-Request-ID": request_id,
        }
        conn = http.client.HTTPConnection(
            self.config.backend_host,
            self.config.backend_port,
            timeout=self.config.request_timeout_s,
        )
        try:
            conn.request("POST", "/v1/chat/completions", body=body, headers=headers)
            response = conn.getresponse()
            raw_body = response.read()
            if not 200 <= response.status < 300:
                self._send_json(
                    response.status,
                    {"error": "Backend chat completion failed", "backend_status": response.status, "body": raw_body.decode("utf-8", "replace")},
                    request_id=request_id,
                )
                return response.status
            chat_response = json.loads(raw_body)
            if not isinstance(chat_response, dict):
                raise GatewayError(502, "Backend chat completion returned invalid JSON")
            text = self._chat_completion_text(chat_response)
            output_items, output_text, output_source = self._response_output_items_from_chat(chat_response, text, tools or [])
            payload = self._make_responses_payload(
                model=str(chat_payload.get("model", "")),
                text=output_text,
                chat_response=chat_response,
                output_items=output_items,
            )
            self.logger.write(
                "SUCCESS",
                "responses_output_mapped",
                request_id=request_id,
                output_source=output_source,
                output_items=len(output_items) if output_items else 1,
            )
            self._send_json(200, payload, request_id=request_id)
            return 200
        except (OSError, http.client.HTTPException, socket.timeout) as exc:
            self.logger.write("ERROR", "responses_proxy_failed", request_id=request_id, error=repr(exc))
            raise GatewayError(502, "Backend responses shim request failed") from exc
        finally:
            with contextlib.suppress(Exception):
                conn.close()

    def _responses_stream_proxy(self, request_id: str, chat_payload: dict[str, object]) -> int:
        body = json.dumps(chat_payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "Content-Length": str(len(body)),
            "Connection": "close",
            "X-Request-ID": request_id,
        }
        conn = http.client.HTTPConnection(
            self.config.backend_host,
            self.config.backend_port,
            timeout=self.config.request_timeout_s,
        )
        response_id = f"resp_{uuid.uuid4().hex}"
        item_id = f"msg_{uuid.uuid4().hex}"
        created_at = int(time.time())
        text_parts: list[str] = []
        try:
            conn.request("POST", "/v1/chat/completions", body=body, headers=headers)
            response = conn.getresponse()
            if not 200 <= response.status < 300:
                raw_body = response.read()
                self._send_json(
                    response.status,
                    {"error": "Backend streaming chat completion failed", "backend_status": response.status, "body": raw_body.decode("utf-8", "replace")},
                    request_id=request_id,
                )
                return response.status

            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "close")
            self.send_header("X-Request-ID", request_id)
            self.end_headers()

            model = str(chat_payload.get("model", ""))
            base_response = self._make_responses_payload(model=model, text="", response_id=response_id, item_id=item_id, created_at=created_at)
            self._write_sse("response.created", {"type": "response.created", "response": base_response})
            self._write_sse("response.in_progress", {"type": "response.in_progress", "response": {**base_response, "status": "in_progress"}})
            self._write_sse(
                "response.output_item.added",
                {
                    "type": "response.output_item.added",
                    "output_index": 0,
                    "item": {"id": item_id, "type": "message", "status": "in_progress", "role": "assistant", "content": []},
                },
            )
            self._write_sse(
                "response.content_part.added",
                {
                    "type": "response.content_part.added",
                    "item_id": item_id,
                    "output_index": 0,
                    "content_index": 0,
                    "part": {"type": "output_text", "text": "", "annotations": []},
                },
            )

            while True:
                line = response.readline()
                if not line:
                    break
                stripped = line.strip()
                if not stripped.startswith(b"data:"):
                    continue
                raw = stripped.removeprefix(b"data:").strip()
                if raw == b"[DONE]":
                    break
                if not raw:
                    continue
                try:
                    chunk = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                delta = self._chat_stream_delta_text(chunk)
                if not delta:
                    continue
                text_parts.append(delta)
                self._write_sse(
                    "response.output_text.delta",
                    {
                        "type": "response.output_text.delta",
                        "item_id": item_id,
                        "output_index": 0,
                        "content_index": 0,
                        "delta": delta,
                    },
                )

            text = "".join(text_parts)
            self._write_sse(
                "response.output_text.done",
                {
                    "type": "response.output_text.done",
                    "item_id": item_id,
                    "output_index": 0,
                    "content_index": 0,
                    "text": text,
                },
            )
            final_response = self._make_responses_payload(
                model=model,
                text=text,
                response_id=response_id,
                item_id=item_id,
                created_at=created_at,
            )
            self._write_sse(
                "response.content_part.done",
                {
                    "type": "response.content_part.done",
                    "item_id": item_id,
                    "output_index": 0,
                    "content_index": 0,
                    "part": {"type": "output_text", "text": text, "annotations": []},
                },
            )
            self._write_sse("response.output_item.done", {"type": "response.output_item.done", "output_index": 0, "item": final_response["output"][0]})
            self._write_sse("response.completed", {"type": "response.completed", "response": final_response})
            self.wfile.write(b"data: [DONE]\n\n")
            self.wfile.flush()
            self.close_connection = True
            return 200
        except (OSError, http.client.HTTPException, socket.timeout) as exc:
            self.logger.write("ERROR", "responses_stream_proxy_failed", request_id=request_id, error=repr(exc))
            self.close_connection = True
            return 502
        finally:
            with contextlib.suppress(Exception):
                conn.close()

    def _responses_tool_aware_stream_proxy(
        self,
        request_id: str,
        chat_payload: dict[str, object],
        tools: list[dict[str, object]],
    ) -> int:
        body = json.dumps(chat_payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "Content-Length": str(len(body)),
            "Connection": "close",
            "X-Request-ID": request_id,
        }
        conn = http.client.HTTPConnection(
            self.config.backend_host,
            self.config.backend_port,
            timeout=self.config.request_timeout_s,
        )
        try:
            conn.request("POST", "/v1/chat/completions", body=body, headers=headers)
            response = conn.getresponse()
            raw_body = response.read()
            if not 200 <= response.status < 300:
                self._send_json(
                    response.status,
                    {"error": "Backend tool-aware chat completion failed", "backend_status": response.status, "body": raw_body.decode("utf-8", "replace")},
                    request_id=request_id,
                )
                return response.status
            chat_response = json.loads(raw_body)
            if not isinstance(chat_response, dict):
                raise GatewayError(502, "Backend chat completion returned invalid JSON")
            text = self._chat_completion_text(chat_response)
            output_items, output_text, output_source = self._response_output_items_from_chat(chat_response, text, tools)
            final_response = self._make_responses_payload(
                model=str(chat_payload.get("model", "")),
                text=output_text,
                chat_response=chat_response,
                output_items=output_items,
            )
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "close")
            self.send_header("X-Request-ID", request_id)
            self.end_headers()
            self._emit_responses_payload_as_sse(final_response)
            self.wfile.write(b"data: [DONE]\n\n")
            self.wfile.flush()
            self.close_connection = True
            self.logger.write(
                "SUCCESS",
                "responses_stream_output_mapped",
                request_id=request_id,
                output_source=output_source,
                output_items=len(output_items) if output_items else 1,
            )
            return 200
        except (OSError, http.client.HTTPException, socket.timeout) as exc:
            self.logger.write("ERROR", "responses_tool_stream_proxy_failed", request_id=request_id, error=repr(exc))
            self.close_connection = True
            return 502
        finally:
            with contextlib.suppress(Exception):
                conn.close()

    def _emit_responses_payload_as_sse(self, payload: dict[str, object]) -> None:
        in_progress = {**payload, "status": "in_progress", "output": []}
        self._write_sse("response.created", {"type": "response.created", "response": in_progress})
        self._write_sse("response.in_progress", {"type": "response.in_progress", "response": in_progress})
        output = payload.get("output")
        if not isinstance(output, list):
            output = []
        for output_index, item in enumerate(output):
            if not isinstance(item, dict):
                continue
            item_id = str(item.get("id", f"item_{uuid.uuid4().hex}"))
            added_item = dict(item)
            if added_item.get("status") == "completed":
                added_item["status"] = "in_progress"
            self._write_sse("response.output_item.added", {"type": "response.output_item.added", "output_index": output_index, "item": added_item})
            if item.get("type") == "message":
                content = item.get("content")
                if isinstance(content, list):
                    for content_index, part in enumerate(content):
                        if not isinstance(part, dict) or part.get("type") != "output_text":
                            continue
                        text = part.get("text", "")
                        if not isinstance(text, str):
                            text = ""
                        empty_part = {"type": "output_text", "text": "", "annotations": part.get("annotations", [])}
                        self._write_sse(
                            "response.content_part.added",
                            {
                                "type": "response.content_part.added",
                                "item_id": item_id,
                                "output_index": output_index,
                                "content_index": content_index,
                                "part": empty_part,
                            },
                        )
                        if text:
                            self._write_sse(
                                "response.output_text.delta",
                                {
                                    "type": "response.output_text.delta",
                                    "item_id": item_id,
                                    "output_index": output_index,
                                    "content_index": content_index,
                                    "delta": text,
                                },
                            )
                        self._write_sse(
                            "response.output_text.done",
                            {
                                "type": "response.output_text.done",
                                "item_id": item_id,
                                "output_index": output_index,
                                "content_index": content_index,
                                "text": text,
                            },
                        )
                        self._write_sse(
                            "response.content_part.done",
                            {
                                "type": "response.content_part.done",
                                "item_id": item_id,
                                "output_index": output_index,
                                "content_index": content_index,
                                "part": part,
                            },
                        )
            elif item.get("type") == "function_call":
                arguments = item.get("arguments", "")
                if not isinstance(arguments, str):
                    arguments = self._tool_arguments_to_json_string(arguments)
                self._write_sse(
                    "response.function_call_arguments.delta",
                    {
                        "type": "response.function_call_arguments.delta",
                        "item_id": item_id,
                        "output_index": output_index,
                        "delta": arguments,
                    },
                )
                self._write_sse(
                    "response.function_call_arguments.done",
                    {
                        "type": "response.function_call_arguments.done",
                        "item_id": item_id,
                        "output_index": output_index,
                        "arguments": arguments,
                    },
                )
            self._write_sse("response.output_item.done", {"type": "response.output_item.done", "output_index": output_index, "item": item})
        self._write_sse("response.completed", {"type": "response.completed", "response": payload})

    def _chat_completion_text(self, chat_response: object) -> str:
        if not isinstance(chat_response, dict):
            return ""
        choices = chat_response.get("choices")
        if not isinstance(choices, list) or not choices:
            return ""
        first = choices[0]
        if not isinstance(first, dict):
            return ""
        message = first.get("message")
        if isinstance(message, dict):
            content = message.get("content")
            if isinstance(content, str):
                return content
        text = first.get("text")
        return text if isinstance(text, str) else ""

    def _chat_stream_delta_text(self, chunk: object) -> str:
        if not isinstance(chunk, dict):
            return ""
        choices = chunk.get("choices")
        if not isinstance(choices, list) or not choices:
            return ""
        first = choices[0]
        if not isinstance(first, dict):
            return ""
        delta = first.get("delta")
        if isinstance(delta, dict):
            content = delta.get("content")
            if isinstance(content, str):
                return content
        text = first.get("text")
        return text if isinstance(text, str) else ""

    def _make_responses_payload(
        self,
        model: str,
        text: str,
        chat_response: dict[str, object] | None = None,
        response_id: str | None = None,
        item_id: str | None = None,
        created_at: int | None = None,
        output_items: list[dict[str, object]] | None = None,
    ) -> dict[str, object]:
        response_id = response_id or f"resp_{uuid.uuid4().hex}"
        item_id = item_id or f"msg_{uuid.uuid4().hex}"
        usage = (chat_response or {}).get("usage", {}) if chat_response else {}
        if not isinstance(usage, dict):
            usage = {}
        if output_items is None:
            output_items = [
                {
                    "id": item_id,
                    "type": "message",
                    "status": "completed",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": text, "annotations": []}],
                }
            ]
        return {
            "id": response_id,
            "object": "response",
            "created_at": created_at or int(time.time()),
            "status": "completed",
            "model": model,
            "output": output_items,
            "output_text": text,
            "usage": {
                "input_tokens": usage.get("prompt_tokens", 0),
                "output_tokens": usage.get("completion_tokens", 0),
                "total_tokens": usage.get("total_tokens", 0),
            },
        }

    def _write_sse(self, event: str, data: dict[str, object]) -> None:
        encoded = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self.wfile.write(b"event: " + event.encode("utf-8") + b"\n")
        self.wfile.write(b"data: " + encoded + b"\n\n")
        self.wfile.flush()

    def _content_length(self) -> int:
        transfer_encoding = self.headers.get("Transfer-Encoding", "")
        if transfer_encoding and transfer_encoding.lower() != "identity":
            raise GatewayError(501, "Chunked request bodies are not supported by this gateway")
        value = self.headers.get("Content-Length")
        if value is None or value == "":
            return 0
        try:
            return int(value)
        except ValueError as exc:
            raise GatewayError(400, "Invalid Content-Length") from exc

    def _proxy(self, request_id: str, body: bytes | None) -> int:
        route = urlsplit(self.path).path
        request_content_type = self.headers.get("Content-Type", "")
        chat_tool_status = self._chat_tool_proxy_if_needed(
            request_id=request_id,
            route=route,
            content_type=request_content_type,
            body=body,
        )
        if chat_tool_status is not None:
            return chat_tool_status
        body = self._normalize_chat_request(
            request_id=request_id,
            route=route,
            content_type=request_content_type,
            body=body,
        )
        headers = {
            key: value
            for key, value in self.headers.items()
            if key.lower() not in HOP_BY_HOP_HEADERS and key.lower() not in {"host", "content-length"}
        }
        headers["Host"] = f"{self.config.backend_host}:{self.config.backend_port}"
        headers["Connection"] = "close"
        headers["X-Request-ID"] = request_id
        if body is not None:
            headers["Content-Length"] = str(len(body))

        conn = http.client.HTTPConnection(
            self.config.backend_host,
            self.config.backend_port,
            timeout=self.config.request_timeout_s,
        )
        headers_sent = False
        backend_status = 0
        try:
            conn.request(self.command, self.path, body=body, headers=headers)
            response = conn.getresponse()
            backend_status = response.status
            content_type = response.getheader("Content-Type", "")
            if self.command == "HEAD" or "text/event-stream" in content_type.lower():
                self._send_proxy_headers(response)
                headers_sent = True
                total = self._copy_response_body(response)
                normalized_choices = 0
            else:
                raw_body = response.read()
                body, normalized_choices = self._normalize_chat_response(
                    request_id=request_id,
                    route=route,
                    content_type=content_type,
                    body=raw_body,
                )
                self._send_proxy_headers(response, content_length=len(body))
                headers_sent = True
                total = len(body)
                if body:
                    self.wfile.write(body)
                    self.wfile.flush()
            self.close_connection = True
            self.logger.write(
                "SUCCESS",
                "proxy_response",
                request_id=request_id,
                status=response.status,
                response_bytes=total,
                normalized_choices=normalized_choices,
            )
            return response.status
        except (OSError, http.client.HTTPException, socket.timeout) as exc:
            self.logger.write("ERROR", "proxy_failed", request_id=request_id, error=repr(exc))
            if headers_sent:
                self.close_connection = True
                return backend_status or 502
            raise GatewayError(502, "Backend proxy request failed") from exc
        finally:
            with contextlib.suppress(Exception):
                conn.close()

    def _normalize_chat_request(
        self,
        request_id: str,
        route: str,
        content_type: str,
        body: bytes | None,
    ) -> bytes | None:
        if route != "/v1/chat/completions" or body is None or "application/json" not in content_type.lower():
            return body

        try:
            payload = json.loads(body)
        except json.JSONDecodeError as exc:
            self.logger.write(
                "WARNING",
                "request_normalize_skipped",
                request_id=request_id,
                route=route,
                reason="json_decode_error",
                error=str(exc),
            )
            return body

        if not isinstance(payload, dict):
            return body

        added_max_tokens = False
        if "max_tokens" not in payload and "max_completion_tokens" not in payload:
            payload["max_tokens"] = self.config.default_chat_max_tokens
            added_max_tokens = True

        added_disable_thinking = False
        if self.config.force_disable_thinking:
            chat_template_kwargs = payload.get("chat_template_kwargs")
            if chat_template_kwargs is None:
                payload["chat_template_kwargs"] = {"enable_thinking": False}
                added_disable_thinking = True
            elif isinstance(chat_template_kwargs, dict) and "enable_thinking" not in chat_template_kwargs:
                chat_template_kwargs["enable_thinking"] = False
                added_disable_thinking = True

        if not added_max_tokens and not added_disable_thinking:
            return body

        rewritten = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self.logger.write(
            "SUCCESS",
            "request_normalized",
            request_id=request_id,
            route=route,
            model=payload.get("model"),
            stream=payload.get("stream"),
            added_max_tokens=added_max_tokens,
            default_chat_max_tokens=self.config.default_chat_max_tokens if added_max_tokens else None,
            added_disable_thinking=added_disable_thinking,
            original_bytes=len(body),
            rewritten_bytes=len(rewritten),
        )
        return rewritten

    def _chat_tool_proxy_if_needed(
        self,
        request_id: str,
        route: str,
        content_type: str,
        body: bytes | None,
    ) -> int | None:
        if route != "/v1/chat/completions" or body is None or "application/json" not in content_type.lower():
            return None
        payload = self._read_json_object(body)
        tools = self._chat_tools_from_payload(payload)
        tool_choice = payload.get("tool_choice")
        tools_enabled = bool(tools) and not self._tool_choice_disables_tools(tool_choice)
        if tools:
            self.logger.write(
                "INFO",
                "chat_tools_received",
                request_id=request_id,
                tools_count=len(tools),
                tools_enabled=tools_enabled,
                tool_names=[self._tool_name(tool) for tool in tools],
            )
        if not tools_enabled:
            return None
        return self._chat_tool_aware_proxy(request_id, payload, tools, tool_choice, original_bytes=len(body))

    def _chat_tools_from_payload(self, payload: dict[str, object]) -> list[dict[str, object]]:
        return self._responses_tools_from_payload(payload)

    def _chat_payload_to_backend_with_tools(
        self,
        payload: dict[str, object],
        tools: list[dict[str, object]],
        tool_choice: object,
    ) -> dict[str, object]:
        backend_payload = copy.deepcopy(payload)
        for key in ("tools", "tool_choice", "parallel_tool_calls", "stream_options"):
            backend_payload.pop(key, None)
        backend_payload["stream"] = False

        messages = backend_payload.get("messages")
        rewritten_messages: list[dict[str, str]] = [
            {"role": "system", "content": self._responses_tool_prompt(tools, tool_choice)}
        ]
        if isinstance(messages, list):
            for message in messages:
                rewritten_messages.extend(self._chat_message_to_backend_messages(message))
        backend_payload["messages"] = rewritten_messages

        if "max_tokens" not in backend_payload and "max_completion_tokens" not in backend_payload:
            backend_payload["max_tokens"] = self.config.default_chat_max_tokens
        if self.config.force_disable_thinking:
            chat_template_kwargs = backend_payload.get("chat_template_kwargs")
            if chat_template_kwargs is None:
                backend_payload["chat_template_kwargs"] = {"enable_thinking": False}
            elif isinstance(chat_template_kwargs, dict) and "enable_thinking" not in chat_template_kwargs:
                chat_template_kwargs["enable_thinking"] = False
        self._cap_tool_max_tokens(backend_payload)
        return backend_payload

    def _chat_message_to_backend_messages(self, message: object) -> list[dict[str, str]]:
        if not isinstance(message, dict):
            return []
        role = message.get("role")
        content = self._responses_content_to_text(message.get("content", ""))

        if role == "tool":
            call_id = message.get("tool_call_id")
            name = message.get("name")
            label_parts = []
            if isinstance(name, str) and name:
                label_parts.append(f"name={name}")
            if isinstance(call_id, str) and call_id:
                label_parts.append(f"call_id={call_id}")
            label = " ".join(label_parts) or "tool"
            return [{"role": "user", "content": f"Tool result ({label}):\n{content}"}]

        raw_tool_calls = message.get("tool_calls")
        if isinstance(raw_tool_calls, list):
            calls = [call for call in raw_tool_calls if isinstance(call, dict)]
            calls_text = json.dumps({"tool_calls": calls}, ensure_ascii=False, separators=(",", ":"))
            if content:
                content = f"{content}\n\nTool calls previously requested:\n{calls_text}"
            else:
                content = f"Tool calls previously requested:\n{calls_text}"

        if role not in {"system", "user", "assistant"}:
            role = "user"
        return [{"role": str(role), "content": content}]

    def _chat_tool_aware_proxy(
        self,
        request_id: str,
        payload: dict[str, object],
        tools: list[dict[str, object]],
        tool_choice: object,
        original_bytes: int,
    ) -> int:
        stream_requested = bool(payload.get("stream", False))
        backend_payload = self._chat_payload_to_backend_with_tools(payload, tools, tool_choice)
        body = json.dumps(backend_payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self.logger.write(
            "SUCCESS",
            "chat_tool_request_rewritten",
            request_id=request_id,
            model=backend_payload.get("model"),
            stream_requested=stream_requested,
            backend_stream=backend_payload.get("stream"),
            tools_count=len(tools),
            original_bytes=original_bytes,
            rewritten_bytes=len(body),
        )
        headers = {
            "Content-Type": "application/json",
            "Content-Length": str(len(body)),
            "Connection": "close",
            "X-Request-ID": request_id,
        }
        conn = http.client.HTTPConnection(
            self.config.backend_host,
            self.config.backend_port,
            timeout=self.config.request_timeout_s,
        )
        try:
            conn.request("POST", "/v1/chat/completions", body=body, headers=headers)
            response = conn.getresponse()
            raw_body = response.read()
            if not 200 <= response.status < 300:
                self._send_json(
                    response.status,
                    {"error": "Backend tool-aware chat completion failed", "backend_status": response.status, "body": raw_body.decode("utf-8", "replace")},
                    request_id=request_id,
                )
                return response.status
            chat_response = json.loads(raw_body)
            if not isinstance(chat_response, dict):
                raise GatewayError(502, "Backend chat completion returned invalid JSON")
            text = self._chat_completion_text(chat_response)
            output_items, output_text, output_source = self._response_output_items_from_chat(chat_response, text, tools)
            chat_payload = self._make_chat_completion_payload(
                model=str(backend_payload.get("model", "")),
                text=output_text,
                chat_response=chat_response,
                output_items=output_items,
            )
            if stream_requested:
                self._send_chat_completion_payload_as_sse(chat_payload, request_id)
            else:
                self._send_json(200, chat_payload, request_id=request_id)
            self.logger.write(
                "SUCCESS",
                "chat_tool_output_mapped",
                request_id=request_id,
                output_source=output_source,
                output_items=len(output_items) if output_items else 1,
                stream=stream_requested,
            )
            return 200
        except (OSError, http.client.HTTPException, socket.timeout) as exc:
            self.logger.write("ERROR", "chat_tool_proxy_failed", request_id=request_id, error=repr(exc))
            raise GatewayError(502, "Backend chat tool shim request failed") from exc
        finally:
            with contextlib.suppress(Exception):
                conn.close()

    def _make_chat_completion_payload(
        self,
        model: str,
        text: str,
        chat_response: dict[str, object] | None = None,
        output_items: list[dict[str, object]] | None = None,
    ) -> dict[str, object]:
        usage = (chat_response or {}).get("usage", {}) if chat_response else {}
        if not isinstance(usage, dict):
            usage = {}
        message: dict[str, object] = {"role": "assistant", "content": text}
        finish_reason = "stop"
        tool_calls = self._chat_tool_calls_from_output_items(output_items or [])
        if tool_calls:
            message = {"role": "assistant", "content": None, "tool_calls": tool_calls}
            finish_reason = "tool_calls"
        return {
            "id": f"chatcmpl_{uuid.uuid4().hex}",
            "object": "chat.completion",
            "created": int(time.time()),
            "model": model,
            "choices": [{"index": 0, "message": message, "finish_reason": finish_reason}],
            "usage": usage,
        }

    def _chat_tool_calls_from_output_items(self, output_items: list[dict[str, object]]) -> list[dict[str, object]]:
        tool_calls: list[dict[str, object]] = []
        for index, item in enumerate(output_items):
            item_type = item.get("type")
            if item_type == "function_call":
                arguments = item.get("arguments", "{}")
            elif item_type == "custom_tool_call":
                arguments = self._tool_arguments_to_json_string({"input": item.get("input", "")})
            else:
                continue
            if not isinstance(arguments, str):
                arguments = self._tool_arguments_to_json_string(arguments)
            call_id = item.get("call_id")
            if not isinstance(call_id, str) or not call_id:
                call_id = f"call_{uuid.uuid4().hex[:24]}"
            name = item.get("name")
            if not isinstance(name, str) or not name:
                continue
            tool_calls.append(
                {
                    "id": call_id,
                    "type": "function",
                    "function": {"name": name, "arguments": arguments},
                    "index": index,
                }
            )
        return tool_calls

    def _send_chat_completion_payload_as_sse(self, payload: dict[str, object], request_id: str) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.send_header("X-Request-ID", request_id)
        self.end_headers()

        completion_id = str(payload.get("id", f"chatcmpl_{uuid.uuid4().hex}"))
        created = payload.get("created")
        if not isinstance(created, int):
            created = int(time.time())
        model = str(payload.get("model", ""))

        def chunk(delta: dict[str, object], finish_reason: str | None = None) -> dict[str, object]:
            return {
                "id": completion_id,
                "object": "chat.completion.chunk",
                "created": created,
                "model": model,
                "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}],
            }

        self._write_data_sse(chunk({"role": "assistant"}))
        choices = payload.get("choices")
        first_choice = choices[0] if isinstance(choices, list) and choices else {}
        message = first_choice.get("message") if isinstance(first_choice, dict) else {}
        finish_reason = "stop"
        if isinstance(message, dict):
            raw_tool_calls = message.get("tool_calls")
            if isinstance(raw_tool_calls, list) and raw_tool_calls:
                for index, raw_call in enumerate(raw_tool_calls):
                    if not isinstance(raw_call, dict):
                        continue
                    call = dict(raw_call)
                    call["index"] = index
                    self._write_data_sse(chunk({"tool_calls": [call]}))
                finish_reason = "tool_calls"
            else:
                content = message.get("content")
                if isinstance(content, str) and content:
                    self._write_data_sse(chunk({"content": content}))
        self._write_data_sse(chunk({}, finish_reason=finish_reason))
        self.wfile.write(b"data: [DONE]\n\n")
        self.wfile.flush()
        self.close_connection = True

    def _write_data_sse(self, data: dict[str, object]) -> None:
        encoded = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self.wfile.write(b"data: " + encoded + b"\n\n")
        self.wfile.flush()

    def _send_proxy_headers(self, response: http.client.HTTPResponse, content_length: int | None = None) -> None:
        self.send_response(response.status, response.reason)
        self.send_header("Connection", "close")
        for key, value in response.getheaders():
            lowered = key.lower()
            if lowered in HOP_BY_HOP_HEADERS or lowered in {"server", "date", "content-length"}:
                continue
            self.send_header(key, value)
        if content_length is not None:
            self.send_header("Content-Length", str(content_length))
        self.end_headers()

    def _normalize_chat_response(
        self,
        request_id: str,
        route: str,
        content_type: str,
        body: bytes,
    ) -> tuple[bytes, int]:
        if route != "/v1/chat/completions" or "application/json" not in content_type.lower() or not body:
            return body, 0

        try:
            payload = json.loads(body)
        except json.JSONDecodeError as exc:
            self.logger.write(
                "WARNING",
                "response_normalize_skipped",
                request_id=request_id,
                route=route,
                reason="json_decode_error",
                error=str(exc),
            )
            return body, 0

        if not isinstance(payload, dict):
            return body, 0
        choices = payload.get("choices")
        if not isinstance(choices, list):
            return body, 0

        normalized = 0
        reasoning_chars = 0
        for choice in choices:
            if not isinstance(choice, dict):
                continue
            message = choice.get("message")
            if not isinstance(message, dict):
                continue
            content = message.get("content")
            reasoning = message.get("reasoning")
            empty_content = content is None or content == "" or content == []
            if not empty_content or not isinstance(reasoning, str) or reasoning == "":
                continue
            message["content"] = reasoning
            normalized += 1
            reasoning_chars += len(reasoning)

        if normalized == 0:
            return body, 0

        rewritten = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self.logger.write(
            "SUCCESS",
            "response_normalized",
            request_id=request_id,
            route=route,
            source_field="message.reasoning",
            target_field="message.content",
            normalized_choices=normalized,
            source_chars=reasoning_chars,
            original_bytes=len(body),
            rewritten_bytes=len(rewritten),
        )
        return rewritten, normalized

    def _copy_response_body(self, response: http.client.HTTPResponse) -> int:
        if self.command == "HEAD":
            response.read()
            return 0

        total = 0
        content_type = response.getheader("Content-Type", "").lower()
        if "text/event-stream" in content_type:
            while True:
                line = response.readline(64 * 1024)
                if not line:
                    break
                total += len(line)
                self.wfile.write(line)
                self.wfile.flush()
            return total

        while True:
            chunk = response.read(64 * 1024)
            if not chunk:
                break
            total += len(chunk)
            self.wfile.write(chunk)
            self.wfile.flush()
        return total

    def _send_json(self, status: int, payload: dict[str, object], request_id: str | None = None) -> None:
        body = json.dumps(payload, ensure_ascii=True, separators=(",", ":")).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET,POST,PUT,PATCH,DELETE,OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Authorization,Content-Type,X-Request-ID")
        if request_id:
            self.send_header("X-Request-ID", request_id)
        self.end_headers()
        if self.command != "HEAD" and body:
            self.wfile.write(body)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="On-demand gateway for dflash-mlx OpenAI-compatible server")
    parser.add_argument("--check", action="store_true", help="validate configuration and exit")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    script_dir = Path(__file__).resolve().parent
    config = GatewayConfig.from_env(script_dir)
    logger = JsonLogger(config.log_path)
    if args.check:
        print(json.dumps(dataclasses.asdict(config), default=str, ensure_ascii=False, indent=2))
        return 0

    manager = BackendManager(config, logger)
    server = GatewayServer((config.host, config.port), GatewayHandler, manager, logger)
    logger.write(
        "INFO",
        "gateway_start",
        gateway=f"http://{config.host}:{config.port}",
        backend=config.backend_base_url,
        backend_command=shlex.split(config.backend_command),
        models=[dataclasses.asdict(spec) for spec in config.models],
        idle_timeout_s=config.idle_timeout_s,
        max_backend_crashes=config.max_backend_crashes,
        crash_window_s=config.crash_window_s,
        crash_cooldown_s=config.crash_cooldown_s,
    )
    print(f"DFlash on-demand gateway listening on http://{config.host}:{config.port}")
    print(f"Backend target: {config.backend_base_url}")
    print(f"Logs: {config.log_path}")

    def handle_signal(signum: int, _frame: object) -> None:
        logger.write("INFO", "gateway_signal", signal=signum)
        threading.Thread(target=server.shutdown, name="dflash-gateway-shutdown", daemon=True).start()

    signal.signal(signal.SIGTERM, handle_signal)
    signal.signal(signal.SIGINT, handle_signal)

    try:
        server.serve_forever(poll_interval=0.5)
    finally:
        manager.shutdown()
        server.server_close()
        logger.write("SUCCESS", "gateway_stop")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
