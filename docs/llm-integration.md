# LLM integration plan (rbvoice ↔ rb-llm)

Status: plan, not implemented. The LLM engine lives in `../rb-llm` (protocol `rb-llm/1`, see its `docs/protocol.md`).

## Goal

The LLM runs **next to** the keyword engine and never replaces it.

- When the pilot clearly said a known phrase, the internal engine answers, as today.
- Otherwise:
  1. a short beep tells the pilot the LLM is engaged;
  2. rbvoice waits for the LLM for at most `--llm-deadline` (default 30 s) **while it keeps listening**;
  3. the answer is spoken.
- The LLM request carries the current voice context: session variables, recent exchanges, and a whitelisted snapshot of EMS and situation data.

The endpoint is rb-llm's `POST /v1/ask`: question plus aircraft snapshot in, `answer.speak` out. rb-llm computes distances and bearings in code, and it reports numbers missing from the facts it was given as `warnings`. The intent-mapping design in rb-llm's `docs/integration-rbvoice.md` (`/v1/parse`) is a later step, and that doc gets updated to match this plan.

The active Vosk models (`vosk-model-it-0.22`, `-es-0.42`, `-de-0.21`) are full-vocabulary models. They ignore the grammar, so free questions reach the text. A small runtime-graph model would make the LLM path useless, because only grammar words can be recognized.

## Decisions

| Question | Decision |
|---|---|
| Waiting for the LLM | Keep listening. A newer utterance or a push-to-talk press cancels the pending answer |
| SET / DEL that the keywords did not match | Never sent to the LLM. `/v1/ask` can only answer, and a spoken reply could sound like the action was done. These keep today's behaviour |
| Follow-ups with no keyword (`from_context`) | Sent to the LLM only when rb-llm is available. Otherwise, as today, reuse `last_component` / `last_parameter` |
| Deployment | Support both: rb-llm on a second Pi 5, or co-located on the RB-08 Pi. The builder chooses with `--llm-url` |

## Phase 1: routing decision and score logging (rbvoice only) — done

1. `assistant.route_utterance()` returns `(reply, nlu)`. `handle_utterance()` is a wrapper that returns the reply, so every existing caller and test is unchanged.
2. **Rules** (`assistant.llm_candidate()`):
   - **Never the LLM:**
     - no wake word and no trigger (`route: "silent"`). 356 of 360 field utterances were radio or passenger talk.
     - the detected action is SET or DEL (`LLM_FORBIDDEN_ACTIONS`).
   - **LLM candidate:** any one of these is enough.
     - nothing matched (`didnotget`);
     - the match only reused the session (`from_context`);
     - the score is below `LLM_CONFIDENT`;
     - `LLM_LEFTOVER_MAX` or more words are left unexplained, except for `ARGUMENT_COMPONENTS` (airfields), whose leftover is the name being looked up.
   - **Internal:** everything else.

   The candidate flag is computed and logged whatever the mode. Phase 2 acts on it only with `--llm-mode ask` and a healthy rb-llm.
3. **The score alone does not mean "sure".** The matcher drops leading words until a keyword starts the text, and a prefix match scores the maximum 1.2. "computer che tempo fa domani" (the weather) matches the autopilot keyword "tempo" at 1.2. `leftover_words()` therefore counts the words that neither the action trigger nor a keyword of the matched parameter explains (difflib ratio ≥ `LEFTOVER_WORD_MIN`, 0.8). It counts them on the text before `detect_action`, because the action matcher always eats a word ("domani" here).
4. **Logged into the existing JSON structure.** The `role: "user"` objects in `vr_<startup>.json` get an `nlu` object. Nothing else in the file changes. `version` (`NLU_VERSION`) lets later weights be added without breaking readers:

   ```json
   {"role": "user", "content": "computer dimmi ci acca ti", "timestamp": "20261127101500",
    "nlu": {"version": 1,
            "aliases": "computer dimmi cht", "skip": "computer dimmi cht",
            "wake": {"word": "computer", "score": 1.0, "triggered": false},
            "action": {"value": "GET", "phrase": "dimmi", "score": 1.2},
            "match": {"component": "ems", "parameter": "cht", "score": 1.2,
                      "from_context": false, "leftover": []},
            "scores": {"ems": [1.2, "cht"], "situation": [0.9, "AHRSPitch"], "autopilot": [0.667, "destination"]},
            "runner_up": {"component": "situation", "parameter": "AHRSPitch", "score": 0.9},
            "route": "internal",
            "llm_candidate": false}}
   ```

   - `scores` holds the best match of every component that matched at all.
   - `runner_up` is the best match of another component, so a small margin shows an ambiguous phrase.
   - `route` is `silent`, `internal`, `didnotget` or `error` (a handler raised or replied nothing). Phase 3 adds `llm`.
