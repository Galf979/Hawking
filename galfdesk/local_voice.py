"""Local streaming Mandarin when a realtime session has no remaining duration.

Audio never leaves this recognizer. Only final explicit requests may enter the same
desktop actions or optional Ark planner as typed instructions.
"""

import asyncio
import json
import re
import time
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache

from .config import BASE, load_ark
from .contract import contains_key
from .conversation import directed, follows
from .fast import Direct
from .live import echo, meaningful, microphone, stop_request, words
from .media import CHUNK, RATE
from .runtime import ProtocolFailure

MODEL_PATH = BASE / "models" / "vosk-model-small-cn-0.22"


@lru_cache(maxsize=1)
def _model():
    import vosk

    vosk.SetLogLevel(-1)
    return vosk.Model(str(MODEL_PATH))


def transcript(text):
    text = re.sub(r"(?<=[\u3400-\u9fff])\s+(?=[\u3400-\u9fff])", "", text)
    return text.strip()


class Decoder:
    """Work in 80 ms batches on one worker. VAD marks trailing silence."""

    def __init__(self):
        model = _model()
        from vosk import KaldiRecognizer

        self.recognizer = KaldiRecognizer(model, RATE)
        self.recognizer.SetWords(True)

    def read(self, data, final):
        rec = self.recognizer
        accepted = rec.AcceptWaveform(data)
        if not accepted and not final:
            return False, transcript(json.loads(rec.PartialResult()).get("partial", "")), 0.0
        obj = json.loads(rec.FinalResult() if not accepted else rec.Result())
        rec.Reset()
        tokens = obj.get("result", [])
        score = sum(t.get("conf", 0) for t in tokens) / max(len(tokens), 1)
        return True, transcript(obj.get("text", "")), score


class LocalVoice:
    local = True
    images = 0

    def __init__(self, runtime, notify, meter, on_keyboard=None):
        self.r = runtime
        self.running = False
        self.notify = notify
        self.meter = meter
        self.epoch = 0
        self.last = ("", 0.0)
        self.ready = asyncio.Event()
        self.has_ark = False
        self.on_keyboard = on_keyboard

    def invalidate(self):
        from .speaker_gate import flush

        flush()
        self.epoch += 1
        self.last = ("", 0.0)
        if self.running and self.on_keyboard:
            self.on_keyboard()

    def dispatch(self, text, confidence):
        recorder = getattr(self.r, "recorder", None)
        if (
            not self.running
            or not self.r.armed
            or not meaningful(text, model_led=getattr(self.r, "model_led", False))
            or contains_key(text)
        ):
            self.notify("caption_clear", "")
            return
        if len(text) > 500 or not text.isprintable():
            self.notify("caption_clear", "")
            return
        if not stop_request(text) and echo(self.r, text):
            if recorder:
                recorder.rejected("echo")
            return
        self.notify("caption", text)
        if stop_request(text):
            self.last = ("", 0.0)
            self.r.stop(False)
            self.notify("stopped", "已停止当前任务，继续本机听写")
            return
        if confidence >= 0.60 and getattr(self.r, "check_progress", lambda _: False)(text) is True:
            return
        key = words(text)
        if key == self.last[0] and time.monotonic() - self.last[1] < 2.0:
            if recorder:
                recorder.rejected("duplicate")
            self.notify("caption_clear", "")
            return
        if getattr(self.r, "model_led", False) is True:
            if not self.has_ark or not self.r.enhance:
                self.notify(
                    "unclear", "本机听写已就绪。当前没有可用的视觉模型，请检查智能增强和方舟配置。"
                )
                return
            if confidence < 0.50:
                if recorder:
                    recorder.rejected("low_confidence")
                self.notify("unclear", "这句听得不够清楚，请再说一遍。")
                return
            # Let the model read natural follow-ups, without matching a fixed set of verbs.
            self.r.start(None, text=text)
            self.last = (key, time.monotonic())
            return
        intent = self.r.direct(text)
        if confidence < 0.60:
            if recorder:
                recorder.rejected("low_confidence")
            self.notify("unclear", "本机没听清，请再说一次或用键盘输入")
            return
        if intent:
            if intent.operation != "context":
                self.r.question = None
            self.r.start(None, Direct(intent, text), text=text)
        elif (
            self.has_ark
            and self.r.enhance
            and confidence >= 0.78
            and (directed(text) or getattr(self.r, "question", None) or follows(self.r, text))
        ):
            self.r.start(None, text=text)
        else:
            if recorder:
                recorder.rejected("low_confidence" if confidence < 0.78 else "no_route")
            self.notify("unclear", "未识别为明确的桌面指令，继续本机听写")
            return
        self.last = key, time.monotonic()

    async def run(self, source=None):
        loop = asyncio.get_running_loop()
        worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="local-asr")
        try:
            try:
                decoder = await loop.run_in_executor(worker, Decoder)
            except Exception as exc:
                raise ProtocolFailure(
                    "豆包通话时长已用尽。本机中文模型无法加载，仍可用键盘输入。"
                ) from exc
            if not self.r.armed:
                return
            self.has_ark = bool(self.r.enhance and load_ark())
            self.running = True
            self.ready.set()
            self.notify("live", "本机中文听写已就绪，支持语音停止和改口")
            stream = source if source is not None else microphone(self.meter, self.notify)
            buffer = bytearray()
            speech = silent = 0
            discard = False
            previous = ""
            async for data in stream:
                if not self.running or not self.r.armed:
                    break
                if len(data) != CHUNK:
                    raise ProtocolFailure("本机听写音频包长度异常")
                if discard:
                    silent = 0 if any(data) else silent + 1
                    if silent >= 16:
                        discard = False
                        silent = 0
                    continue
                if any(data):
                    if not speech:
                        epoch, generation = self.epoch, self.r.generation
                    speech += 1
                    silent = 0
                elif speech:
                    silent += 1
                    if silent == 10 and hasattr(self.r, "anticipation"):
                        self.r.anticipation.warm()
                else:
                    continue
                buffer.extend(data)
                final = silent >= 16 or speech >= 900
                if not final and len(buffer) < 4 * CHUNK:
                    continue
                ended, text, score = await loop.run_in_executor(
                    worker, decoder.read, bytes(buffer), final
                )
                buffer.clear()
                valid = (
                    self.running
                    and self.r.armed
                    and epoch == self.epoch
                    and generation == self.r.generation
                )
                if ended:
                    if speech >= 900:
                        discard = True
                        self.notify("unclear", "这句话太长了，请分成较短的指令")
                    elif valid:
                        self.dispatch(text, score)
                    speech = silent = 0
                    previous = ""
                elif (
                    valid
                    and text
                    and text != previous
                    and not contains_key(text)
                    and not echo(self.r, text, partial=True)
                ):
                    if hasattr(self.r, "voice_draft"):
                        self.r.voice_draft(text)
                    self.notify("partial", text)
                    previous = text
        finally:
            self.running = False
            self.invalidate()
            worker.shutdown(wait=False, cancel_futures=True)
            self.meter(0)
