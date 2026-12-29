import argparse
import asyncio
import io
import json
import logging
import os
import queue
import re
import subprocess
import sys
import threading
import time
import uuid
import wave
from pathlib import Path
from urllib import request as urllib_request

import numpy as np
from vad_segment import VadSegmenter
import uvicorn
from fastapi import FastAPI, WebSocket, WebSocketDisconnect

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")
logger = logging.getLogger("cohere-engine")

SAMPLE_RATE = 16000

VAD_THRESHOLD = float(os.environ.get("VAD_THRESHOLD", "0.5"))
VAD_MIN_SILENCE_S = float(os.environ.get("VAD_MIN_SILENCE_S", "0.5"))
VAD_MIN_SPEECH_S = float(os.environ.get("VAD_MIN_SPEECH_S", "0.25"))
VAD_MAX_SPEECH_S = float(os.environ.get("VAD_MAX_SPEECH_S", "20.0"))
VAD_BUFFER_S = 60.0
VAD_PREROLL_MS = float(os.environ.get("VAD_PREROLL_MS", "500"))
VAD_WINDOW = 512

FLUSH_PEAK = 3 / 32768
FLUSH_HOLD = 0.25

CONTEXT_TOKENS = int(os.environ.get("COHERE_CONTEXT", "4096"))
MAX_TOKENS = int(os.environ.get("COHERE_MAX_TOKENS", "384"))
DRY_MULTIPLIER = float(os.environ.get("COHERE_DRY_MULTIPLIER", "0.8"))
DRY_ALLOWED_LEN = int(os.environ.get("COHERE_DRY_ALLOWED_LENGTH", "3"))
DRY_LAST_N = int(os.environ.get("COHERE_DRY_LAST_N", "64"))
_REPEAT_RE = re.compile(r"(.{1,12}?)\1{9,}")

MODEL_FILES = {
    "nano": (
        "cohere-transcribe-2.0-nano-Q8_0.gguf",
        "mmproj-cohere-transcribe-2.0-nano-Q8_0.gguf",
    ),
    "full": (
        "cohere-transcribe-2.0-Q8_0.gguf",
        "mmproj-cohere-transcribe-2.0-Q8_0.gguf",
    ),
}

_MAX_SESSIONS = 2
_session_sem = asyncio.Semaphore(_MAX_SESSIONS)
_server_proc: subprocess.Popen | None = None
_server_port: int = 0
_models_dir: Path
_default_language: str = "en"

def _norm_lang(lang: str | None) -> str:
    return "" if lang in (None, "", "auto") else str(lang)

def _free_port() -> int:
    import socket
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]

def _has_gpu_backend(bin_dir: Path) -> bool:
    if os.environ.get("COHERE_DEVICE", "").lower() == "cpu":
        return False
    return (bin_dir / "ggml-cuda.dll").exists() or (bin_dir / "ggml-vulkan.dll").exists()

def _launch_once(exe: Path, model: Path, mmproj: Path, use_gpu: bool) -> tuple[subprocess.Popen, int]:
    port = _free_port()
    threads = min(max(4, (os.cpu_count() or 4) // 2), 8)
    cmd = [
        str(exe),
        "-m", str(model),
        "--mmproj", str(mmproj),
        "-ngl", "99" if use_gpu else "0",
        "--mmproj-offload" if use_gpu else "--no-mmproj-offload",
        "-c", str(CONTEXT_TOKENS),
        "-n", str(MAX_TOKENS),
        "--dry-multiplier", str(DRY_MULTIPLIER),
        "--dry-allowed-length", str(DRY_ALLOWED_LEN),
        "--dry-penalty-last-n", str(DRY_LAST_N),
        "-np", "1",
        "--host", "127.0.0.1",
        "--port", str(port),
        "-t", str(threads),
    ]
    logger.info("Starting llama-server (%s, model=%s) on 127.0.0.1:%d",
                "GPU" if use_gpu else "CPU", model.name, port)
    proc = subprocess.Popen(
        cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )

    deadline = time.monotonic() + 180
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"llama-server exited with code {proc.returncode} during startup")
        try:
            with urllib_request.urlopen(f"http://127.0.0.1:{port}/health", timeout=2) as r:
                if r.status == 200 and b'"ok"' in r.read():
                    logger.info("llama-server ready (%s)", "GPU" if use_gpu else "CPU")
                    return proc, port
        except Exception:
            pass
        time.sleep(0.4)
    proc.kill()
    raise RuntimeError("llama-server did not become healthy in 180s")

def _start_llama_server(models_dir: Path, model_id: str) -> tuple[subprocess.Popen, int]:
    pair = MODEL_FILES.get(model_id)
    if pair is None:
        raise ValueError(f"Unknown Cohere model: {model_id!r} (expected one of {sorted(MODEL_FILES)})")
    bin_dir = models_dir / "bin"
    exe = bin_dir / "llama-server.exe"
    model = models_dir / pair[0]
    mmproj = models_dir / pair[1]
    for p in (exe, model, mmproj):
        if not p.exists():
            raise FileNotFoundError(f"Cohere runtime/model file missing: {p}")

    if _has_gpu_backend(bin_dir):
        try:
            return _launch_once(exe, model, mmproj, use_gpu=True)
        except Exception as e:
            logger.warning("GPU startup failed (%s); falling back to CPU", e)
    return _launch_once(exe, model, mmproj, use_gpu=False)

def _wav_bytes(samples_f32: np.ndarray) -> bytes:
    pcm = np.clip(samples_f32, -1.0, 1.0)
    pcm = (pcm * 32767.0).astype(np.int16)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SAMPLE_RATE)
        w.writeframes(pcm.tobytes())
    return buf.getvalue()

