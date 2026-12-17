"""Local final replies. SAPI renders to RAM; playback never uses the global mixer controls."""

import re
import threading
import time

import sounddevice as sd

from .media import BLOCK, CHUNK, RATE
from .speech import synthesize

_FINAL = frozenset(("done", "answer", "clarify", "error"))
_PROGRESS = re.compile(
    r"^(?:正在|即将|准备(?:中|打开|启动|执行|连接)|当前正在|等待|继续聆听|听到|已连接|已开始|"
    r"连接中|执行中|处理中|分析中|加载中|识别中|定位中|重试中|进度|第\s*\d+\s*步|\d+\s*%)"
)
_SENSITIVE = re.compile(
    r"(?:密码|口令|验证码|验证代码|密钥|私钥|访问令牌|账户号码|账号|银行卡|身份证|手机号|"
    r"\b(?:password|passwd|authorization|bearer|cookies?|access[_ -]?token|token|api[_ -]?key|secret|otp|pin|sessionid)\b|"
    r"(?<![a-z])(?:sk|ark)-[\w.-]+|\S+@\S+|(?:\d[ -]?){7,}|[a-z0-9_+/-]{28,}|"
    r"(?<![a-z])[a-z]:[\\/]|\\\\|(?:^|\s)/(?:home|users|var|etc)/)",
    re.IGNORECASE,
)
_URL = re.compile(
    r"(?<![a-z0-9.-])(?:[a-z][a-z0-9+.-]*://|www\.|(?:[a-z0-9-]+\.)+[a-z]{2,}\b|"
    r"(?:\d{1,3}\.){3}\d{1,3}\b|(?:mailto|data|javascript):)[^\s，。；！？、）】]*",
    re.IGNORECASE | re.ASCII,
)
_MAX_CHARS = 96
_SYNTH_ERROR = "本机普通话合成失败，请检查 Windows 中文语音包。"
_OUTPUT_ERROR = "本机语音播放失败，请检查音频输出设备。"
_INTERNAL = re.compile(r"<\s*(/?)\s*(?:think|thinking|analysis|reasoning)\b[^>]*>", re.I)


def final_text(value):
    """Only the user-facing part of a completed answer may be displayed or spoken."""
    if not isinstance(value, str):
        return ""
    visible = []
    depth = start = 0
    for match in _INTERNAL.finditer(value):
        if match[1]:
            if depth:
                depth -= 1
            else:
                # A stream can start inside an already open reasoning span.
                visible.clear()
        else:
            if not depth:
                visible.append(value[start : match.start()])
            depth += 1
        start = match.end()
    if not depth:
        visible.append(value[start:])
    return "".join(visible).strip()


def _reply(text, kind):
    """Only speak short final prose. Never send arbitrary markup to SAPI."""
    if not isinstance(text, str) or not isinstance(kind, str) or kind not in _FINAL or len(text) > 8192:
        return ""
    text = final_text(text)
    text = re.sub(r"\[([^\]\n]+)\]\((?:https?://|www\.)[^)\n]*\)", r"\1", text, flags=re.I)
    if _SENSITIVE.search(text) or "\x60\x60\x60" in text:
        return ""
    text = _URL.sub("", text)
    text = re.sub(r"[\x60*_#<>{}\[\]|~]", "", text)
    text = " ".join(text.split()).strip(" ·:：，,；;")
    if not any(ch.isalnum() for ch in text) or _PROGRESS.match(text):
        return ""
    if len(text) > _MAX_CHARS:
        excerpt = text[: _MAX_CHARS - 1]
        cut = max(excerpt.rfind(stop) for stop in "。！？.!?")
        text = excerpt[: cut + 1] if cut >= 18 else excerpt.rstrip(" ，,、：:") + "。"
    return text


class _Playback(threading.Event):
    """The audio callback publishes a byte count, without calling Qt or taking UI locks."""

    def __init__(self):
        super().__init__()
        self.size = 0
        self.written = 0


