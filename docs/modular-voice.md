# Spoken alerts, voice recognition and recording on separate switches

Status: **built** (code and automated tests), 2026-12-24. Not tried on a Pi yet. Requirement:
`rb-platform` `requirements/RBP-001-modular-voice.md`. RBP-001-30 also needs a change in
`roastbeef`, see [below](#what-rb-01-has-to-do).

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

## What RB-01 has to do

Recorded in `roastbeef` as `docs/tech-debt/voice-ptt-availability.md` and `voice-off-alert-sound.md`.

rbvoice publishes two bridge keys, `voice_recognition` and `voice_tts`
([voice-control.md](voice-control.md#bridge-keys)). Until `roastbeef` reads them:

- **Push to talk:** the voice page still shows the button with VR off. A press is released at once,
  so it does not stay on LISTENING, but it is still offered. RBP-001-30 is met only when the page
  hides it.
- **Safety, needs a decision: with TTS off an alert can be silent.** The RB-01 display does not
  play the sound of an alert that carries a text to speak, because it expects rbvoice to speak it
  (RB-HLR-ALR-350). It does so also when TTS is off here, or when speech has failed. The display
  could play the sound unless `voice_tts` is 1. Until then the pilot must switch off
  `Alerts_Tts`, or switch on "Alert Sounds with Voice", on the RB-01.

## Still open

- On a Pi: one alert spoken without a USB microphone, memory and start time with TTS only.
- An update keeps `rbvoice.sh`, the case files and the rules of the unit, so new sentences and rules
  do not arrive with it: they wait in `/opt/addons/rbvoice/defaults/`. An older OTA package replaced
  them. It still replaces `pipe-rec.sh` and `pipe-play.sh`, which PipeWire users swap by hand.
- RB-08 pilot manual: [choose-voice-functions.md](choose-voice-functions.md), and chapter 7.1, which
  says that recording is always on.
- Later: change the switches from the RB-01 settings.
- From the 2026-12-12 flight: stdout is buffered, so journal lines share one time
  (`PYTHONUNBUFFERED=1` in the unit). An outside-temperature probe glitch of a few seconds is spoken as "engine data
  lost", and 13 probe alerts were spoken in a row: more people will hear this with TTS only.
