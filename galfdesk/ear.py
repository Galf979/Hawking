"""Optional, local, in-memory Mandarin recognition for reversible launch commands."""

import asyncio
import time
from collections import deque

from .fast import Direct
from .media import CHUNK


def decode(pcm, limit=1.3):
    import pythoncom
    import win32com.client as com

    pythoncom.CoInitialize()
    listener = None
    recognizer = None

    class Events:
        finished = False
        phrase = ""
        confidence = 0.0

        def OnRecognition(self, stream, position, typ, result):
            info = com.Dispatch(result).PhraseInfo
            self.phrase = info.GetText()
            self.confidence = info.Rule.EngineConfidence
            self.finished = True

        def OnFalseRecognition(self, *args):
            self.finished = True

        def OnEndStream(self, *args):
            self.finished = True

    try:
        stream = com.Dispatch("SAPI.SpMemoryStream")
        fmt = com.Dispatch("SAPI.SpAudioFormat")
        fmt.Type = 18
        stream.Format = fmt
        stream.SetData(pcm + bytes(CHUNK * 38))
        recognizer = com.Dispatch("SAPI.SpInProcRecognizer")
        recognizer.AudioInputStream = stream
        context = recognizer.CreateRecoContext()
        listener = com.WithEvents(context, Events)
        grammar = context.CreateGrammar(1)
        grammar.DictationLoad()
        grammar.DictationSetState(1)
        recognizer.State = 1
        deadline = time.perf_counter() + limit
        while not listener.finished and time.perf_counter() < deadline:
            pythoncom.PumpWaitingMessages()
            time.sleep(0.003)
        return listener.phrase, listener.confidence
    finally:
        if recognizer is not None:
            recognizer.State = 0
        if listener is not None:
            listener.close()
        pythoncom.CoUninitialize()


class QuickEar:
    def __init__(self, live):
        self.live = live
        self.buffer = deque(maxlen=240)
        self.silent = self.length = 0
        self.start = 0.0
        self.job = None
        self.recent = deque(maxlen=4)
        self.serial = 0

    def feed(self, data):
        if not hasattr(self.live.r, "direct"):
            return
        if not self.length and not any(data) and len(self.buffer) >= 6:
            self.buffer.popleft()
        self.buffer.append(data)
        if any(data):
            if not self.length:
                self.start = time.perf_counter()
                self.serial += 1
                self.generation = self.live.r.generation
            self.length += 1
            self.silent = 0
        elif self.length:
            self.silent += 1
            if self.silent >= 10:
                if 14 <= self.length <= 195 and (not self.job or self.job.done()):
                    self.job = asyncio.create_task(
                        self.try_launch(b"".join(self.buffer), self.start, self.serial, self.generation)
                    )
                self.length = self.silent = 0
                self.buffer.clear()
                self.buffer.extend([bytes(CHUNK)] * 4)

    def clear(self):
        self.recent.clear()
        self.serial += 1
        self.buffer.clear()
        self.length = self.silent = 0
        if self.job:
            self.job.cancel()

    async def try_launch(self, data, started, serial, generation):
        live = self.live
        r = live.r
        if r.busy or started < live.last_keyboard or generation != r.generation:
            return
        try:
            phrase, score = await asyncio.wait_for(asyncio.to_thread(decode, data), 1.45)
            voice = getattr(r, "reply_voice", None)
            if voice and hasattr(voice, "echoes") and voice.echoes(phrase):
                return
            if (
                serial != self.serial
                or not live.running
                or not r.armed
                or r.busy
                or started < live.last_keyboard
                or generation != r.generation
            ):
                return
            intent = r.direct(phrase)
            if not intent or intent.operation not in ("browser", "app"):
                return
            # Only an isolated, reversible browser launch gets the lower threshold.
            if score < (0.08 if intent.operation == "browser" else 0.45):
                return
            plan = Direct(intent, phrase)
            live.notify("caption", phrase)
            task = r.start(None, plan)
            turn = r.turn
            live.turn = turn
            self.recent.append((started, time.perf_counter(), intent, task, turn))
            live.note("on_device_launch")
        except Exception:
            # Missing SAPI model or a recognition miss leaves the live model in charge.
            return

    def take(self, question):
        if not question.intent:
            return None
        for record in tuple(self.recent):
            start, end, intent, task, turn = record
            same = (
                intent.operation == question.intent.operation
                and intent.argument == question.intent.argument
            )
            if same and start - 0.5 <= question.created <= end + 3.5 and time.perf_counter() - end <= 5:
                self.recent.remove(record)
                return task, turn
        return None
