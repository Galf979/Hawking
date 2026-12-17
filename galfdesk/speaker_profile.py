"""Local CAM++ speaker embeddings. Only enrolled vectors are stored, protected by Windows DPAPI."""

import asyncio
import functools
import hashlib
import json
import os
import tempfile
import threading
from pathlib import Path

import numpy as np
import webrtcvad

from .config import BASE, VAULT
from .media import BLOCK, CHUNK, RATE

MODEL = BASE / "models" / "3dspeaker_speech_campplus_sv_zh-cn_16k-common.onnx"
DIGEST = "e6af4d4c444f3dab01d991bb9b7d5af98eb979e329f6c8880a19d5553561ed25"
TEMPLATE = VAULT.with_name("owner-voice.dpapi")
REQUIRED = VAULT.with_name("owner-voice.required")
_LOCK = threading.Lock()
_DIM = 192
MIN_VERIFY_FRAMES = 35


class VoiceError(ValueError):
    """UI-safe error without audio, file paths or identifiers."""


def _atomic(path: Path, blob: bytes, cancel=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.parent.is_symlink() or path.is_symlink():
        raise VoiceError("声纹存储位置不可用。")
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as temp:
        temp.write(blob)
    try:
        if cancel and cancel.is_set():
            raise VoiceError("录入已取消。")
        os.replace(temp.name, path)
    finally:
        Path(temp.name).unlink(missing_ok=True)


def enabled():
    try:
        REQUIRED.lstat()
        return True
    except FileNotFoundError:
        return False
    except OSError:
        return True


def require_enrollment():
    """Explicit, local opt-in. Missing template must not revert to open-mic mode."""
    _atomic(REQUIRED, b"owner-only\n")


def _references():
    import win32crypt

    try:
        if TEMPLATE.is_symlink() or TEMPLATE.stat().st_size > 48000:
            raise ValueError
        data = win32crypt.CryptUnprotectData(TEMPLATE.read_bytes(), None, None, None, 1)[1]
        doc = json.loads(data)
        refs = np.frombuffer(bytes.fromhex(doc["vectors"]), dtype="<f4").reshape((3, _DIM))
        if (
            doc.get("model") != DIGEST
            or not np.isfinite(refs).all()
            or not np.allclose(np.linalg.norm(refs, axis=1), 1, atol=0.001)
        ):
            raise ValueError
        return refs.copy()
    except Exception:
        raise VoiceError("请先录入本人声纹。现有声纹缺失或不可用，未开启语音。") from None


def registered():
    if not TEMPLATE.is_file():
        return False
    try:
        _references()
        return True
    except (VoiceError, OSError, ImportError):
        return False


def ready():
    try:
        return MODEL.is_file() and MODEL.stat().st_size == 28281139 and registered()
    except OSError:
        return False


def set_enabled(value):
    with _LOCK:
        if value:
            if not ready():
                raise VoiceError("请先录入本人声纹。")
            require_enrollment()
        else:
            if REQUIRED.is_symlink() or REQUIRED.parent.is_symlink():
                raise VoiceError("未能验证本机声纹设置。")
            REQUIRED.unlink(missing_ok=True)


def clear():
    # Removing a template never grants authorization to every speaker.
    with _LOCK:
        if TEMPLATE.parent.is_symlink() or TEMPLATE.is_symlink():
            raise VoiceError("未能验证本机声纹设置。")
        TEMPLATE.unlink(missing_ok=True)


@functools.lru_cache(maxsize=1)
def _engine(path, mtime, size):
    try:
        import sherpa_onnx

        if size != 28281139 or hashlib.sha256(path.read_bytes()).hexdigest() != DIGEST:
            raise ValueError
        setting = sherpa_onnx.SpeakerEmbeddingExtractorConfig(
            model=str(path), num_threads=2, debug=False, provider="cpu"
        )
        if not setting.validate():
            raise ValueError
        extractor = sherpa_onnx.SpeakerEmbeddingExtractor(setting)
        if extractor.dim != _DIM:
            raise ValueError
        return extractor
    except Exception:
        raise VoiceError("本机声纹模型缺失或校验失败，未开启语音。") from None


def _get_engine():
    try:
        stat = MODEL.stat()
        return _engine(MODEL, stat.st_mtime_ns, stat.st_size)
    except OSError:
        raise VoiceError("请先安装本机声纹模型。") from None


def embedding(engine, pcm):
    samples = np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768
    if not len(samples) or not np.isfinite(samples).all():
        raise VoiceError("没有清晰声音，请靠近麦克风再试。")
    stream = engine.create_stream()
    stream.accept_waveform(RATE, samples)
    stream.input_finished()
    if not engine.is_ready(stream):
        raise VoiceError("这段发言太短，请读完提示句。")
    v = np.asarray(engine.compute(stream), np.float32)
    norm = float(np.linalg.norm(v))
    if v.shape != (_DIM,) or not np.isfinite(norm) or norm < 1e-6:
        raise VoiceError("声音质量不足，请安静后重录。")
    return v / norm


def _trim(pcm):
    vad = webrtcvad.Vad(2)
    voice = []
    for n in range(0, len(pcm) - CHUNK + 1, CHUNK):
        frame = pcm[n : n + CHUNK]
        if (
            vad.is_speech(frame, RATE)
            and np.mean(np.frombuffer(frame, "<i2").astype(np.float32) ** 2) > 90**2
        ):
            voice.append(n)
    if len(voice) < 72:
        raise VoiceError("清晰人声不足 1.44 秒，请在安静环境读完整句子。")
    if np.mean(np.abs(np.frombuffer(pcm, "<i2").astype(np.float32)) >= 32760) > 0.03:
        raise VoiceError("音量过大，声音失真。请稍微远离麦克风。")
    return pcm[max(0, voice[0] - CHUNK * 3) : voice[-1] + CHUNK * 4]


def _capture(cancel: threading.Event) -> bytes:
    import sounddevice as sd

    if cancel.is_set():
        raise VoiceError("录入已取消。")
    data = bytearray()
    try:
        with sd.RawInputStream(channels=1, blocksize=BLOCK, samplerate=RATE, dtype="int16") as stream:
            for _ in range(200):
                if cancel.is_set():
                    raise VoiceError("录入已取消。")
                pcm, dropped = stream.read(BLOCK)
                if dropped or len(pcm) != CHUNK:
                    raise VoiceError("声音有丢帧，请重新录制这段。")
                data.extend(pcm)
    except VoiceError:
        raise
    except Exception:
        raise VoiceError("无法打开麦克风。远程桌面请检查麦克风重定向。") from None
    return bytes(data)


def record_sample(cancel: threading.Event) -> bytes:
    data = _capture(cancel)
    _trim(data)
    return data


def test_microphone(cancel: threading.Event) -> str:
    """Explicit, local-only check. The dialog runs this on a worker, never in the live session."""
    from .speaker_gate import check_sample

    verifier = Verifier()
    data = _capture(cancel)
    return asyncio.run(check_sample(verifier.accepts, data, cancel))


def enroll(samples, cancel):
    import win32crypt

    if len(samples) != 3 or len(set(samples)) != 3 or any(len(x) > CHUNK * 250 for x in samples):
        raise VoiceError("请分别录制三段不同的提示语。")
    extractor = _get_engine()
    vectors = []
    for data in samples:
        if cancel.is_set():
            raise VoiceError("录入已取消。")
        vectors.append(embedding(extractor, _trim(data)))
    refs = np.stack(vectors)
    if (refs @ refs.T)[np.triu_indices(3, 1)].min() < 0.46:
        raise VoiceError("三段人声不够一致，请确保只有你说话并重新录入。")
    content = json.dumps({"model": DIGEST, "vectors": refs.astype("<f4").tobytes().hex()}).encode()
    sealed = win32crypt.CryptProtectData(content, "Galf Desk local speaker", None, None, None, 1)
    with _LOCK:
        if cancel.is_set():
            raise VoiceError("录入已取消。")
        require_enrollment()
        _atomic(TEMPLATE, sealed, cancel)


class Verifier:
    """Compare with three different phrases; never treat loudness or VAD as identity."""

    def __init__(self):
        self.refs = _references()
        self.extractor = _get_engine()
        self.center = self.refs.mean(axis=0)
        self.center /= np.linalg.norm(self.center)

    def accepts(self, pcm):
        if len(pcm) < CHUNK * MIN_VERIFY_FRAMES:
            return False
        vector = embedding(self.extractor, pcm)
        return float(self.center @ vector) >= 0.53 and np.count_nonzero(self.refs @ vector >= 0.43) >= 2
