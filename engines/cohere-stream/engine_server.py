import argparse
import asyncio
import io
import json
import logging
import os
import queue
import re
import subprocess
import threading
import time
import uuid
import wave
from collections import deque
from pathlib import Path
from urllib import request as urllib_request

import numpy as np
import sherpa_onnx
import uvicorn
from fastapi import FastAPI, WebSocket, WebSocketDisconnect

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")
logger = logging.getLogger("cohere-stream-engine")

SAMPLE_RATE = 16000

VAD_THRESHOLD = float(os.environ.get("VAD_THRESHOLD", "0.5"))
VAD_MIN_SILENCE_S = float(os.environ.get("VAD_MIN_SILENCE_S", "0.6"))
VAD_MIN_SPEECH_S = float(os.environ.get("VAD_MIN_SPEECH_S", "0.25"))
VAD_MAX_SPEECH_S = float(os.environ.get("VAD_MAX_SPEECH_S", "20.0"))
VAD_BUFFER_S = 60.0
VAD_WINDOW = 512
VAD_PREROLL_S = float(os.environ.get("VAD_PREROLL_MS", "500")) / 1000.0
VAD_IDLE_RESET_S = float(os.environ.get("VAD_IDLE_RESET_S", "2.0"))

PREVIEW_STEP_S = float(os.environ.get("COHERE_STREAM_STEP_S", "0.55"))
MIN_PREVIEW_AUDIO_S = 0.35
ROLLOVER_MIN_S = float(os.environ.get("COHERE_STREAM_ROLLOVER_S", "7.0"))
ROLLOVER_SOFT_S = float(os.environ.get("COHERE_STREAM_ROLLOVER_SOFT_S", "12.0"))
HARD_CUT_OVERLAP_S = 0.45

FLUSH_PEAK = 3 / 32768
FLUSH_HOLD = 0.25

CONTEXT_TOKENS = int(os.environ.get("COHERE_CONTEXT", "4096"))
MAX_TOKENS = int(os.environ.get("COHERE_MAX_TOKENS", "384"))
DRY_MULTIPLIER = float(os.environ.get("COHERE_DRY_MULTIPLIER", "0.8"))
DRY_ALLOWED_LEN = int(os.environ.get("COHERE_DRY_ALLOWED_LENGTH", "3"))
DRY_LAST_N = int(os.environ.get("COHERE_DRY_LAST_N", "64"))
_REPEAT_RE = re.compile(r"(.{1,12}?)\1{9,}")

_SENTENCE_END = (".", "?", "!", "。", "？", "！", '."', '?"', '!"', "。」", "？」", "！」")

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

