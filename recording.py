"""Audio capture and durable files for rbvoice.py.

Recorder keeps one pipe-rec.sh running for the whole session. Restarting it after every
utterance lost the start of the next one: in the 2026-11-28 flight, 90 of 229 recordings
began mid-word, most within a second of the previous one.

write_durable() reaches the SD card before it returns. The Pi is switched off with the
master switch, and a recording only in the page cache is lost (vrin_20261128145603.wav
was left with 0 bytes).
"""
import os
import queue
import signal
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