5. **`voicetest.py --json <file>`** writes the same user objects for `--phrases`, Piper runs and `--wav` recordings. A `test` object is added with the source, the expected and routed values, `ok`, and the words dropped by a split. A `vrin_<ts>.wav` name gives the timestamp. voicetest points the handlers at a closed port, so `route` reads `error` there: only the routing fields count.
6. **Thresholds, provisional.** These come from the 61 Italian test phrases only. Retune them from the `nlu` logs of field recordings.
   - `LLM_CONFIDENT = 0.7`. The lowest test phrase is "visualizza acca esse i" at 0.75, tied with its runner-up.
   - `LLM_LEFTOVER_MAX = 2`. No test phrase outside radio, autopilot and airfields leaves any word over.
7. **Tests.** `tests/test_integration.py` checks that every `rbvoice-test.<lang>.txt` phrase routes `internal` and is never an LLM candidate. It also covers the candidate, SET, no-wake-word, trigger and follow-up cases and the `nlu` fields. `tests/test_unit.py` covers `leftover_words()`.

Findings to keep in mind:
- The action matcher reads some plain words as SET/DEL triggers ("computer ripeti", "computer ciao"), which keeps them away from the LLM.
- "computer come stanno i cilindri" stays internal (`ems/cht1`, one word left over), although the LLM might answer it better.

## Phase 2: client `rbllm_client.py` (only `requests`) — done

- **Health:** `RbLlmClient.start()` polls `GET /v1/health` every 30 s (`HEALTH_POLL_S`), and `available` is true for `ready` or `degraded`. rbvoice never waits for rb-llm. Once rb-llm answers, `/v1/info` is read once, and `supports_context` is set when it lists `rb-llm/1.1` or later.
- **Snapshot**, taken when the question is asked:
  - **RB-01 endpoints:** every endpoint of the whitelist is fetched with a 1.5 s timeout. One that fails is left out, and rb-llm answers `no_data` when nothing is left.
  - **Airfields:** the nearest `airfields.max` from `<rb-dir>/db.airfields.json`, and none without a GPS position.
  - **Filtering:** `filter_snapshot()` keeps only whitelisted fields, and caps `/radio` and `/getTraffic`.
- **Request:** `POST /v1/ask` with `protocol`, `request_id`, `session_id`, `lang`, the text (at most 500 characters), `aircraft_status` and `options.deadline_ms`. The deadline is clamped to the protocol's 200–30000 ms, and the HTTP timeout is the deadline + 0.3 s.
- **`context`** goes with every request. rb-llm folded the context into `rb-llm/1` instead of a separate `rb-llm/1.1` (`../rb-llm/docs/protocol.md`, changelog 2026-11-27). An rb-llm from before that change answers 400 to a request with `context`. The client then asks again without it, and stops sending it for the rest of the run. The context holds:
  - `wake_word` and `triggered`;
  - `session` (`last_component`, `last_parameter`), taken **before** the utterance was routed;
  - `keyword_guess` (action, component, parameter, score, `from_context`, `leftover`);
  - `history`: the last 6 turns, without the question itself;
  - `known.engine_rules`: the colour-arc rules over the EMS values. Rules that are not readings are dropped: `OFF`, the -9999999 sentinel, and zero values (a sensor not connected; a missing battery voltage would read `BATTERY RED 0`).
