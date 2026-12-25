"""
The three voice functions on their switches, end to end (rb-platform RBP-001).

Each scenario runs the real rbvoice.py in its own process, with stand-ins on PATH and PYTHONPATH:
piper, pipe-play.sh, pipe-rec.sh and vosk, and a fake RB-01 with the bridge and /alerts WebSockets.
The scenarios wait far more than they compute, so all of them run at the same time.
"""
import base64
import hashlib
import json
import os
import struct
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from itertools import product

import pytest

from conftest import ROOT, RULES, FakeRB

PIPER = """#!/usr/bin/env python3
import json, os, sys, time
log = os.environ["FAKE_LOG"]
open(log + "/piper_started", "a").write("x")
for line in sys.stdin:
    if os.environ.get("FAKE_ENGINE") == "dies_once" and not os.path.exists(log + "/died"):
        open(log + "/died", "w").close()
        sys.exit(1)
    with open(log + "/spoken", "a") as f:
        f.write(json.dumps([time.time(), line.strip()]) + "\\n")
    sys.stdout.buffer.write(b"\\1\\2" * 4000)
    sys.stdout.buffer.flush()
"""
PLAY = """#!/bin/bash
[ "$FAKE_PLAY" = broken ] && exit 1
cat >> "$FAKE_LOG/played"
"""
# loud speech, then silence; "dead": no capture device; "stall": it hangs in the middle of speech
MIC = """#!/usr/bin/env python3
import os, sys, time
open(os.environ["FAKE_LOG"] + "/mic", "a").write("x")
mode = os.environ.get("FAKE_MIC", "")
if mode == "dead":
    sys.exit(1)
loud, quiet = b"\\x00\\x20" * 2048, b"\\x00\\x00" * 2048
def send(chunk, n):
    for _ in range(n):
        sys.stdout.buffer.write(chunk)
        sys.stdout.buffer.flush()
        time.sleep(0.005)
send(quiet, 3)
send(loud, 10)
if mode == "stall":
    time.sleep(25)
send(quiet, 60)
while True:
    send(quiet, 1)
    time.sleep(0.02)
"""
VOSK = """
import json, os
class Model:
    def __init__(self, path):
        open(os.environ["FAKE_LOG"] + "/vosk", "w").close()
def SetLogLevel(level): pass
class KaldiRecognizer:
    def __init__(self, *args): self.n = 0
    def Reset(self): self.n = 0
    def AcceptWaveform(self, data):
        self.n += 1
        return self.n == 12
    def Result(self): return json.dumps({"text": "computer dimmi la quota"})
"""
ABSENT = "raise ImportError('not installed')\n"

YELLOW = {"Id": 2, "Type": 1, "Title": "OILAVG yellow 110", "Tts": "yellow alert"}
RED = {"Id": 3, "Type": 1, "Title": "OILAVG red 120", "Tts": "red alert"}
FIRST = {"Id": 1, "Type": 1, "Title": "first", "Tts": "first alert"}


