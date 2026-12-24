# Choose the voice functions

> **Draft for the RB-08 manuals. The three switches are built, and not tried on an RB-08 yet**
> (2026-12-24, see [modular-voice.md](modular-voice.md)). Check every line against the software
> before publishing.

> **WARNING: without voice recognition, alerts can talk over the radio.**
> With voice recognition on, RB-08 listens to the intercom and waits for a quiet moment before it
> speaks an alert. With voice recognition off it cannot hear, so it speaks at once, also while a
> controller or another pilot is talking. You can miss part of a call, or a clearance.

> **WARNING: with spoken alerts off, an alert can make no sound at all.**
> The RB-01 display stays silent for an alert that it expects RB-08 to speak. If you switch `TTS`
> off, also switch off `Alerts_Tts` in the RB-01 settings, or switch on "Alert Sounds with Voice".
> Then trigger a test alert on the ground and check that you hear it.

RB-08 has three functions. Switch each one on or off, as you need.

| Function | What it does | Needs |
|---|---|---|
| Spoken alerts (`TTS`) | Speaks the RB-01 alerts, and the replies to voice commands | Audio output |
| Voice recognition (`VR`) | Listens for your commands | Microphone or intercom input |
| Recorder (`RECORDER`) | Saves cockpit audio to files | Microphone or intercom input |

The switches are in the file `rbvoice.conf`, in the `rb` folder of the memory card. Write `on` or
`off`, then restart RB-08. An update does not change this file. All three
are on until you change them, **the recorder too: tell everyone on board that they are recorded**.

## Which combination?

| You want | TTS | VR | Recorder | Know this first |
|---|---|---|---|---|
| Only to hear the alerts | on | off | off | Alerts can talk over the radio |
| Alerts and voice commands | on | on | off | Alerts wait for a quiet moment |
| The same, with recordings | on | on | on | Tell everyone on board that they are recorded |
| Commands without a voice in the headset | off | on | off | **No alert is spoken.** Read the second warning above |

## Before the first flight with spoken alerts only

1. On the ground, engine off, tune a busy frequency or an ATIS.
2. Set the RB-08 volume so that you can still understand the radio while an alert is spoken.
3. Make sure you know how to silence RB-08 quickly: its volume, or its intercom input.
4. Trigger a test alert while the radio is talking, and listen to both.
5. Brief yourself: if an alert covers a call, ask for it again ("say again").

Do not rely on hearing an alert. The display remains the reference, and RB-08 is not certified.