- **Response:** `ask()` never raises. It returns an `AskResult` with `answer` (the text to speak, or `None`) and `log`.

  | Response | `answer` | `log.reason` |
  |---|---|---|
  | `status: ok`, non-empty `answer.speak`, empty `ungrounded` | the text | — |
  | `ok` with a non-empty `ungrounded`, or the "numbers not found in aircraft status" warning of an older rb-llm | `None` | ungrounded numbers |
  | `error` with code `superseded` / `cancelled` | `None` (`status: superseded` / `cancelled`) | dropped by the client |
  | `refused`, `no_data`, `error`, or an empty answer | `None` | `status <status>` |
  | a `request_id` other than the one sent | `None` | answer for another request |
  | HTTP timeout | `None` (`status: timeout`) | |
  | connection refused, bad JSON | `None` (`status: unreachable`) | |

  rb-llm's "first answer was a refusal; retried once" warning does not block speaking. `log` also holds the timings, snapshot size, `answer.display`, `ungrounded`, `facts_used`, `engine`, the context and `cancelled`. It is stored as `llm` in the user object of `vr_<ts>.json`.
- **`cancel(request_id)`** calls `POST /v1/cancel`, and never raises.
- **Options:** `rbvoice.py --llm-url`, `--llm-mode off|ask` (default `off`), `--llm-deadline 30`, `--llm-whitelist` (default `<rb-dir>/rbvoice-llm-whitelist.json`). `rbvoice.sh` sets `LLMMODE=off`, `LLMURL` and `LLMDEADLINE`. With `ask` mode, `rbvoice.py` creates the client, starts the health thread, and answers through the worker (Phase 3).

### Snapshot whitelist (`rbvoice-llm-whitelist.json`) — done

The file is language-independent and sits next to the case files. `make install` copies it only if it is absent, and the OTA package picks it up with the other `rbvoice-*` files. A missing file means `DEFAULT_WHITELIST` in `rbllm_client.py`. A broken file raises at startup, because a builder who wrote one wants to know. The default holds exactly the fields rb-llm's `status.py` turns into facts, so it loses nothing the model uses today. Builders trim it to reduce the work per request.

```json
{
  "version": 1,
  "endpoints": {
    "/getSituation": ["GPSFixQuality", "GPSSatellites", "GPSLatitude", "...", "BaroTemperature"],
    "/getEMS": ["enginerpm", "oiltemperature", "...", "outsidetemperature"],
    "/radio": ["FrequencyActive", "FrequencyStandby", "LabelActive", "LabelStandby"],
    "/getTraffic": ["Tail", "Icao_addr", "Lat", "Lng", "Alt", "Speed", "Track", "OnGround", "Position_valid"]
  },
  "max_radios": 1,
  "max_traffic": 20,
  "airfields": {"max": 5, "fields": ["name", "icao_code", "gps_code", "local_code", "ident", "Lat", "Lon", "Ele", "freq"]}
}
```

- An endpoint left out is not fetched and not sent. `"airfields": {"max": 0}` sends no airfields.
- rb-llm itself reads at most 3 airfields and 5 traffic targets. `max_traffic` stays at 20 so that its traffic count is right.

`tests/test_rbllm_client.py` checks that:
- the file equals the default;
- every whitelisted field exists in `tests/fixtures/rb01.json` (`icao_code` excepted: the real db has it, the fixture does not);
- the filter, the health check and the context gate behave as described;
- every answer that must not be spoken returns `None`, and the timeout returns within the deadline.

The fake rb-llm is in `tests/conftest.py`.

## Phase 3: beep and continuous listening — done

The logic is in `rbllm_client.py`, so it can be tested without audio. `rbvoice.py` only wires it in.

- **`should_ask(nlu, client)`:** `nlu["llm_candidate"]` and rb-llm `available`. While rb-llm is not ready there is no beep: the pilot gets today's reply.
- **`fallback_reply(nlu, reply, config)`:** what the pilot hears when rb-llm gives no answer. It is today's reply when the keyword engine had one (a `from_context` or weak match), otherwise `answers.didnotget`. After a beep, the pilot never hears silence.
- **`LlmWorker`:** one question at a time in a background thread.
  - `submit()` cancels the pending one first. It copies the nlu, the session and the history, because the audio loop keeps changing them.
  - `cancel()` marks the job and calls `POST /v1/cancel` in the background. A job cancelled while its snapshot is taken is never sent.
  - `finished()` returns every job that ended. Only the jobs not cancelled are spoken.
- **`beep_pcm(rate)`:** 150 ms at 880 Hz with 10 ms fades, played through `pipe-play.sh` (`rbvoice.play_pcm`).