_SENTINEL = object()
_session_lock = asyncio.Lock()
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
    return (bin_dir / "ggml-cuda.dll").exists() or (bin_dir / "ggml-vulkan.dll").exists()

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
    if not _has_gpu_backend(bin_dir):
        raise RuntimeError(
            "Cohere Transcribe 2.0 (GPU, streaming) requires a CUDA or Vulkan GPU backend. "
            "Use Cohere Transcribe 2.0 (batch) on CPU-only machines."
        )

    port = _free_port()
    threads = min(max(4, (os.cpu_count() or 4) // 2), 8)
    cmd = [
        str(exe),
        "-m", str(model),
        "--mmproj", str(mmproj),
        "-ngl", "99",
        "--mmproj-offload",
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
    logger.info("Starting llama-server (GPU streaming, model=%s) on 127.0.0.1:%d", model.name, port)
    proc = subprocess.Popen(
        cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )

    deadline = time.monotonic() + 180
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(
                f"llama-server exited with code {proc.returncode} during GPU startup. "
                "Cohere streaming requires a working CUDA or Vulkan GPU."
            )
        try:
            with urllib_request.urlopen(f"http://127.0.0.1:{port}/health", timeout=2) as r:
                if r.status == 200 and b'"ok"' in r.read():
                    logger.info("llama-server ready (GPU streaming)")
                    return proc, port
        except Exception:
            pass
        time.sleep(0.4)
    proc.kill()
    raise RuntimeError("llama-server did not become healthy in 180s")

def _build_vad() -> sherpa_onnx.VoiceActivityDetector:
    cfg = sherpa_onnx.VadModelConfig()
    cfg.silero_vad.model = str(_models_dir / "silero_vad.onnx")
    cfg.silero_vad.threshold = VAD_THRESHOLD
    cfg.silero_vad.min_silence_duration = VAD_MIN_SILENCE_S
    cfg.silero_vad.min_speech_duration = VAD_MIN_SPEECH_S
    cfg.silero_vad.max_speech_duration = VAD_MAX_SPEECH_S
    cfg.silero_vad.window_size = VAD_WINDOW
    cfg.sample_rate = SAMPLE_RATE
    return sherpa_onnx.VoiceActivityDetector(cfg, buffer_size_in_seconds=VAD_BUFFER_S)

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
    boundary = f"----CohereStream{uuid.uuid4().hex}"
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
    with urllib_request.urlopen(req, timeout=60) as r:
        out = json.loads(r.read())
    return _collapse_repeats((out.get("text") or "").strip())

def _ends_sentence(text: str) -> bool:
    t = text.rstrip()
    return bool(t) and t.endswith(_SENTENCE_END)

def _tail_is_quiet(live: np.ndarray, tail_s: float = 0.16, ratio: float = 0.45) -> bool:
    n = int(tail_s * SAMPLE_RATE)
    if len(live) <= n * 2:
        return False
    body_rms = float(np.sqrt(np.mean(live[:-n] ** 2)))
    tail_rms = float(np.sqrt(np.mean(live[-n:] ** 2)))
    return body_rms > 1e-4 and tail_rms < body_rms * ratio

_CJK = r"\u3040-\u30ff\u3400-\u9fff\uf900-\ufaff"
_WORD = rf"[^\W_{_CJK}]+"
_BOUNDARY_TOKEN = re.compile(rf"[{_CJK}]|{_WORD}(?:['’]{_WORD})*")

def _trim_carry(text: str, previous: str) -> str:
    if not previous or not text:
        return text
    tail = [m.group().casefold() for m in _BOUNDARY_TOKEN.finditer(previous)][-6:]
    matches = list(_BOUNDARY_TOKEN.finditer(text))
    head = [m.group().casefold() for m in matches[:6]]
    for n in range(min(len(tail), len(head)), 0, -1):
        if tail[-n:] == head[:n]:
            return text[matches[n].start():] if n < len(matches) else ""
    return text

def _audio_windows(audio_queue):
    rem = np.empty(0, dtype=np.float32)
    while True:
        chunk = audio_queue.get()
        if chunk is _SENTINEL:
            return
        block = np.concatenate([rem, chunk]) if len(rem) else chunk
        end = len(block) // VAD_WINDOW * VAD_WINDOW
        for i in range(0, end, VAD_WINDOW):
            yield block[i:i + VAD_WINDOW], i + VAD_WINDOW == end and audio_queue.empty()
        rem = block[end:]

def _stream_worker(audio_queue, session_language, emit):
    vad = _build_vad()
    max_samples = int(VAD_MAX_SPEECH_S * SAMPLE_RATE)
    rollover_samples = int(ROLLOVER_MIN_S * SAMPLE_RATE)
    rollover_soft_samples = int(ROLLOVER_SOFT_S * SAMPLE_RATE)
    idle_reset_samples = int(VAD_IDLE_RESET_S * SAMPLE_RATE)
    overlap_samples = int(HARD_CUT_OVERLAP_S * SAMPLE_RATE)
    preroll_cap = max(VAD_WINDOW, int(VAD_PREROLL_S * SAMPLE_RATE))
    replay_windows = int((VAD_MIN_SPEECH_S + 0.25) * SAMPLE_RATE) // VAD_WINDOW
    history = deque(maxlen=max(replay_windows, (preroll_cap + VAD_WINDOW - 1) // VAD_WINDOW))
    live = np.empty(max(max_samples, preroll_cap) + VAD_WINDOW, dtype=np.float32)
    length = silent_samples = idle_samples = carried = 0
    line_no = 0
    last_text = carry_text = ""
    last_preview = 0.0
    last_decoded_len = 0

    for frame, caught_up in _audio_windows(audio_queue):
        vad.accept_waveform(frame)
        if not length:
            history.append(frame)
            if not vad.is_speech_detected() and vad.empty():
                idle_samples += VAD_WINDOW
                if idle_reset_samples > 0 and idle_samples >= idle_reset_samples:
                    vad.reset()
                    idle_samples = 0
                    for past in list(history)[-replay_windows:]:
                        vad.accept_waveform(past)
                if not vad.is_speech_detected() and vad.empty():
                    continue
            onset = np.concatenate(history)[-preroll_cap:]
            length = len(onset)
            live[:length] = onset
            history.clear()
            idle_samples = 0
        elif np.max(np.abs(frame)) < FLUSH_PEAK:
            silent_samples += VAD_WINDOW
        else:
            live[length:length + VAD_WINDOW] = frame
            length += VAD_WINDOW
            silent_samples = 0

        endpoint = not vad.empty() or silent_samples >= FLUSH_HOLD * SAMPLE_RATE
        hard_cut = not endpoint and length >= max_samples
        now = time.monotonic()
        if not (endpoint or hard_cut):
            if (not caught_up or length < MIN_PREVIEW_AUDIO_S * SAMPLE_RATE
                    or length <= last_decoded_len or now - last_preview < PREVIEW_STEP_S):
                continue

        if length == carried:
            text, ms = "", 0
        else:
            t0 = time.perf_counter()
            try:
                text = _trim_carry(_transcribe(live[:length], session_language), carry_text)
            except Exception as e:
                logger.error("Transcription failed: %s", e)
                text = last_text
            ms = round((time.perf_counter() - t0) * 1000)
            last_preview = now
            last_decoded_len = length

        sentence = (_ends_sentence(text) and
                    (length >= rollover_soft_samples or
                     (length >= rollover_samples and _tail_is_quiet(live[:length]))))
        final = endpoint or hard_cut or sentence
        if text and (final or text != last_text):
            if not last_text:
                line_no += 1
            emit(line_no, text, final=final, decode_ms=ms)
            last_text = text
        if not final:
            continue

        logger.info("Final: %.2fs for %.2fs audio: %s", ms / 1000.0, length / SAMPLE_RATE, text)
        vad.reset()
        silent_samples = 0
        last_text = ""
        if hard_cut and 0 < overlap_samples < length:
            live[:overlap_samples] = live[length - overlap_samples:length]
            length = overlap_samples
            carry_text = text
        else:
            length = 0
            carry_text = ""
        carried = last_decoded_len = length

app = FastAPI()

@app.get("/health")
def health():
    return {"status": "ok", "engine": "cohere-stream"}

@app.websocket("/asr")
async def asr(ws: WebSocket):
    await ws.accept()
    if _session_lock.locked():
        await ws.close(code=1013, reason="engine busy: one session at a time")
        return
    q = ws.query_params.get("language")
    session_language = _norm_lang(q) if q is not None else _default_language
    logger.info("Session language: %s", session_language or "auto-detect")
    async with _session_lock:
        loop = asyncio.get_running_loop()
        result_queue: asyncio.Queue = asyncio.Queue()
        audio_queue: queue.Queue = queue.Queue()

        def emit(line_no: int, text: str, final: bool = False, decode_ms: int | None = None):
            msg = {"lines": [{"text": text, "speaker": 0}], "line_count": line_no}
            if final:
                msg["final"] = True
            if decode_ms is not None:
                msg["decode_ms"] = decode_ms
            loop.call_soon_threadsafe(result_queue.put_nowait, msg)

        worker = threading.Thread(target=_stream_worker, args=(audio_queue, session_language, emit), daemon=True)
        worker.start()

        async def send_results():
            while True:
                msg = await result_queue.get()
                if msg is None:
                    break
                await ws.send_text(json.dumps(msg))

        sender = asyncio.create_task(send_results())

        await ws.send_text(json.dumps({"type": "ready"}))
        logger.info("Session started")
        try:
            while True:
                data = await ws.receive_bytes()
                pcm = np.frombuffer(data, dtype=np.int16).astype(np.float32) / 32768.0
                audio_queue.put(pcm)
        except WebSocketDisconnect:
            logger.info("Session closed by client")
        except Exception as e:
            logger.error("Session error: %s", e)
        finally:
            audio_queue.put(_SENTINEL)
            await asyncio.to_thread(worker.join, 10)
            result_queue.put_nowait(None)
            try:
                await sender
            except Exception:
                pass
            logger.info("Session ended")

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

    logger.info("Cohere Transcribe 2.0 streaming (%s) ready, listening on 127.0.0.1:%d",
                model_id, args.port)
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
