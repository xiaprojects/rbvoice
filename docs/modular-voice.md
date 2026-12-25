# Spoken alerts, voice recognition and recording on separate switches

Status: **built** (code and automated tests), 2026-12-24. Not tried on a Pi yet. Requirement:
`rb-platform` `requirements/RBP-001-modular-voice.md`. The `roastbeef` side is
[below](#what-rb-01-does).

## The switches

`/boot/firmware/rb/rbvoice.conf` holds one line for each function. Restart after a change:
`sudo systemctl restart rbvoice`.

| Line | Argument | Default: new installation, no file, or no such line | Neither on nor off |
|---|---|---|---|
| `TTS=on` | `--tts on\|off` | on | on |
| `VR=on` | `--vr on\|off` | on | on |
| `RECORDER=on` | `--recorder on\|off` | on | off |

An argument wins over the file. Everything is on by default: all users have
these functions already (owner, 2026-12-24). `make install` and the DEB write the file when there is none.

| TTS | VR | Recorder | Microphone | Vosk | What it does |
|---|---|---|---|---|---|
| on | off | off | no | no | speaks alerts, at once |
| on | on | off | yes | yes | alerts and commands, no files |
| on | on | on | yes | yes | everything, as before the switches |
| on | off | on | yes | no | alerts wait for a quiet moment; cockpit recorder |
| off | on | any | yes | yes | commands work, the reply is only on the display |
| off | off | on | yes | no | cockpit recorder only |
| off | off | off | no | no | exits with status 3, and systemd does not start it again |

`make venv-tts` installs only what spoken alerts need: no `vosk`, no `text2num`, no speech model.

## Who owns what

| Module | Function |
|---|---|
| `features.py` | the switches |
| `speech.py` | Piper and playback |
| `alerts.py` | which alert is spoken, and in what order |
| `recording.py` | the capture process, and every file written |
| `rbvoice.py` `Recognition` | Vosk, the NLU and rb-llm, imported only when VR is on |
| `rbvoice.py` `startVR()` | starts what is on, and runs the loop |

## Decisions

1. **Without a microphone an alert is spoken at once**, red first, also over a radio call. Decided
   by the owner, 2026-12-24. With the recorder on there is a microphone, so alerts wait as before.
2. **Without recognition the silence cuts the recordings**, by the same `--threshold` and trailing
   silence. A file is closed after 60 s at most, so that a power cut loses little. Names are the
   same `vrin_<UTC>.wav`, because RB-Cloud accepts only those.
3. **The recorder switch covers the text too**: `vr_*.json` holds what was said.
4. **A typing error never starts a recording.** The recorder stays off, the others take their default.
5. **A fault stays in its function.** What fails at the start is reported and the rest goes on.
   Piper is started again when it dies. A Piper or a sound card that hangs, a silent microphone and
   a full disk no longer hold back the others. All functions share one process, so a crash
   inside Vosk, or running out of memory, still stops everything until systemd restarts it.

## What RB-01 does

Recorded in `roastbeef` as `docs/tech-debt/voice-ptt-availability.md` and `voice-off-alert-sound.md`.

rbvoice publishes two bridge keys, `voice_recognition` and `voice_tts`
([voice-control.md](voice-control.md#bridge-keys)). Built in `roastbeef` on 2026-12-24, branch
`rbp-001-voice-tech-debt`, not released:

- **Push to talk** on the voice page is red and does nothing with VR off, or without rbvoice (RBP-001-30).
- **Alert sounds:** the display plays the sound of an alert unless `voice_tts` is 1 (RB-HLR-ALR-350). So
  `voice_tts` is 0 also when the voice works but does not speak the alerts: `ALERTS=off`, or an
  `alert_speech` missing or not enabled in the case file.
- **Every alert needs a sentence here.** The display stays silent for an alert it expects rbvoice to
  speak, so a type without a sentence is announced by nobody. `test_every_alert_has_a_sentence` checks
  it against `tests/fixtures/alertsMapping.json`.

With an RB-01 from before this, and TTS off, the pilot must switch off `Alerts_Tts`, or switch on
"Alert Sounds with Voice", on the RB-01.

## Still open

- A crash: `voice_tts` stays 1, and the RB-01 keeps its alerts silent until rbvoice is back. It needs
  a heartbeat, a counter that changes. Not built, by the owner's choice of 2026-12-24.
- On a Pi: one alert spoken without a USB microphone, memory and start time with TTS only.
- An update keeps `rbvoice.sh`, the case files and the rules of the unit, so new sentences and rules
  do not arrive with it: copy them from `/opt/addons/rbvoice/defaults/`. An older OTA package replaced
  them. It still replaces `pipe-rec.sh` and `pipe-play.sh`, which PipeWire users swap by hand.
- RB-08 pilot manual: [choose-voice-functions.md](choose-voice-functions.md), and chapter 7.1, which
  says that recording is always on.
- Later: change the switches from the RB-01 settings.
- From the 2026-12-12 flight: stdout is buffered, so journal lines share one time
  (`PYTHONUNBUFFERED=1` in the unit). An outside-temperature probe glitch of a few seconds is spoken as "engine data
  lost", and 13 probe alerts were spoken in a row: more people will hear this with TTS only.
