"""recording.py: durable writes and the persistent capture process, without audio hardware."""
import os
import queue
import sys
import time

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from recording import Recorder, write_durable  # noqa: E402


def test_write_durable_joins_chunks(tmp_path):
    path = tmp_path / "vrin_1.wav"
    write_durable(str(path), [b"RIFF", b"data"])
    assert path.read_bytes() == b"RIFFdata"


def test_write_durable_atomic_replaces_and_leaves_no_temp(tmp_path):
    path = tmp_path / "vr_1.json"
    path.write_bytes(b"[1, 2, 3]")
    write_durable(str(path), b"[1]", atomic=True)
    assert path.read_bytes() == b"[1]"
    assert os.listdir(tmp_path) == ["vr_1.json"]


def _first_chunk(recorder, timeout=5.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            return recorder.get(timeout=0.2)
        except queue.Empty:
            pass
    pytest.fail("no audio from the capture command")


def test_recorder_keeps_one_process_across_utterances():
    # Like pipe-rec.sh: a shell pipeline that streams until it is stopped
    recorder = Recorder(["bash", "-c", "exec yes rbvoice | cat"], chunk_bytes=64)
    try:
        assert recorder.ensure_running() is True
        pid = recorder.proc.pid
        assert _first_chunk(recorder)
        # A later utterance reuses the running capture
        assert recorder.ensure_running() is False
        assert recorder.proc.pid == pid
        time.sleep(0.1)
        assert recorder.discard_pending() > 0
        assert _first_chunk(recorder)
    finally:
        recorder.stop()


def test_recorder_stop_kills_the_whole_pipeline():
    recorder = Recorder(["bash", "-c", "exec yes rbvoice | cat"], chunk_bytes=64)
    recorder.start()
    _first_chunk(recorder)
    group = recorder.proc.pid
    recorder.stop()
    assert not recorder.alive()
    # No process of the group (yes, cat) is left holding the device
    deadline = time.time() + 2
    while time.time() < deadline:
        try:
            os.killpg(group, 0)
        except ProcessLookupError:
            break
        time.sleep(0.05)
    else:
        pytest.fail("capture pipeline still running after stop()")


def test_recorder_restarts_after_the_capture_ends():
    recorder = Recorder(["bash", "-c", "printf abc"], chunk_bytes=64)
    try:
        recorder.start()
        assert _first_chunk(recorder) == b"abc"
        recorder.proc.wait(timeout=2)
        assert not recorder.alive()
        assert recorder.ensure_running() is True
        assert _first_chunk(recorder) == b"abc"
    finally:
        recorder.stop()