def _encode_multipart(fields: dict[str, str], file_field: str, filename: str,
                      file_bytes: bytes, content_type: str = "audio/wav") -> tuple[bytes, str]:
    boundary = f"----CohereBoundary{uuid.uuid4().hex}"
    parts: list[bytes] = []
    for k, v in fields.items():
        parts.append(
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="{k}"\r\n\r\n'
            f"{v}\r\n".encode("utf-8")
        )
    parts.append(
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="{file_field}"; filename="{filename}"\r\n'
        f"Content-Type: {content_type}\r\n\r\n".encode("utf-8")
    )
    parts.append(file_bytes)
    parts.append(f"\r\n--{boundary}--\r\n".encode("utf-8"))
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"

def _collapse_repeats(text: str) -> str:
    return _REPEAT_RE.sub(
        lambda m: m.group(1) * (3 if len(m.group(1)) == 1 else 2),
        text,
    )

def _transcribe(samples_f32: np.ndarray, language: str) -> str:
    if len(samples_f32) < SAMPLE_RATE * 0.05:
        return ""
    fields = {"temperature": "0", "response_format": "json"}
    if language:
        fields["language"] = language
    body, ctype = _encode_multipart(fields, "file", "utt.wav", _wav_bytes(samples_f32))
    req = urllib_request.Request(
        f"http://127.0.0.1:{_server_port}/v1/audio/transcriptions",
        data=body,
        headers={"Content-Type": ctype},
    )
    with urllib_request.urlopen(req, timeout=120) as r:
        out = json.loads(r.read())
    return _collapse_repeats((out.get("text") or "").strip())

app = FastAPI()

@app.get("/health")
def health():
    return {"status": "ok", "engine": "cohere"}

@app.websocket("/asr")
async def asr(ws: WebSocket):
    await ws.accept()
    if _session_sem.locked():
        await ws.close(code=1013, reason="engine busy: max sessions in use")
        return
    q = ws.query_params.get("language")
    session_language = _norm_lang(q) if q is not None else _default_language
    logger.info("Session language: %s", session_language or "auto-detect")
    async with _session_sem:
        loop = asyncio.get_running_loop()
        result_queue: asyncio.Queue = asyncio.Queue()
        segment_queue: queue.Queue = queue.Queue()

        def emit(msg):
            loop.call_soon_threadsafe(result_queue.put_nowait, msg)

        def inference_worker():
            line_count = 0
            while True:
                samples = segment_queue.get()
                if samples is None:
                    break
                emit({"type": "state", "state": "processing"})
                duration = len(samples) / SAMPLE_RATE
                t0 = time.perf_counter()
                try:
                    text = _transcribe(samples, session_language)
                except Exception as e:
                    logger.error("Transcription failed: %s", e)
                    text = ""
                elapsed = time.perf_counter() - t0
                emit({"type": "state", "state": "listening"})
                if not text:
                    continue
                logger.info("Inference: %.2fs for %.2fs audio: %s", elapsed, duration, text)
                line_count += 1
                emit({"lines": [{"text": text, "speaker": 0}],
                      "line_count": line_count, "final": True,
                      "decode_ms": round(elapsed * 1000)})

        inference_thread = threading.Thread(target=inference_worker, daemon=True)
        inference_thread.start()

        async def send_results():
            while True:
                msg = await result_queue.get()
                if msg is None:
                    break
                await ws.send_text(json.dumps(msg))

        sender = asyncio.create_task(send_results())

        seg = VadSegmenter(
            _models_dir / "silero_vad.onnx",
            sample_rate=SAMPLE_RATE, threshold=VAD_THRESHOLD,
            min_silence_s=VAD_MIN_SILENCE_S, min_speech_s=VAD_MIN_SPEECH_S,
            max_speech_s=VAD_MAX_SPEECH_S, window=VAD_WINDOW, buffer_s=VAD_BUFFER_S,
            preroll_ms=VAD_PREROLL_MS, flush_peak=FLUSH_PEAK, flush_hold_s=FLUSH_HOLD)

        await ws.send_text(json.dumps({"type": "ready"}))
        logger.info("Session started")
        try:
            while True:
                data = await ws.receive_bytes()
                pcm = np.frombuffer(data, dtype=np.int16).astype(np.float32) / 32768.0
                for utt in seg.feed(pcm):
                    segment_queue.put(utt)
        except WebSocketDisconnect:
            logger.info("Session closed by client")
        except Exception as e:
            logger.error("Session error: %s", e)
        finally:
            try:
                for utt in seg.drain():
                    segment_queue.put(utt)
            except Exception as e:
                logger.warning("VAD drain error: %s", e)
            segment_queue.put(None)
            await asyncio.to_thread(inference_thread.join, 30)
            result_queue.put_nowait(None)
            try:
                await sender
            except Exception:
                pass

def main():
    global _models_dir, _server_proc, _server_port, _default_language
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--language", default="en")
    parser.add_argument("--model", default="nano")
    parser.add_argument("--models-dir", required=True)
    args = parser.parse_args()

    _models_dir = Path(args.models_dir)
    _default_language = _norm_lang(args.language)
    if args.model in ("", "default", "2.0-nano", None):
        model_id = "nano"
    elif args.model in ("2.0", "2.0-full"):
        model_id = "full"
    else:
        model_id = args.model

    _server_proc, _server_port = _start_llama_server(_models_dir, model_id)

    logger.info("Cohere Transcribe 2.0 (%s) ready, listening on 127.0.0.1:%d", model_id, args.port)
    try:
        uvicorn.run(app, host="127.0.0.1", port=args.port, log_level="warning")
    finally:
        if _server_proc and _server_proc.poll() is None:
            logger.info("Stopping llama-server")
            _server_proc.terminate()
            try:
                _server_proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                _server_proc.kill()

if __name__ == "__main__":
    main()
