# Spoken alerts and external TTS (RB-01 → rbvoice)

Status:
- rbvoice side (option A): implemented in `alerts.py` and `rbvoice.py`, tests in `tests/test_alerts.py`.
- RB-01 side: built in `../roastbeef` on 2026-12-10 (`Alerts_Tts` switch, `Tts` on every alert and on `POST /alert`, the flight log `Tts` column). Not committed yet, waiting for owner review. `tests/test_alerts.py::test_rb01_payloads` holds alerts captured from that build.
- Flight test pending.

## Goal

rbvoice already owns the only Piper voice and the audio output on the Pi. Reuse them to speak text that the pilot did not ask for:

| Priority | Use case | Example |
|---|---|---|
| 1 | An engine rule from `rbvoice-aircraft-rules.json` goes yellow or red on the RB-01 | "Attenzione, temperatura olio in arco giallo, 110" |
| 2 | The RB-01 itself wants a sentence spoken (terrain, GPS, icing, …) | "Terreno, cabra" |
| 3 | Any other component on the network wants a sentence spoken | "Warning: Oil temperature in yellow arc" |

Constraints:
- Nothing may be spoken over the pilot or over a radio call. Nothing rbvoice says may be heard back as a command.
- The change must be small on both sides.
- No new venv package, no new open port.

## Architecture (option A)

```
 RB-01 producers ──┐
  ems.go rules     │                     /alerts WebSocket               rbvoice
  terrain, GPS …   ├──► alerts.pushEvent ─────────────────► AlertSpeaker ──► audio loop ──► Piper ──► speaker
 external service ─┘    (adds "Tts")      one JSON per new    (text, queue)   (when quiet)
   POST /alert                            alert
```

There is one entry point and one speaker:
- Every message to be spoken is an RB-01 alert. Internal producers raise it with `alerts.pushEvent`, external ones with `POST /alert`. It also gets the HMI balloon and a row in the flight log, so every spoken message can be traced after the flight.
- rbvoice follows the `/alerts` WebSocket and speaks.
- rbvoice opens no port, and no new access point exists.

Option B (`POST /tts` on rbvoice) was dropped. It adds a port and a way to the speaker that the RB-01 never logs, and use case 1 would still need A. See the last section.

## Contract: the `Tts` field

Every alert the RB-01 sends on `/alerts` carries `Tts`, a string:

| `Tts` | Meaning | rbvoice says |
|---|---|---|
| `""` | The RB-01 TTS switch is off, or the sender asked for silence | nothing |
| the `alertsMapping.json` `Text` of the alert's `Type`, in any language | The RB-01 default: switch on, nobody chose words | the case file sentence for the type, else for the engine rule in `Title`; nothing if the case file has neither |
| anything else | A sentence chosen by the sender | the text, as is |
| key absent | An RB-01 from before this field | as for the RB-01 default |

The last row keeps use case 1 working on RB-01 firmware that has not been updated.

The RB-01 mapping text is English only (`ALERT_DEFAULT_LANGUAGE`), while Piper speaks the case file's language. For that reason, rbvoice never reads the RB-01 default text aloud. It replaces it with a localized sentence, or it stays silent. **A type without a sentence is then announced by nobody:** the RB-01 display shows the balloon, and plays no sound while `voice_tts` says that rbvoice speaks. So every row of the mapping has one, and `test_every_alert_has_a_sentence` checks it. The exceptions are the generic engine rows (spoken from the `Title`) and the radar altimeter heights (sent with `Tts` empty).

Examples:

```json
{"Id":19064455,"Type":14,"Title":"OILAVG yellow 110","Active":true,"Tts":"Engine parameter in yellow range"}
```
→ "Attenzione, temperatura olio in arco giallo, 110"

```json
{"Id":19064456,"Type":14,"Title":"OILAVG yellow 110","Active":true,"Tts":""}
```
→ silent (switch off)

```json
{"Id":19064457,"Type":1,"Title":"Oil temp","Active":true,"Tts":"Warning: Oil temperature in yellow arc"}
```
→ spoken as is (use case 3)

## RB-01 requirements (`../roastbeef`)

