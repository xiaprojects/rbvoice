"""Speech output: one Piper process for the whole session, played through pipe-play.sh.

A fault here must not stop recognition or recording (RBP-001-60): say() never raises, never waits
for ever, and starts Piper again when it died. It returns False when the text was not spoken.
"""
import os
import queue
import subprocess
import threading
import traceback

SAMPLE_RATE_PLAY = 22500


class Speech:
    # Piper loads its model before the first sentence: slow on a cold SD card
    FIRST_AUDIO_S = 30.0
    # The sentence is over when Piper has been silent this long
    END_OF_SPEECH_S = 1.0
    # A sound card that hangs is given up after this
    PLAY_MAX_S = 120.0

    def __init__(self, model, config, out, recordings):
        self.model = model
        self.config = config
        self.out = out
        self.recordings = recordings
        self.proc = None
        self.audio = None

    def start(self):
        """Start Piper; raises when its model is missing or it cannot run."""
        for what, path in (("model", self.model), ("config", self.config)):
            if not path or not os.path.isfile(path):
                raise RuntimeError(f"PIPER {what} not found: {path}")
        command = ['piper', '--model', self.model, '--config', self.config, '--output_raw']
        print(f"Starting Piper process: {command}")
        self.proc = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=subprocess.DEVNULL, bufsize=0)
        # A new queue: a late reader of the process before cannot mix its audio in
        self.audio = queue.Queue()
        threading.Thread(target=self._read, args=(self.proc, self.audio), daemon=True, name="piper").start()

    @staticmethod
    def _read(proc, audio):
        try:
            while True:
                chunk = proc.stdout.read(4096)
                if not chunk:
                    break
                audio.put(chunk)
        except Exception:
            print(traceback.format_exc())
        finally:
            print("Piper stdout reader exiting")

    def alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def stop(self):
        proc, self.proc = self.proc, None
        if proc is not None:
            proc.kill()
            proc.wait()

    def say(self, text: str, timestamp: str) -> bool:
        """Speak, and keep vrout_<timestamp>.wav. True when it was played."""
        text = " ".join((text or "").split())
        if not text:
            return True
        try:
            # Once more with a new Piper when it died before giving any audio
            for _ in range(2):
                if not self.alive():
                    self.start()
                pcm, played = self._say(text)
                if pcm:
                    self.recordings.wav("vrout", timestamp, pcm, SAMPLE_RATE_PLAY)
                    return played
                if self.alive():
                    print(f"Piper gave no audio in {self.FIRST_AUDIO_S:.0f} s: stopped")
                    # Its audio must not come out later, as if it were new
                    self.stop()
                    return False
        except Exception:
            print(traceback.format_exc())
        print(f"NOT SPOKEN: {text}")
        return False

    def _say(self, text):
        """(audio, played) of one sentence; no audio when Piper died or hangs."""
        while not self.audio.empty():
            self.audio.get_nowait()
        try:
            self.proc.stdin.write((text + "\n").encode("utf-8"))
            self.proc.stdin.flush()
        except OSError as e:
            print(f"Piper: {e}")
            self.stop()
            return b"", False
        pcm = bytearray()
        player = None
        played = True
        waited = 0.0
        try:
            while True:
                try:
                    chunk = self.audio.get(timeout=0.25)
                except queue.Empty:
                    waited += 0.25
                    if waited >= (self.END_OF_SPEECH_S if pcm else self.FIRST_AUDIO_S) or not self.alive():
                        break
                    continue
                waited = 0.0
                pcm.extend(chunk)
                # After a playback error the rest is still taken from Piper, or it would open the next reply
                if played:
                    try:
                        if player is None:
                            player = Player(self.out, self.PLAY_MAX_S)
                        player.write(chunk)
                    except OSError as e:
                        print(f"Playback failed: {e}")
                        played = False
        finally:
            if player is not None:
                played = player.finish() and played
        return bytes(pcm), played

    def play(self, pcm: bytes) -> bool:
        """Play raw audio, such as the beep; never raises."""
        try:
            player = Player(self.out, 5.0)
            try:
                player.write(pcm)
            finally:
                ok = player.finish()
            return ok
        except OSError as e:
            print(f"Playback failed: {e}")
            return False


class Player:
    """One pipe-play.sh, killed after max_s."""

    def __init__(self, out, max_s):
        self.proc = subprocess.Popen(['pipe-play.sh', out, f"{SAMPLE_RATE_PLAY}"], stdin=subprocess.PIPE)
        self.guard = threading.Timer(max_s, self.proc.kill)
        self.guard.daemon = True
        self.guard.start()

    def write(self, pcm):
        self.proc.stdin.write(pcm)
        self.proc.stdin.flush()

    def finish(self) -> bool:
        """Wait for the end of the sound. False when the player failed."""
        try:
            self.proc.stdin.close()
        except OSError:
            pass
        code = self.proc.wait()
        self.guard.cancel()
        if code:
            print(f"pipe-play.sh ended with {code}")
        return code == 0