class FakeRB01(FakeRB):
    """FakeRB with the addons bridge and the two WebSockets of roastbeef."""

    def reset(self):
        super().reset()
        self.bridge = {}
        self.sockets = {"/alerts": [], "/bridge/float/ws": []}

    def send(self, path, message):
        payload = json.dumps(message).encode()
        head = bytes([0x81, len(payload)]) if len(payload) < 126 else b"\x81\x7e" + struct.pack(">H", len(payload))
        for wfile in self.sockets[path]:
            wfile.write(head + payload)

    def post_bridge(self, values):
        changed = any(self.bridge.get(k) != v for k, v in values.items())
        self.bridge.update(values)
        if changed:
            self.send("/bridge/float/ws", self.bridge)

    def handler(self):
        rb = self
        base = super().handler()

        class Handler(base):
            def do_GET(self):
                if self.path in rb.sockets:
                    key = self.headers["Sec-WebSocket-Key"].encode()
                    accept = base64.b64encode(hashlib.sha1(key + b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11").digest())
                    self.wfile.write(b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n"
                                     b"Connection: Upgrade\r\nSec-WebSocket-Accept: " + accept + b"\r\n\r\n")
                    rb.sockets[self.path].append(self.wfile)
                    self.rfile.read()
                elif self.path == "/bridge/float":
                    self.reply(200, rb.bridge)
                else:
                    super().do_GET()

            def do_POST(self):
                if self.path == "/bridge/float":
                    rb.post_bridge(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
                    self.reply(200)
                else:
                    super().do_POST()

        return Handler


class Run:
    """One rbvoice.py process, from start to what the scenario waits for."""

    def __init__(self, tmp, conf=None, args=(), vosk=True, piper=True, rec=True, **fakes):
        self.log, self.rbdir, self.rec = tmp / "log", tmp / "rb", tmp / "rec"
        bin_dir, lib = tmp / "bin", tmp / "lib"
        for folder in (self.log, self.rbdir, bin_dir, lib) + ((self.rec,) if rec else ()):
            folder.mkdir(parents=True)
        for name, text in (("piper", PIPER), ("pipe-play.sh", PLAY), ("pipe-rec.sh", MIC)):
            (bin_dir / name).write_text(text)
            (bin_dir / name).chmod(0o755)
        (lib / "vosk.py").write_text(VOSK if vosk else ABSENT)
        if not vosk:
            (lib / "text_to_num.py").write_text(ABSENT)
        (self.rbdir / RULES.name).write_text(RULES.read_text())
        if conf is not None:
            (self.rbdir / "rbvoice.conf").write_text(conf)
        (tmp / "voice.onnx").touch()
        voice = str(tmp / ("voice.onnx" if piper else "missing.onnx"))
        self.rb = FakeRB01()
        # Left by a run before, with recognition on
        self.rb.bridge = {"voice_wakeword": 1}
        self.out = open(self.log / "out", "w")
        self.proc = subprocess.Popen(
            [sys.executable, "-u", str(ROOT / "rbvoice.py"), "--server", self.rb.url, "--rb-dir", str(self.rbdir),
             "--cases", str(ROOT / "rbvoice-cases.it.json"), "--rec", str(self.rec), "--out", "x",
             "--piper-model", voice, "--piper-json", voice, *args],
            env={**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "PYTHONPATH": str(lib),
                 "FAKE_LOG": str(self.log), **{f"FAKE_{k.upper()}": v for k, v in fakes.items()}},
            stdout=self.out, stderr=subprocess.STDOUT, cwd=tmp)

    def text(self):
        return (self.log / "out").read_text()

    def spoken(self):
        path = self.log / "spoken"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def said(self):
        return [text for _, text in self.spoken()]

    def replies(self):
        """What the display shows as answers to voice commands."""
        return [b["out"] for b in self.rb.calls("PUT", "/remote/voice")
                if b["key"] == "VOICE" and b["in"] and b["out"]]

    def files(self, pattern):
        return sorted(p for p in self.rec.glob(pattern) if not p.name.endswith(".tmp"))

    def used(self, name):
        return (self.log / name).exists()

    def wait(self, condition, seconds=20):
        """True when the condition came true; the caller asserts, with the log at hand."""
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            if condition():
                return True
            if self.proc.poll() is not None:
                return bool(condition())
            time.sleep(0.02)
        return False

    def alert(self, *alerts):
        self.wait(lambda: self.rb.sockets["/alerts"])
        for alert in alerts:
            self.rb.send("/alerts", alert)

    def close(self):
        if self.proc.poll() is None:
            self.proc.terminate()
        self.proc.wait(10)
        # The fake capture has a process group of its own, and ends with its pipe
        self.out.close()
        self.rb.server.shutdown()


def conf_of(tts, vr, recorder):
    return "".join(f"{k}={'on' if v else 'off'}\n" for k, v in (("TTS", tts), ("VR", vr), ("RECORDER", recorder)))


def use(run, tts, vr, recorder):
    """Uses each function that is on, and waits for its result."""
    if vr or recorder:
        run.wait(lambda: run.used("mic"))
    if vr:
        run.wait(run.replies)
    if recorder:
        run.wait(lambda: run.files("vrin_*.wav"))
    if tts:
        run.alert(FIRST)
        run.wait(lambda: "first alert" in run.said())
        run.wait(lambda: run.rb.bridge.get("voice_tts") == 1)
    if recorder and vr:
        run.wait(lambda: run.files("vr_*.json"))
    if recorder and tts:
        run.wait(lambda: len(run.files("vrout_*.wav")) >= 2)
    if not (tts or vr or recorder):
        run.wait(lambda: False, 10)


COMBINATIONS = list(product((True, False), repeat=3))
OLD_ARGS = ("--dev", "plughw:1,0", "--model", "model", "--threshold", "450", "--llm-mode", "off",
            "--llm-url", "http://127.0.0.1:1", "--llm-deadline", "30", "--alerts", "on")


def combination(switches):
    def scenario(tmp):
        run = Run(tmp, conf_of(*switches), OLD_ARGS)
        use(run, *switches)
        return run
    return scenario


def tts_only(tmp):
    """With neither vosk, text2num nor a microphone."""
    run = Run(tmp, conf_of(True, False, False), vosk=False)
    run.wait(lambda: run.rb.sockets["/bridge/float/ws"] and not run.rb.bridge.get("voice_wakeword"))
    sent = time.time()
    run.alert(FIRST)
    run.wait(lambda: "first alert" in run.said())
    run.delay = next((t for t, text in run.spoken() if text == "first alert"), sent + 99) - sent
    # Both arrive while the first is being spoken
    run.alert(YELLOW, RED)
    run.wait(lambda: len(run.said()) >= 4)
    # The pilot presses push to talk, and the wake word button
    run.rb.post_bridge({"voice_trigger": 1, "voice_wakeword": 1})
    run.wait(lambda: not run.rb.bridge["voice_trigger"] and not run.rb.bridge["voice_wakeword"])
    # The RB-01 restarts: its bridge is empty, until another addon writes to it
    run.rb.bridge = {}
    run.rb.post_bridge({"qnh": 1013})
    run.wait(lambda: "voice_recognition" in run.rb.bridge and "voice_tts" in run.rb.bridge)
    return run


def before_update(tmp):
    """The arguments of the old rbvoice.sh, and no rbvoice.conf."""
    run = Run(tmp, None, OLD_ARGS)
    use(run, True, True, True)
    return run


def no_piper(tmp):
    run = Run(tmp, conf_of(1, 1, 1), OLD_ARGS, piper=False)
    use(run, False, True, True)
    return run


def no_vosk(tmp):
    run = Run(tmp, conf_of(1, 1, 1), OLD_ARGS, vosk=False)
    use(run, True, False, True)
    return run


def no_microphone(tmp):
    run = Run(tmp, conf_of(1, 1, 1), OLD_ARGS, mic="dead")
    use(run, True, False, False)
    return run


def microphone_hangs(tmp):
    run = Run(tmp, conf_of(1, 1, 0), OLD_ARGS, mic="stall")
    run.wait(lambda: run.used("mic"))
    use(run, True, False, False)
    return run


def no_disk(tmp):
    run = Run(tmp, conf_of(1, 1, 1), OLD_ARGS, rec=False)
    use(run, True, True, False)
    return run


def no_sound_card(tmp):
    run = Run(tmp, conf_of(1, 1, 0), OLD_ARGS, play="broken")
    run.wait(run.replies)
    run.wait(lambda: run.rb.bridge.get("voice_tts") == 0)
    return run


def alerts_off(tmp):
    """The voice works and answers commands, but ALERTS=off in rbvoice.sh."""
    run = Run(tmp, conf_of(1, 1, 0), OLD_ARGS[:-1] + ("off",))
    run.wait(lambda: any(reply in run.said() for reply in run.replies()))
    return run


def piper_dies(tmp):
    run = Run(tmp, conf_of(1, 0, 0), vosk=False, engine="dies_once")
    use(run, True, False, False)
    return run


SCENARIOS = {f"{int(t)}{int(v)}{int(r)}": combination((t, v, r)) for t, v, r in COMBINATIONS}
SCENARIOS.update({f.__name__: f for f in (tts_only, before_update, no_piper, no_vosk, no_microphone,
                                         microphone_hangs, no_disk, no_sound_card, alerts_off, piper_dies)})


@pytest.fixture(scope="module")
def runs(tmp_path_factory):
    """scenario name -> a finished Run. A scenario that fails raises in the test that asks for it."""
    def play(name):
        run = SCENARIOS[name](tmp_path_factory.getbasetemp() / f"run-{name}")
        code = run.proc.poll()
        run.close()
        run.code = code  # None while it was still running
        return run

    with ThreadPoolExecutor(len(SCENARIOS)) as pool:
        futures = {name: pool.submit(play, name) for name in SCENARIOS}
    return lambda name: futures[name].result()


# Covers: RBP-001-10
@pytest.mark.parametrize("tts, vr, recorder", COMBINATIONS)
def test_every_combination(runs, tts, vr, recorder):
    run = runs(f"{int(tts)}{int(vr)}{int(recorder)}")
    assert run.used("piper_started") == run.used("played") == tts, run.text()
    assert ("first alert" in run.said()) == tts, run.text()
    assert run.used("vosk") == bool(run.replies()) == vr, run.text()
    assert run.used("mic") == (vr or recorder), run.text()
    assert bool(run.files("vrin_*.wav")) == recorder, run.text()
    assert bool(run.files("vrout_*.wav")) == (recorder and tts), run.text()
    if not recorder:
        assert run.files("*") == []
    assert run.rb.bridge["voice_recognition"] == int(vr)
    assert run.rb.bridge["voice_tts"] == int(tts)
    # 3: rbvoice.service does not start it again
    assert run.code == (None if tts or vr or recorder else 3), run.text()


# Covers: RBP-001-20
def test_tts_only_needs_no_vosk_and_no_microphone(runs):
    run = runs("tts_only")
    assert "first alert" in run.said(), run.text()
    assert not run.used("mic") and not run.used("vosk")
    assert run.code is None


# Covers: RBP-001-70
def test_without_microphone_alerts_are_spoken_at_once_red_first(runs):
    run = runs("tts_only")
    assert run.delay < 1.0, run.text()
    assert run.said()[1:] == ["first alert", "red alert", "yellow alert"], run.text()


# Covers: RBP-001-35
def test_recognition_off_is_published_and_push_to_talk_is_released(runs):
    bridge = runs("tts_only").rb.bridge
    # After the RB-01 lost its bridge values
    assert bridge["voice_recognition"] == 0 and bridge["voice_tts"] == 1
    assert not bridge.get("voice_trigger") and not bridge.get("voice_wakeword")


# Covers: RBP-001-50
def test_an_old_start_script_behaves_as_before(runs):
    run = runs("before_update")
    assert run.used("vosk") and run.replies() and "first alert" in run.said(), run.text()
    assert run.files("vrin_*.wav") and run.files("vrout_*.wav") and run.files("vr_*.json")


# Covers: RBP-001-60
def test_without_piper_commands_and_recorder_work(runs):
    run = runs("no_piper")
    assert run.replies() and run.files("vrin_*.wav"), run.text()
    assert run.rb.bridge["voice_tts"] == 0 and run.rb.bridge["voice_recognition"] == 1


# Covers: RBP-001-60, RBP-001-35
def test_without_vosk_alerts_and_recorder_work(runs):
    run = runs("no_vosk")
    assert "first alert" in run.said() and run.files("vrin_*.wav"), run.text()
    assert run.rb.bridge["voice_recognition"] == 0


# Covers: RBP-001-60
@pytest.mark.parametrize("name", ["no_microphone", "microphone_hangs"])
def test_microphone_fault_does_not_hold_back_alerts(runs, name):
    run = runs(name)
    assert "first alert" in run.said(), run.text()


# Covers: RBP-001-60
def test_a_folder_that_cannot_be_written_does_not_stop_the_voice(runs):
    run = runs("no_disk")
    assert run.replies() and "first alert" in run.said(), run.text()
    assert any(reply in run.said() for reply in run.replies())


# Covers: RBP-001-60
def test_without_a_sound_card_commands_work(runs):
    run = runs("no_sound_card")
    assert run.replies(), run.text()
    assert run.rb.bridge["voice_tts"] == 0


# Covers: RBP-001-60
def test_piper_is_started_again(runs):
    run = runs("piper_dies")
    assert run.said()[-1] == "first alert" and len(run.said()) == 2, run.text()


# The RB-01 plays its own alert sounds unless voice_tts is 1
def test_with_alerts_off_the_voice_does_not_claim_them(runs):
    run = runs("alerts_off")
    assert any(reply in run.said() for reply in run.replies()), run.text()
    assert run.rb.bridge["voice_tts"] == 0 and run.rb.bridge["voice_recognition"] == 1, run.text()