1. **TTS switch.** A new setting `Alerts_Tts` (bool, default **on**) in `globalSettings`, saved like the other settings. It is shown as an ON/OFF switch on the RB-01 settings page next to the alert audio switch, and documented in its help page.
2. **`Tts` on every alert.** `Alert` gets `Tts string` **without** `omitempty`, so `""` always reaches the client. In `pushEvent`, for a new alert:
   - switch off: `Tts = ""`, whatever the producer or poster set;
   - switch on, producer or poster set `Tts`: kept as is;
   - switch on, `Tts` not set: the mapping row `Text` of `ALERT_DEFAULT_LANGUAGE` for the alert's `Type` (`""` if the mapping has no row).
3. **Pass-through on `POST /alert`.** `AlertRequest` gets an optional `Tts *string`:
   - absent: the RB-01 default applies (rule 2);
   - `""`: this alert is silent even with the switch on;
   - text: spoken as given, cut at `ALERT_TITLE_MAX_LEN` (128 runes) like `Title`.

   For a new alert the value is copied into `Alert.Tts`. An update (body with `Id`) ignores it.
4. **Stays an alert.** `Tts` goes out on `/alerts`, `/alerts/ws` and `/getAlerts`, and into the flight log `alerts` table. The flight log can then show what was spoken.
5. **Tests** in `main/alerts_test.go` / `main/alertsrest_test.go`:
   - the switch off blanks `Tts`;
   - the default fills in the mapping `Text`;
   - a posted `Tts` passes through, and a posted `""` stays `""`;
   - a long `Tts` is cut;
   - the JSON of an alert always has the `Tts` key.

The rule alert `Title` (`"%s %s %.0f"` in `main/ems.go`) is part of the contract. `tests/test_alerts.py::test_ems_title_format_matches` fails in rbvoice when it changes.

Optional, not required: a mapping row `EVENT_TYPE_VOICE_MESSAGE` (`Icon: info`, `Sound: ""`) for use case 3 messages that should be spoken but should not chime. Because types are defined by mapping rows, this needs no Go code. `alertsMapping.json` on a device is not overwritten by an update.

## rbvoice behaviour (implemented)

### Text (`alerts.alert_text`)

`Tts` is resolved as in the contract table. For the RB-01 default, rbvoice looks in the case file's `alert_speech` section, in this order:
1. `types[<mapping Id>]` (e.g. `EVENT_TYPE_TERRAIN_WARNING`). A rule with its own mapping row (`EVENT_TYPE_ICINGCARB_RED`) is spoken from here, not from the rule template.
2. When `Title` matches `^<RULE> (yellow|red) <value>$` and the rule is in the rules file: `rule_templates["<RULE>_<color>"]`, else `rule_templates[<color>]`. The template gets `{label}` = `rule_labels[<RULE>]` and `{value}`.

```json
"alert_speech": {
  "enabled": true,
  "max_age_s": 30,
  "quiet_s": 1.5,
  "rule_templates": {"yellow": "Attenzione, {label} in arco giallo, {value}",
                     "red": "Pericolo, {label} in arco rosso, {value}",
                     "UNDERVOLTAGE_red": "Pericolo, {label}"},
  "rule_labels": {"OILAVG": "temperatura olio", "CHTMAX": "temperatura cilindri"},
  "types": {"EVENT_TYPE_TERRAIN_WARNING": "Terreno, cabra"}
}
```

- The section exists in all five languages with the same keys.
- The text is spoken only, and is never added to the Vosk grammar.
- A malformed template is logged and the alert is silent. It never crashes the loop.
- `make install` does not overwrite case files on a device that already has them. Until `alert_speech` is copied there, rbvoice speaks only posted `Tts` sentences.

### When (`rbvoice.py`)

An alert is spoken only when all of these hold:
- no utterance is in progress (`waitingForSilence == 0`);
- no push-to-talk window is open (`control.triggered`);
- the microphone has been below `--threshold` for `quiet_s` (1.5 s).

The level is now measured on **every** chunk, also when voice is not listening (wake word off). A radio call or a passenger on the intercom therefore postpones the alert until they finish. Then rbvoice:
- calls `voiceEvent("VOICE", "", text)`;
- writes a history entry with `"source": "alert"` and the alert's `Id/Type/Title/Tts`;
- calls `speak()`, which writes `vrout_<ts>.wav`;
- calls `after_playback()`, which drops the captured audio, so the RB never hears itself.

The text never reaches the NLU.

### Queue (`alerts.AlertSpeaker`)