def _play(pcm, cancel):
    """Own one private output stream. Check the generation at every 20 ms callback."""
    if cancel.is_set():
        return
    finished = threading.Event()
    cursor = 0
    progress = cancel if isinstance(cancel, _Playback) else None
    if progress is not None:
        progress.size = len(pcm)

    def fill(out, frames, timing, status):
        nonlocal cursor
        if cancel.is_set():
            out[:] = bytes(frames * 2)
            raise sd.CallbackAbort
        packet = pcm[cursor : cursor + frames * 2]
        out[:] = packet.ljust(frames * 2, b"\x00")
        cursor += len(packet)
        if progress is not None:
            progress.written = cursor
        if cursor >= len(pcm):
            raise sd.CallbackStop

    with sd.RawOutputStream(
        samplerate=RATE,
        channels=1,
        dtype="int16",
        blocksize=BLOCK,
        latency="low",
        callback=fill,
        finished_callback=finished.set,
    ) as stream:
        deadline = time.monotonic() + len(pcm) / (RATE * 2) + 2
        while not finished.wait(0.01):
            if cancel.is_set():
                stream.abort()
                return
            if time.monotonic() > deadline:
                stream.abort()
                raise TimeoutError


class ReplyVoice:
    """Thread-safe, latest-result-only speech. Constructing this object opens no audio device."""

    def __init__(self):
        self._cv = threading.Condition()
        self._pending = None
        self._current = None
        self._thread = None
        self._closed = False
        self._error = ""
        self._utterance = ""
        self._until = 0.0

    def echoes(self, text, *, partial=False):
        """Filter a textual echo, leaving distinct speech and stop requests live."""
        from difflib import SequenceMatcher

        from pypinyin import lazy_pinyin

        def simple(s):
            return re.sub(r"[\W_]+", "", s.casefold())

        with self._cv:
            if not self._current and time.monotonic() > self._until:
                return False
            phrase = self._utterance
        heard, spoken = simple(text), simple(phrase)
        if (
            not heard
            or not spoken
            or heard in ("停", "停止", "停下", "等一下", "暂停", "别说了", "取消")
        ):
            return False
        if heard in spoken:
            return True
        left = lazy_pinyin(heard[:110])
        right = lazy_pinyin(spoken[:110])
        if not left or not right:
            return False
        if partial or len(left) < len(right):
            span = len(left)
            parts = (right[i : i + span] for i in range(max(1, len(right) - span + 1)))
        else:
            parts = (right,)
        return any(SequenceMatcher(None, left, part).ratio() >= 0.78 for part in parts)

    @property
    def speaking(self):
        """True during both offline synthesis and playback; stop() clears it immediately."""
        with self._cv:
            return self._current is not None

    @property
    def error(self):
        with self._cv:
            return self._error

    @property
    def playback(self):
        """Return the current spoken excerpt and approximate output fraction, or None."""
        with self._cv:
            token = self._current
            if not isinstance(token, _Playback) or not token.size or token.is_set():
                return None
            return self._utterance, token.written / token.size

    def say(self, text, *, kind="done"):
        phrase = _reply(text, kind)
        if not phrase:
            return False
        with self._cv:
            if self._closed:
                return False
            if self._current is not None:
                self._current.set()
            self._current = _Playback()
            self._utterance = phrase
            self._pending = phrase, self._current
            self._error = ""
            if self._thread is None:
                self._thread = threading.Thread(target=self._run, name="galf-reply-voice", daemon=True)
                self._thread.start()
            self._cv.notify()
            return True

    def stop(self):
        with self._cv:
            if self._current is not None:
                self._current.set()
                self._until = time.monotonic() + 0.85
            self._current = self._pending = None

    def close(self):
        with self._cv:
            self._closed = True
            self.stop()
            self._cv.notify_all()
            thread = self._thread
        if thread and thread is not threading.current_thread():
            thread.join(timeout=0.4)

    def _run(self):
        while True:
            with self._cv:
                self._cv.wait_for(lambda: self._closed or self._pending is not None)
                if self._closed:
                    return
                text, token = self._pending
                self._pending = None
            error = ""
            pcm = None
            try:
                # speech.synthesize selects Mandarin (LCID 0804), sets a memory
                # output stream, and balances COM init/uninit in this worker.
                pcm = synthesize(text)
                if not token.is_set():
                    # The ASR fixture adds 800 ms of silence. Keep only 80 ms.
                    _play(pcm[: -36 * CHUNK] if len(pcm) > 40 * CHUNK else pcm, token)
            except Exception:
                error = _OUTPUT_ERROR if pcm is not None else _SYNTH_ERROR
            finally:
                text = pcm = None
                with self._cv:
                    if self._current is token:
                        self._current = None
                        self._error = error
                        self._until = time.monotonic() + 1.25
