"""features.py, rbvoice.conf and its installation, and speech.py on its own (rb-platform RBP-001)."""
import os
import re
import subprocess
import time

import pytest

import features
from bridge import VOICE_RECOGNITION_KEY, VOICE_TRIGGER_KEY, VOICE_TTS_KEY, VOICE_WAKEWORD_KEY, VoiceControl
from conftest import ROOT
from features import NEW_INSTALLATION, read_switches
from recording import Recordings
from speech import Speech
from test_bridge import Posts

ALL_ON = (True, True, True)


def write(tmp_path, text):
    path = tmp_path / "rbvoice.conf"
    path.write_bytes(text if isinstance(text, bytes) else text.encode())
    return path


# Covers: RBP-001-50
def test_without_a_file_everything_is_on(tmp_path):
    assert read_switches(tmp_path / "missing") == ALL_ON
    # A line that is not there changes nothing either
    assert read_switches(write(tmp_path, "RECORDER=off\n")) == (True, True, False)


# Covers: RBP-001-40
def test_the_file_of_a_new_installation():
    assert read_switches(ROOT / "rbvoice.conf") == NEW_INSTALLATION == (True, False, False)


# Covers: RBP-001-10
@pytest.mark.parametrize("text", [
    b"\xef\xbb\xbfTTS=off\r\nVR=on\r\nRECORDER=off\r\n",      # Windows
    "tts = 'OFF'  # quiet\n  VR=\"On\"\n#RECORDER=on\nRECORDER=0\n",
])
def test_a_file_edited_by_hand(tmp_path, text):
    assert read_switches(write(tmp_path, text)) == (False, True, False)


def test_the_command_line_wins(tmp_path):
    path = write(tmp_path, "TTS=off\nVR=off\n")
    assert read_switches(path, tts="on", vr=None, recorder="off") == (True, False, False)


# Covers: RBP-001-40
@pytest.mark.parametrize("value", ["onn", "", "2"])
def test_a_typing_error_never_starts_a_recording(tmp_path, value, capsys):
    path = write(tmp_path, f"TTS={value}\nVR={value}\nRECORDER={value}\n")
    assert read_switches(path) == NEW_INSTALLATION
    assert "neither on nor off" in capsys.readouterr().out


def test_a_file_that_cannot_be_read(tmp_path):
    assert read_switches(tmp_path) == NEW_INSTALLATION  # a folder


def install_conf(tmp_path, old_script=False, conf=None):
    venv, rb = tmp_path / "venv", tmp_path / "rb"
    (venv / "bin").mkdir(parents=True)
    rb.mkdir()
    if old_script:
        (venv / "bin" / "rbvoice.sh").touch()
    if conf:
        (rb / "rbvoice.conf").write_text(conf)
    subprocess.run(["make", "install-conf", f"VENV_DIR={venv}", f"RB_DIR={rb}"], cwd=ROOT, check=True,
                   capture_output=True)
    return rb / "rbvoice.conf"


# Covers: RBP-001-40
def test_install_on_a_new_aircraft(tmp_path):
    assert read_switches(install_conf(tmp_path)) == NEW_INSTALLATION


# Covers: RBP-001-50
def test_install_on_an_aircraft_that_runs_rbvoice(tmp_path):
    assert read_switches(install_conf(tmp_path, old_script=True)) == ALL_ON


# Covers: RBP-001-50
def test_install_keeps_the_file(tmp_path):
    assert install_conf(tmp_path, old_script=True, conf="VR=off\n").read_text() == "VR=off\n"


def test_install_writes_the_file_before_the_script():
    makefile = (ROOT / "Makefile").read_text()
    assert re.search(r"^install: install-conf$", makefile, re.M)


def test_the_service_does_not_restart_when_all_is_off():
    unit = (ROOT / "rbvoice.service").read_text()
    assert f"RestartPreventExitStatus={features.EXIT_ALL_OFF}\n" in unit


# Covers: RBP-001-35
def test_bridge_state_is_repaired_and_a_press_released():
    posts = Posts()
    control = VoiceControl(True, bridge=posts, state={VOICE_RECOGNITION_KEY: False, VOICE_TTS_KEY: True})
    control.publish()
    assert posts.values == [{VOICE_TRIGGER_KEY: 0, VOICE_RECOGNITION_KEY: 0, VOICE_TTS_KEY: 1}]
    good = {VOICE_RECOGNITION_KEY: 0, VOICE_TTS_KEY: 1, VOICE_TRIGGER_KEY: 0, VOICE_WAKEWORD_KEY: 0}
    control.on_bridge(good)
    assert len(posts.values) == 1  # nothing to repair: no write, or two addons could write for ever
    control.on_bridge({**good, VOICE_TRIGGER_KEY: 1})
    assert posts.values[-1] == {VOICE_TRIGGER_KEY: 0}
    control.poll(False)
    assert not control.triggered
    control.set_state(VOICE_TTS_KEY, False)
    control.set_state(VOICE_TTS_KEY, False)
    assert posts.values[-1] == {VOICE_TTS_KEY: 0} and len(posts.values) == 3


@pytest.fixture
def talker(tmp_path, monkeypatch):
    """Speech with a Piper given as shell text, and a player that keeps what it plays."""
    def make(piper, player="cat >> played"):
        for name, text in (("piper", piper), ("pipe-play.sh", player)):
            (tmp_path / name).write_text(f"#!/bin/bash\n{text}\n")
            (tmp_path / name).chmod(0o755)
        s = Speech(str(tmp_path / "piper"), str(tmp_path / "piper"), "x", Recordings(str(tmp_path), False))
        s.FIRST_AUDIO_S = s.END_OF_SPEECH_S = 0.5
        made.append(s)
        return s
    made = []
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    monkeypatch.chdir(tmp_path)
    yield make
    for s in made:
        s.stop()


# Covers: RBP-001-60
def test_a_piper_that_hangs_is_given_up(talker):
    s = talker("exec sleep 60")
    started = time.monotonic()
    assert s.say("hello", "1") is False
    assert time.monotonic() - started < 5
    assert not s.alive()  # its audio cannot come out as a later sentence


# Covers: RBP-001-60
def test_after_a_playback_error_old_audio_is_not_played_later(talker, tmp_path):
    s = talker('while read -r line; do echo "$line"; sleep 0.1; echo "end of $line"; done', "exit 1")
    assert s.say("old alert", "1") is False
    (tmp_path / "pipe-play.sh").write_text("#!/bin/bash\ncat >> played\n")
    assert s.say("new alert", "2") is True
    assert (tmp_path / "played").read_text() == "new alert\nend of new alert\n"


# Covers: RBP-001-60
def test_a_sound_card_that_hangs_is_given_up(talker):
    s = talker("cat", "exec sleep 60")
    s.PLAY_MAX_S = 0.5
    started = time.monotonic()
    assert s.say("hello", "1") is False
    assert time.monotonic() - started < 5