- Order: red, then yellow (from the rule colour, or the mapping `Icon` danger / warning), then the rest. Within a level, oldest first.
- One entry per alert `Id`, and at most 5 entries. When full, the oldest lowest-priority entry goes.
- An entry older than `max_age_s` (30 s, counted from reception) is dropped, so a backlog after a long radio exchange is not read out.
- Alerts are spoken before a pending rb-llm answer. A new utterance does not cancel them.
- The WebSocket reconnects every 2 s. `/alerts` sends nothing on connect, so old alerts are never spoken. An alert raised during a reconnect is lost to voice, but the HMI still has it.

### Switches

| Where | Effect |
|---|---|
| RB-01 `Alerts_Tts` | Pilot switch: off blanks `Tts`, rbvoice is silent |
| `POST /alert` with `"Tts": ""` | Silence for that one alert |
| case file `alert_speech.enabled` | false: rbvoice does not follow `/alerts` |
| `ALERTS=off` in `rbvoice.sh` (`--alerts off`) | Same, without editing the case file |

## Use case 3: how an external component speaks

```
POST http://<rb>/alert
Content-Type: application/json

{"Type": 1, "Title": "Oil temp", "Tts": "Warning: Oil temperature in yellow arc", "Active": true}
```

- `Type` must be a row of the RB-01 `alertsMapping.json`: `1` (info), `0` (warning), `3` (danger), or `EVENT_TYPE_VOICE_MESSAGE` once it exists. It sets the balloon icon, the chime and the priority in the rbvoice queue.
- The answer is `{"Id": n}`, as today. To close the alert later, send `{"Id": n, "Active": false}`.
- Write the text in the RB's voice language, because Piper has one voice. Keep it under 128 characters.

## Shared audio output

ALSA is set up for sharing (multiplexing), so the RB-01 `aplay` chime (`Audio_Enabled`) and rbvoice's `pipe-play.sh` can play at the same time. With `Audio_Enabled` on, the chime and the voice can overlap at the start of an alert. If that sounds bad in flight, add a short delay before speaking. It is not needed so far.

## Plan

| Step | Where | Status |
|---|---|---|
| `alerts.py`: contract, localized text, queue, `/alerts` follower | rbvoice | done |
| `rbvoice.py`: `deliver_alerts()`, quiet check on every chunk, `--alerts` | rbvoice | done |
| `alert_speech` in it / en / fr / es / de, `ALERTS` in `rbvoice.sh` | rbvoice | done |
| `tests/test_alerts.py`: text, queue, WebSocket, case files, roastbeef contract | rbvoice | done |
| `Alerts_Tts` switch, `Tts` on `Alert` and `POST /alert`, tests | roastbeef | built, uncommitted |
| Copy `alert_speech` into the device case files, flight test (red / yellow / radio overlap) | device | pending |
| Optional `EVENT_TYPE_VOICE_MESSAGE` mapping row | roastbeef | not added: owner to place it among the planned rows |

## Not planned: `POST /tts` on rbvoice

Build it only if a component appears that cannot reach the RB-01. If so:
- the server listens on 127.0.0.1;
- the body is `{text, priority}`;
- requests go into the same `AlertSpeaker` queue.

## Open points for the flight test

- **Overlap with roastbeef `docs/tech-debt/voice-alerts.md`** (plan, 2026-12-09). That plan:
  - adds recorded Piper voices per alert row, played by the display (`servicealerts.js`) and by the daemon `aplay`;
  - adds rows `EVENT_TYPE_<RULE>_<COLOR>` with texts such as "Oil temperature high".

  Two consequences:
  - **The pilot can hear an alert twice:** once as the recorded voice from the display, once from rbvoice on the intercom. With rbvoice installed, one of the two should stay silent for the same alert. This is the owner's call: for example, the display voice off when `Alerts_Tts` is on, or rbvoice skipping rows that have a recorded voice.
  - **rbvoice keeps working with the new rows.** Their default `Tts` is their mapping `Text`, so rbvoice still uses its localized rule sentence (from the `Title`) or a `types` entry. This needs `<rb-dir>/alertsMapping.json` on the device to be the file the daemon uses, which it is, because `/settings` is `/boot/firmware/rb`. rbvoice reads the mapping at startup, so after a mapping update it must be restarted.

- **Yellow alerts.** Decide whether they should be spoken at all, or only once per flight. The RB-01 already raises the same rule alert at most every 5 minutes (`EMS_RULE_ALERT_INTERVAL`).
- **`quiet_s` against the cockpit noise.** The postponement uses the same `--threshold` as speech detection, so a threshold set too low keeps alerts waiting until `max_age_s` drops them. The log shows each `too old, dropped`.