In the audio loop (`rbvoice.startVR`):
1. **Routing:** `session = dict(ctx.Context)` is taken, then `route_utterance()` runs.
2. **Cancel on a new utterance:** an utterance that is not `silent` cancels a pending question. Radio and passenger talk does not.
3. **Hand-off:** if `should_ask()`:
   - `submit()` the question, with `entry` = the user object in `history`;
   - set `nlu.route = "llm"`, and restore `last_component` / `last_parameter`, because the keyword guess was not trusted;
   - send `voiceEvent("THINKING", text, "", 1)`, beep, save the history, and restart recording at once.
4. **Delivery:** at every loop iteration with no utterance in progress (`waitingForSilence == 0`), finished jobs are logged into their user object as `llm`. The newest one not cancelled is then spoken: recording stops first, `THINKING 0` and `VOICE` events are sent, an assistant object with `"source": "llm"` or `"fallback"` is added, and the loop restarts.
5. **Cancel on push to talk:** a press (`control.triggered`) cancels a pending question.

**Display:** the RB-01 shows `THINKING` since 2026-11-27: the top bar `VOICE` slot reads `THINK` (`SPEAK` wins while the pilot talks, 35 s at most), and the Voice page lights a `THINKING` label and lists the question with `…` until its answer. `THINKING 0` or the next `VOICE` ends it, so a question cancelled by a new utterance without `THINKING 0` clears too (`roastbeef/web/RB-01/plates/js/bottom.js`, `services/servicevoice.js`, `plates/js/voice.js`).

**Tested:**
- `tests/test_rbllm_client.py` covers the worker: answer, fallback, cancel (rb-llm told, freed within 2 s), supersede, cancel before sending, copied inputs, and the beep.
- `tests/test_rbllm_contract.py` runs the client against the **real** rb-llm server and engine client, with rb-llm's slow fake llama-server, when `../rb-llm` is checked out next to rbvoice: a schema-valid ask with context, cancel closing the engine stream, supersede by session, and the deadline.
- **Not tested:** the audio loop itself (beep timing, speaking between utterances). It needs the device.

## Phase 4: rb-llm changes — done in rb-llm

Implemented from `../rb-llm/docs/rbvoice-ask-v1.1.md`, folded into `rb-llm/1`:
- `context`;
- `engine.*` facts;
- trimmed snapshots read as "not reported";
- `ungrounded`, `answer.display` and a speech-ready `answer.speak`;
- `POST /v1/cancel`, supersede by `session_id`, and cancel on a closed connection;
- the `superseded` / `cancelled` codes.

rb-llm's 116 tests pass and its examples validate.

## Phase 5: deployment, both topologies — tooling done, Pi measurement pending

| | Second Pi 5 | Co-located on the RB-08 Pi |
|---|---|---|
| `--llm-url` | `http://rb-llm.local:8091` | `http://127.0.0.1:8091` |
| Install | rb-llm's `make install` on that Pi; set `LLMMODE=ask` and `LLMURL` in `rbvoice.sh` | `make install-llm-colocated` (below) |
| Memory | independent | Vosk big model about 2.1 GB RSS, llama-server (Qwen3-1.7B Q4_K_M, 3 slots × 4096) 2.8–3.1 GB: about 5.2 GB before Piper and Stratux |
| CPU | independent | LLM decoding competes with Vosk: measure with `colocation_bench.py` |
| Cold start | rb-llm boots alone (~75 s prefill on x86) | same; rbvoice sends nothing until `/v1/health` says ready |

- rbvoice treats both the same way: only the URL and the health state matter.
- `make install-llm-colocated` runs rb-llm's `make install` from `RBLLM_DIR` (default `../rb-llm`, which needs `make llama model` first), then:
  - sets `THREADS=3` and `RBLLM_RB_URL=http://127.0.0.1` in `/etc/default/rb-llm`;
  - sets `LLMMODE=ask` and `LLMURL=http://127.0.0.1:8091` in the installed `rbvoice.sh`;
  - restarts all three services.
  
  `make install` copies `rbvoice.sh` again, so run `install-llm-colocated` after every `make install`. rbvoice's unit does not depend on rb-llm's.
- **`colocation_bench.py`** is the Pi measurement. Stop rbvoice and run it with the venv's python, the Vosk model and some `vrin_*.wav`. It recognizes the recordings alone, then while llama-server decodes back-to-back 256-token completions. It prints Vosk's real-time factor, the delay between the end of speech and the final result, the tokens/s llama-server kept, and both RSS values.

