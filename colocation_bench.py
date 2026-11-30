#!/usr/bin/env python3
"""Does rb-llm slow Vosk down when both run on the same Pi? (docs/llm-integration.md, Phase 5)

    python3 colocation_bench.py /opt/addons/rbvoice/vosk-models/vosk-model-it-0.22 \\
        /opt/stratux/www/playback/vrin_*.wav [--llama http://127.0.0.1:8080] [--max 40]

Run it on the Pi with the venv's python, rb-llm installed, and rbvoice stopped (systemctl stop
rbvoice), so only this process feeds Vosk. It recognises the recordings twice, as rbvoice.py feeds
them (4096-byte chunks):
  1. alone;
  2. while llama-server decodes back-to-back 256-token completions, as an rb-llm ask does.
For each pass it prints the real-time factor (wall / audio, must stay well below 1) and the delay
between the end of an utterance and Vosk's final result, which the pilot hears as extra latency.
It also prints the tokens/s llama-server reached while Vosk was busy, and the RSS of Vosk and of
llama-server, to check that both fit in memory.
"""
import argparse
import json
import os
import threading
import time
import urllib.request
import wave

CHUNK = 4096
PROMPT = "Descrivi in dettaglio la procedura di avviamento di un motore a pistoni, passo per passo."


def rss_mb(pid="self"):
    try:
        with open(f"/proc/{pid}/status") as f:
            for line in f:
                if line.startswith("VmRSS"):
                    return int(line.split()[1]) / 1024
    except OSError:
        pass
    return 0.0


def pids_of(name):
    found = []
    for pid in os.listdir("/proc"):
        if pid.isdigit():
            try:
                with open(f"/proc/{pid}/comm") as f:
                    if f.read().strip() == name:
                        found.append(pid)
            except OSError:
                pass
    return found


def recognise(model, wavs):
    from vosk import KaldiRecognizer
    audio = wall = 0.0
    delays = []
    for path in wavs:
        with wave.open(path) as w:
            rate = w.getframerate()
            pcm = w.readframes(w.getnframes())
        rec = KaldiRecognizer(model, rate)
        t0 = time.monotonic()
        for i in range(0, len(pcm), CHUNK):
            rec.AcceptWaveform(pcm[i:i + CHUNK])
        t1 = time.monotonic()
        rec.FinalResult()
        t2 = time.monotonic()
        audio += len(pcm) / 2 / rate
        wall += t2 - t0
        delays.append(t2 - t1)
    delays.sort()
    return audio, wall, delays


def report(label, audio, wall, delays):
    print(f"{label:16} audio {audio:6.1f} s  wall {wall:6.1f} s  RTF {wall / audio:.2f}  "
          f"final delay median {delays[len(delays) // 2] * 1000:.0f} ms  max {delays[-1] * 1000:.0f} ms", flush=True)


class Decoder(threading.Thread):
    """Back-to-back completions on llama-server until stopped; counts the tokens it got."""

    def __init__(self, url):
        super().__init__(daemon=True)
        self.url = url.rstrip("/") + "/completion"
        self.stop = threading.Event()
        self.tokens = 0
        self.seconds = 0.0
        self.error = None

    def run(self):
        body = json.dumps({"prompt": PROMPT, "n_predict": 256, "cache_prompt": False}).encode()
        while not self.stop.is_set():
            try:
                req = urllib.request.Request(self.url, body, {"Content-Type": "application/json"})
                with urllib.request.urlopen(req, timeout=300) as r:
                    out = json.load(r)
            except Exception as e:  # noqa: BLE001 - report and stop, the bench goes on without load
                self.error = e
                return
            timings = out.get("timings", {})
            self.tokens += out.get("tokens_predicted", 0)
            self.seconds += timings.get("predicted_ms", 0) / 1000


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("model", help="Vosk model directory")
    parser.add_argument("wavs", nargs="+", help="16-bit mono recordings (vrin_*.wav)")
    parser.add_argument("--llama", default="http://127.0.0.1:8080", help="llama-server URL (rb-llm-engine)")
    parser.add_argument("--max", type=int, default=40, help="recordings to use (default 40)")
    args = parser.parse_args()

    from vosk import Model, SetLogLevel
    SetLogLevel(-1)
    wavs = args.wavs[:args.max]
    t = time.monotonic()
    model = Model(args.model)
    print(f"Vosk model load {time.monotonic() - t:.1f} s, RSS {rss_mb():.0f} MB, {len(wavs)} recordings", flush=True)

    report("alone", *recognise(model, wavs))

    decoder = Decoder(args.llama)
    decoder.start()
    time.sleep(3)  # past the first prompt evaluation
    if decoder.error:
        print(f"llama-server unreachable at {args.llama}: {decoder.error}")
        return
    result = recognise(model, wavs)
    decoder.stop.set()
    report("llm decoding", *result)
    if decoder.seconds:
        print(f"llama-server meanwhile: {decoder.tokens / decoder.seconds:.1f} tokens/s", flush=True)
    for pid in pids_of("llama-server"):
        print(f"llama-server pid {pid} RSS {rss_mb(pid):.0f} MB")
    print(f"this process (Vosk) RSS {rss_mb():.0f} MB")


if __name__ == "__main__":
    main()
