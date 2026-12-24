"""Audio capture and durable files for rbvoice.py.

Recordings writes what the recorder keeps: vrin_/vrout_ WAV files and the vr_ history. With the
recorder switched off it writes nothing (RBP-001-40), and a full or broken disk never stops the
voice (RBP-001-60).

Recorder keeps one pipe-rec.sh running for the whole session. Restarting it after every
utterance lost the start of the next one: in the 2026-11-28 flight, 90 of 229 recordings
began mid-word, most within a second of the previous one.

write_durable() reaches the SD card before it returns. The Pi is switched off with the
master switch, and a recording only in the page cache is lost (vrin_20261128145603.wav
was left with 0 bytes).
"""
import json
import os
import queue
import signal
import struct
import subprocess
import threading
import traceback


def write_durable(path, chunks, atomic=False):
    """Write the byte strings in chunks to path and fsync the file and its folder.

    atomic: write a temporary file and rename it over path, so a power cut leaves the old
    or the new contents, never a truncated file (for files rewritten in place, such as
    the vr_<ts>.json history)."""
    if isinstance(chunks, (bytes, bytearray)):
        chunks = [chunks]
    target = f"{path}.tmp" if atomic else path
    with open(target, 'wb') as f:
        for chunk in chunks:
            f.write(chunk)
        f.flush()
        os.fsync(f.fileno())
    if atomic:
        os.replace(target, path)
    # A new name is durable only once its folder is synced
    folder = os.open(os.path.dirname(os.path.abspath(path)), os.O_RDONLY)
    try:
        os.fsync(folder)
    finally:
        os.close(folder)


def create_wav_header(sample_rate, num_samples=0, channels=1, bits_per_sample=16):
    """
    Create WAV header for given sample rate.

    Args:
    - sample_rate: int, e.g., 22500 or 16000
    - num_samples: int=0, set >0 to finalize sizes for audio data
    - channels: int=1 (mono)
    - bits_per_sample: int=16

    Returns: bytes, ready to prepend to raw PCM data
    """
    block_align = channels * (bits_per_sample // 8)
    byte_rate = sample_rate * block_align

    # Template matching your bytes structure
    header = b'RIFF\x00\x00\x00\x00WAVEfmt \x10\x00\x00\x00\x01\x00'
    header += struct.pack('<H', channels)
    header += struct.pack('<I', sample_rate)
    header += struct.pack('<I', byte_rate)
    header += struct.pack('<H', block_align)
    header += struct.pack('<H', bits_per_sample)
    header += b'data\x00\x00\x00\x00'

    if num_samples > 0:
        data_size = num_samples * block_align
        riff_size = 36 + data_size  # 8 + 16fmt + 8data + data_size
        # Patch sizes (little-endian uint32 at pos 4 and 40)
        header = (header[:4] + struct.pack('<I', riff_size) + 
                  header[8:40] + struct.pack('<I', data_size))

    return header


class Recordings:
    """The files of the recorder in folder; none when it is off. Never raises."""

    def __init__(self, folder, enabled):
        self.folder = folder
        self.enabled = bool(enabled)

    def wav(self, prefix, timestamp, pcm, hz):
        """Keep raw S16LE mono audio as <prefix>_<timestamp>.wav, a name RB-Cloud reads."""
        if not self.enabled or not pcm:
            return
        path = f"{self.folder}/{prefix}_{timestamp}.wav"
        try:
            write_durable(path, [create_wav_header(hz, num_samples=len(pcm) // 2), pcm])
            print(f"Saved {path} ({len(pcm)} bytes, {hz}Hz)")
            # Detached: a slow copy must not hold the voice
            subprocess.Popen(['bash', '-c', f"$PWD/bin/remotecopy.sh {path}"], stdout=subprocess.DEVNULL,
                             stderr=subprocess.STDOUT, start_new_session=True)
        except OSError as e:
            print(f"Recorder: {path} not saved ({e})")

    def history(self, startup, entries):
        """Rewrite vr_<startup>.json, the conversation of this session."""
        if not self.enabled:
            return
        path = f"{self.folder}/vr_{startup}.json"
        try:
            write_durable(path, json.dumps(entries).encode("utf-8"), atomic=True)
        except OSError as e:
            print(f"Recorder: {path} not saved ({e})")


class Recorder:
    """One capture process (pipe-rec.sh) and a reader thread feeding a queue of raw chunks."""

    def __init__(self, command, chunk_bytes=4096):
        self.command = command
        self.chunk_bytes = chunk_bytes
        self.queue = queue.Queue()
        self.proc = None
        self.thread = None

    def alive(self):
        return self.proc is not None and self.proc.poll() is None

    def ensure_running(self):
        """Start the capture if it is not running. True when it was (re)started."""
        if self.alive():
            return False
        self.start()
        return True

    def start(self):
        self.stop()
        # Own process group: pipe-rec.sh is a pipeline (arecord | sox), and terminating
        # only the shell would leave arecord holding the capture device
        self.proc = subprocess.Popen(self.command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                     bufsize=0, start_new_session=True)
        self.thread = threading.Thread(target=self._read, args=(self.proc,), daemon=True)
        self.thread.start()
        print(f"Recording: {self.command}")

    def _read(self, proc):
        try:
            while True:
                chunk = proc.stdout.read(self.chunk_bytes)
                if not chunk:
                    break
                self.queue.put(chunk)
        except Exception:
            print(traceback.format_exc())
        finally:
            print("Recording stopped")

    def get(self, timeout):
        """The next chunk; raises queue.Empty after timeout seconds."""
        return self.queue.get(timeout=timeout)

    def discard_pending(self):
        """Drop the chunks already captured, such as the RB's own voice. Returns the bytes dropped."""
        dropped = 0
        while True:
            try:
                dropped += len(self.queue.get_nowait())
            except queue.Empty:
                return dropped

    def stop(self):
        proc, self.proc = self.proc, None
        if proc is not None:
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                proc.wait()
        if self.thread is not None:
            self.thread.join(timeout=2)
            self.thread = None
        if proc is not None:
            proc.stdout.close()
        self.discard_pending()