### First measurement (x86 dev box, not the Pi)

Intel i7-5557U: 2 cores with hyper-threading (4 logical CPUs), 7.8 GB. The Pi 5 has 4 real cores, so CPU contention here is worse than on the Pi; the memory figures carry over. 40 flight recordings (148 s of audio), Vosk `vosk-model-it-0.22`:

| | Vosk RTF | Final-result delay, median / max | llama-server tokens/s |
|---|---|---|---|
| Vosk alone | 0.32 | 314 / 842 ms | — |
| LLM decoding, 4 threads | 0.56 | 452 / 1265 ms | 14.9 → 4.8 |
| LLM decoding, 3 threads | 0.72–0.76 | 717–768 / 1852–1929 ms | 12.7–13.2 |

- Recognition kept up with real time in every case, but a pilot command can be finalized up to about 1 s later while an answer is being generated.
- With only 2 physical cores, 3 threads did not leave Vosk a free core. On the Pi 5, check whether `THREADS=3` keeps Vosk's delay near the "alone" row; if not, try 2.
- To do on the Pi: `colocation_bench.py` for `THREADS=3` and `4`, `free -m` with everything running, and the ask latency on real questions.

## Phase 6: tests — done

All run in CI without a model, a device or rb-llm:

| Plan item | Test |
|---|---|
| unknown question → LLM answer | `test_unsure_match_goes_to_llm`, `test_no_match_goes_to_llm`, `test_worker_answers` |
| timeout → `didnotget` within the deadline | `test_timeout`, `test_worker_falls_back` |
| rb-llm down or not ready → no beep, today's reply | `test_should_ask`, `test_unreachable`, `test_health` |
| SET/DEL never reach the LLM | `test_set_never_goes_to_llm` |
| no wake word → silence, no request | `test_without_wake_word_nothing_goes_to_llm` |
| `from_context` only when available | `test_follow_up_from_context_goes_to_llm`, `test_should_ask` |
| a newer utterance cancels; the stale answer is not spoken | `test_worker_cancel_tells_rb_llm`, `test_worker_newer_question_supersedes`, `test_worker_cancel_before_sending`, `test_answers_not_spoken` |
| the snapshot matches the whitelist | `test_filter_snapshot`, `test_whitelist_file_is_the_default`, `test_whitelisted_fields_exist` |
| real rb-llm server | `tests/test_rbllm_contract.py` (skipped when `../rb-llm` is absent) |
| field-log replay | `tests/test_nlu_report.py` |

No new spoken text was needed: the fallback is today's reply or `answers.didnotget`. The audio loop in `rbvoice.py` (beep timing, speaking between utterances) is checked only on the device.

## Phase 7: field test — replay tool done, flight pending

- **`nlu_report.py`** replays `vr_<ts>.json` logs through the current NLU and thresholds, one session per log, and prints silent / internal / candidate shares with the reason for each candidate. With `--llm-mode ask` logs it also summarizes the `llm` objects: spoken or not, why not, and latency (median, p90, max). Logs with the same file name in two folders are counted once.
- **Replay of all field logs so far** (`roastbeef/test-data/playback-*`: 28 logs with speech, 2,853 utterances):
  - silent (no wake word): 2,834 (99.3 %);
  - internal: 16, all "che ore sono" or engine temperatures, none sent to rb-llm;
  - candidates: 3 of the 19 addressed utterances, never radio traffic:
    - "computer" alone (no match);
    - "secondario mostra strumenti motore" (leftover "mostra strumenti"): an engine-page request. The action word "quanti" fuzzy-matches "strumenti" and deletes it, so even a display keyword "mostra strumenti motore" loses to `giri motore`. This is the display quirk in CLAUDE.md; rb-llm cannot switch pages, but it is better than reading the RPM;
    - "computer temperature vederci libri" (leftover "vederci libri"), probably a misheard "temperature cilindri": the fallback is the full engine reply.
- Next: fly with `--llm-mode ask`, then `python3 nlu_report.py rbvoice-cases.it.json /opt/stratux/www/playback/vr_*.json`.
  - Compare the latency with the 30 s cap, for both topologies (on the x86 dev box, ask took 4.6–17.6 s).
  - Tune `LLM_CONFIDENT`, `LLM_LEFTOVER_MAX` and the whitelist from the candidates it lists.
