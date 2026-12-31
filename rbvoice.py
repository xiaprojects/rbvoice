#!/usr/bin/env python3
import argparse
import json
import os
import sys
from types import SimpleNamespace
import queue
import threading
import time
import requests
import math
from datetime import datetime
from bridge import BridgeFloat, VoiceControl, VOICE_RECOGNITION_KEY, VOICE_TTS_KEY, VOICE_WAKEWORD_KEY, flag
from alerts import AlertSpeaker, load_mapping, load_rule_names
from features import CONF_NAME, EXIT_ALL_OFF, read_switches
from recording import Recorder, Recordings
from speech import SAMPLE_RATE_PLAY, Speech
import traceback
from array import array

def extractCommandsFromAirfieldsOnline(config, commands):
    comp_cfg = config['components']['airfields']
    base_url = config['base_url']
    path = comp_cfg['endpoints']['find']['path']
    url = f"{base_url}/{path}"
    resp = requests.get(url, timeout=60.0)
    resp.raise_for_status()
    data = resp.json()
    for v in data:
        for vv in v["name"].split(" "):
            commands.append(vv)
    return commands

# Vosk looks grammar words up in the model vocabulary as they are, and the vocabulary is lowercase:
# "Foligno" would be dropped ("Ignoring word missing in vocabulary"), "foligno" is kept
def extractCommandsFromAirfieldsOffline(filename, commands):
    with open(filename, 'r') as f:
        data = json.load(f)
        for v in data:
            for vv in v["name"].split(" "):
                commands.append(vv.lower())
        return commands

def extractCommandsFromFrequenciesOffline(filename, commands):
    # Named frequencies ("Perugia Approach"), absent on older RB images
    if not os.path.isfile(filename):
        return commands
    with open(filename, 'r') as f:
        data = json.load(f)
        for v in data.get("global", {}).values():
            for vv in v.get("name", "").split(" "):
                commands.append(vv.lower())
        return commands



def extractCommandsFromConfig(CONFIG, commands):
    """
    Extracts all strings from specified paths in the config dict.
    Returns a set of unique strings.
    """
    
    # answers: values
    #if 'answers' in CONFIG:
    #    for v in CONFIG['answers'].values():
    #        if isinstance(v, str):
    #            commands.append(v)
    
    # wake_words: list elements
    if 'wake_words' in CONFIG:
        for item in CONFIG['wake_words']:
            if isinstance(item, str):
                commands.append(item)
    
    # skip_words: list elements
    if 'skip_words' in CONFIG:
        for item in CONFIG['skip_words']:
            if isinstance(item, str):
                commands.append(item)
    
    # actions.GET, .SET, .DEL: list elements
    if 'actions' in CONFIG:
        for act in ['GET', 'SET', 'DEL']:
            if act in CONFIG['actions']:
                for item in CONFIG['actions'][act]:
                    if isinstance(item, str):
                        commands.append(item)
    
    # aliases: keys, the words Vosk writes for a term outside its vocabulary ("vario metro")
    if 'aliases' in CONFIG:
        for k in CONFIG['aliases'].keys():
            if isinstance(k, str):
                commands.append(k)

    from assistant import SPELLING_ALPHABET
    # ICAO spelling alphabet, for airfield codes ("lima india romeo zulu")
    commands.extend(SPELLING_ALPHABET.keys())

    # components.*.keywords: all keys (user phrases)
    if 'components' in CONFIG:
        for comp_name, comp_data in CONFIG['components'].items():
            if isinstance(comp_data, dict) and 'keywords' in comp_data:
                kw = comp_data['keywords']
                if isinstance(kw, dict):
                    for k in kw.keys():
                        if isinstance(k, str):
                            commands.append(k)
            # The verbs that set the radio, and the words about its state ("impostata")
            if isinstance(comp_data, dict):
                for key in ('order_words', 'state_words'):
                    commands.extend(w for w in comp_data.get(key, []) if isinstance(w, str))

    return commands


def buildGrammar(CONFIG, rbdir="/boot/firmware/rb"):
    """The Vosk grammar as a JSON list: case-file phrases, airfield and frequency names."""
    commands = extractCommandsFromConfig(CONFIG, [])
    airfields = os.path.join(rbdir, "db.airfields.json")
    if os.path.isfile(airfields):
        commands = extractCommandsFromAirfieldsOffline(airfields, commands)
    commands = extractCommandsFromFrequenciesOffline(os.path.join(rbdir, "db.frequencies.json"), commands)
    # Vosk does not decode \u escapes: an escaped "velocità" would be dropped as missing from the vocabulary
    return json.dumps(commands, ensure_ascii=False)


def rms16le(pcm_bytes: bytes) -> float:
  a = array('h')
  a.frombytes(pcm_bytes)
  n = len(a)
  if n == 0:
    return 0.0
  s = 0.0
  for v in a:
    s += float(v) * float(v)
  return math.sqrt(s / n)

voice_event_queue = queue.Queue(maxsize=100)
voice_event_worker_started = False

def _voice_event_worker():
    while True:
        item = voice_event_queue.get()
        if item is None:
            break

        event, input_text, output_text, state, config, ctx = item
        try:
            comp_cfg = config['components']['display']
            base_url = config['base_url'].rstrip('/')
            path = comp_cfg['endpoints']['display']['path']
            url = f"{base_url}/{path}"

            requests.put(
                url,
                json={
                    "source": "voice",
                    "target": ctx.Context["last_target"],
                    "key": event,
                    "in": input_text,
                    "out": output_text,
                    "status": state,
                },
                timeout=10.0
            )
        except Exception:
            print(traceback.format_exc())
        finally:
            voice_event_queue.task_done()

def start_voice_event_worker():
    global voice_event_worker_started
    if not voice_event_worker_started:
        t = threading.Thread(target=_voice_event_worker, daemon=True)
        t.start()
        voice_event_worker_started = True

def voiceEvent(event: str, input: str, output: str, state: int, config, ctx):
    try:
        voice_event_queue.put_nowait((event, input, output, state, config, ctx))
    except queue.Full:
        pass

class Recognition:
    """Vosk and the NLU. Imported only here: spoken alerts and the recorder work without
    vosk and text2num installed (RBP-001-20)."""

    def __init__(self, args, config, rate):
        from vosk import Model, KaldiRecognizer, SetLogLevel
        import assistant
        import rbllm_client
        self.assistant = assistant
        self.rbllm = rbllm_client
        if not args.model:
            raise ValueError("--model is missing")
        print("Vosk starting...")
        model = Model(args.model)
        print("Recognizer starting...")
        SetLogLevel(-1)
        grammar = buildGrammar(config, args.rb_dir)
        print(grammar)
        self.rec = KaldiRecognizer(model, rate, grammar)

        # rb-llm is optional: rbvoice never waits for it, a background thread follows its health
        self.llm = None
        self.llm_worker = None
        if args.llm_mode != 'off' and args.llm_url:
            whitelist = rbllm_client.load_whitelist(
                args.llm_whitelist or os.path.join(args.rb_dir, "rbvoice-llm-whitelist.json"))
            self.llm = rbllm_client.RbLlmClient(args.llm_url, config["language"], args.server, args.rb_dir,
                                                args.llm_deadline, whitelist, config["rules_path"])
            self.llm.start()
            self.llm_worker = rbllm_client.LlmWorker(self.llm)
            print(f"rb-llm {args.llm_mode} mode at {args.llm_url}, deadline {self.llm.deadline_ms} ms")


def startVR() -> int:
    """Runs the functions that are switched on (features.py). Returns the exit status."""
    parser = argparse.ArgumentParser()
    parser.add_argument('--server',  required=True, help='Url server')
    parser.add_argument('--cases',  required=True, help='Language Cases')
    parser.add_argument('--rec', required=True, help='Write Wav recordings here')
    parser.add_argument('--dev', default='', help='Capture device, for voice recognition and the recorder')
    parser.add_argument('--out', default='default', help='Playback device')
    parser.add_argument('--model', default='', help='Path to Vosk model, for voice recognition')
    parser.add_argument('--piper-model', default='', help='Path to Piper .onnx model, for speech')
    parser.add_argument('--piper-json', default='', help='Path to Piper .onnx.json config, for speech')
    parser.add_argument('--threshold', type=int, default=150, help='RMS threshold for speech detection')
    parser.add_argument('--trigger-window', type=float, default=8.0,
                        help='Seconds to start speaking after a trigger (push to talk)')
    parser.add_argument('--rb-dir', default='/boot/firmware/rb',
                        help='Folder with aircraft rules, db.airfields.json, db.frequencies.json and noise.prof')
    parser.add_argument('--llm-url', default='',
                        help='rb-llm address, such as http://rb-llm.local:8091 or http://127.0.0.1:8091 (empty: no LLM)')
    parser.add_argument('--llm-mode', choices=['off', 'ask'], default='off',
                        help='ask: what the keywords are not sure about goes to rb-llm /v1/ask')
    parser.add_argument('--llm-deadline', type=float, default=30.0,
                        help='Seconds to wait for an rb-llm answer (at most 30)')
    parser.add_argument('--llm-whitelist', default=None,
                        help='RB-01 values rb-llm may see (default <rb-dir>/rbvoice-llm-whitelist.json)')
    parser.add_argument('--alerts', choices=['on', 'off'], default='on',
                        help='on: speak the RB-01 alerts of /alerts (docs/tts-integration.md)')
    for name, what in (("tts", "speak alerts and replies"), ("vr", "voice recognition"),
                       ("recorder", "keep cockpit audio in files")):
        parser.add_argument(f'--{name}', choices=['on', 'off'], default=None,
                            help=f'{what} (default: {CONF_NAME} in --rb-dir, else on)')
    args = parser.parse_args()

    DEV = args.dev
    DEVOUT = args.out
    SAMPLE_RATE_RECORDING = 16000
    # No real improvements
    #SAMPLE_RATE_RECORDING = 22500
    RBDIR = args.rb_dir
    TRAILLEN = 50
    THRESHOLD = args.threshold
    # After the RB speaks, audio this much later is dropped too (playback latency, Bluetooth)
    ECHO_GUARD_S = 0.3
    # Without recognition a recording ends with the silence, or here: a power cut loses at most this much
    RECORDING_MAX_BYTES = 60 * SAMPLE_RATE_RECORDING * 2

    with open(args.cases, 'r') as f:
        CONFIG = json.load(f)
    CONFIG["base_url"] = args.server
    CONFIG["rules_path"] = os.path.join(args.rb_dir, "rbvoice-aircraft-rules.json")

    switches = read_switches(os.path.join(args.rb_dir, CONF_NAME), tts=args.tts, vr=args.vr, recorder=args.recorder)
    print("Switches: " + " ".join(f"{k.upper()}={'on' if v else 'off'}" for k, v in switches._asdict().items()))
    recordings = Recordings(args.rec, switches.recorder)

    # Each function starts on its own: one that fails is reported, and the others go on (RBP-001-60)
    speech = None
    speech_works = False
    if switches.tts:
        print("Piper starting...")
        speech = Speech(args.piper_model, args.piper_json, DEVOUT, recordings)
        try:
            speech.start()
            speech_works = True
        except Exception:
            print(traceback.format_exc())
            print("SPEECH NOT AVAILABLE: no alert is spoken")

    recognition = None
    if switches.vr:
        try:
            recognition = Recognition(args, CONFIG, SAMPLE_RATE_RECORDING)
        except Exception:
            print(traceback.format_exc())
            print("VOICE RECOGNITION NOT AVAILABLE")
    rec = recognition.rec if recognition else None
    llm = recognition.llm if recognition else None
    llm_worker = recognition.llm_worker if recognition else None
    ctx = recognition.assistant.SessionContext() if recognition else SimpleNamespace(Context={"last_target": ""})

    # With alerts switched off, or no alert_speech in the case file, a working voice still does not speak them
    alert_speech = CONFIG.get("alert_speech") or {}
    speaks_alerts = args.alerts == 'on' and bool(alert_speech) and alert_speech.get("enabled", True)

    # The bridge tells the RB-01 what works: recognition for push to talk, speech for its own alert sounds
    bridge = BridgeFloat(CONFIG["base_url"], lambda data: control.on_bridge(data))
    control = VoiceControl(CONFIG.get("wake_word_enabled", True), args.trigger_window, bridge,
                           {VOICE_RECOGNITION_KEY: recognition is not None, VOICE_TTS_KEY: speech_works and speaks_alerts})
    if not (speech_works or recognition or switches.recorder):
        control.publish()
        if any(switches):
            print("Nothing that is switched on could start")
            return 1
        try:
            # A wake word left on by the run before would still read as listening
            if flag(bridge.get().get(VOICE_WAKEWORD_KEY)):
                bridge.post_now({VOICE_WAKEWORD_KEY: 0})
        except Exception as e:
            print(f"Bridge: {e}")
        print(f"TTS, VR and RECORDER are all off in {CONF_NAME}: nothing to do")
        return EXIT_ALL_OFF

    start_voice_event_worker()
    history = []
    beep = recognition.rbllm.beep_pcm(SAMPLE_RATE_PLAY) if recognition else b""

    def speak(text, timestamp):
        """Speak when speech is on. A failure is published, and speech is tried again next time."""
        if speech is not None:
            spoken = speech.say(text, timestamp)
            control.set_state(VOICE_TTS_KEY, spoken and speaks_alerts)

    startupTime = datetime.now().strftime('%Y%m%d%H%M%S')
    welcomePhrase = CONFIG["answers"]["startup"]
    print(welcomePhrase)
    speak(welcomePhrase, startupTime)

    # Initialization complete: publish the wake word default on the RB-01 bridge, then follow it.
    # The RB-01 can switch the wake word off and on, and trigger listening (push to talk).
    control.publish()
    bridge.start()
    if recognition and not control.wake_word_enabled:
        print("Wake word disabled: listening only after a trigger")

    # Spoken alerts: the RB-01 /alerts WebSocket, spoken when nobody is talking (docs/tts-integration.md)
    alert_speaker = None
    if speech is not None and args.alerts == 'on' and alert_speech.get("enabled", True):
        alert_speaker = AlertSpeaker(CONFIG["base_url"], alert_speech, load_rule_names(CONFIG["rules_path"]),
                                     load_mapping(RBDIR, CONFIG["base_url"]))
        alert_speaker.start()
    # Last time the microphone heard voice, listening or not: alerts wait for it to stop
    last_loud = 0.0

    def save_history():
        recordings.history(startupTime, history)

    # One capture process for the whole session: restarting it per utterance lost the
    # start of the next one
    microphone = recognition is not None or switches.recorder
    recorder = Recorder(['pipe-rec.sh', DEV, f"{SAMPLE_RATE_RECORDING}", os.path.join(RBDIR, "noise.prof")])

    def after_playback():
        """Drop what was captured while the RB spoke, so it does not hear itself."""
        if not microphone:
            return
        time.sleep(ECHO_GUARD_S)
        recorder.discard_pending()

    def deliver_llm_answers() -> bool:
        """Log every rb-llm question that ended, and speak the one still wanted (the audio
        captured meanwhile is dropped, so the RB does not hear itself). True when something was spoken."""
        jobs = llm_worker.finished() if llm_worker else []
        if not jobs:
            return False
        for job in jobs:
            if job.entry is not None:
                job.entry["llm"] = job.result.log
        wanted = [job for job in jobs if not job.cancelled]
        if not wanted:
            save_history()
            return False
        job = wanted[-1]
        reply = job.reply
        voiceEvent("THINKING", job.text, "", 0, CONFIG, ctx)
        voiceEvent("VOICE", job.text, reply, 0, CONFIG, ctx)
        timestamp = datetime.now().strftime('%Y%m%d%H%M%S')
        history.append({"role": "assistant", "content": reply, "timestamp": timestamp,
                        "source": "llm" if job.result.answer else "fallback"})
        save_history()
        speak(reply, timestamp)
        after_playback()
        return True

    def deliver_alerts() -> bool:
        """Speak the most urgent queued alert, then drop the audio captured meanwhile. True when spoken."""
        item = alert_speaker.next() if alert_speaker is not None else None
        if item is None:
            return False
        print(f"Alert: {item.text}")
        voiceEvent("VOICE", "", item.text, 0, CONFIG, ctx)
        timestamp = datetime.now().strftime('%Y%m%d%H%M%S')
        history.append({"role": "assistant", "content": item.text, "timestamp": timestamp, "source": "alert",
                        "alert": {k: item.alert.get(k) for k in ("Id", "Type", "Title", "Tts") if k in item.alert}})
        save_history()
        speak(item.text, timestamp)
        after_playback()
        return True

    def quiet_for_alert() -> bool:
        """No utterance in progress, no push-to-talk window open, and no voice on the microphone
        (radio calls and passengers included) for alert_speaker.quiet_s."""
        return (alert_speaker is not None and alert_speaker.pending > 0 and not control.triggered
                and time.monotonic() - last_loud >= alert_speaker.quiet_s)

    def speaking_event(status):
        # The RB-01 shows it as "listening to a command": the recorder alone is not
        if rec is not None:
            voiceEvent("SPEAKING", "", "", status, CONFIG, ctx)

    def save_input(pcm):
        timestamp = datetime.now().strftime('%Y%m%d%H%M%S')
        recordings.wav("vrin", timestamp, pcm, SAMPLE_RATE_RECORDING)
        return timestamp

    try:
        if not microphone:
            # Nothing can be heard, so an alert is spoken at once, red first (RBP-001-70)
            print("No microphone in use: alerts are spoken at once, also over the radio")
            while True:
                if not deliver_alerts():
                    time.sleep(0.1)
        while True:
            if rec is not None:
                rec.Reset()
            try:
                recorder.ensure_running()
            except OSError as e:
                # Alerts are still spoken: the loop below ends after a second and tries again
                print(f"Microphone not started: {e}")
            print("Listening... speak now")

            wavInput = b''
            lastSample = None

            waitingForSilence = 0
            

            while True:
                try:
                    # An alert first, and only when nobody is talking (pilot, radio, passengers)
                    if waitingForSilence == 0 and quiet_for_alert() and deliver_alerts():
                        break
                    # An rb-llm answer is spoken between utterances, never over the pilot
                    if waitingForSilence == 0 and deliver_llm_answers():
                        break
                    data = recorder.get(timeout=1.0)
                    # Measured even when not listening: alerts must not talk over the radio
                    level = rms16le(data)
                    if level > THRESHOLD:
                        last_loud = time.monotonic()
                    # Without the wake word, audio is heard only in a trigger window
                    # (an utterance already started is heard to its end)
                    # The recorder alone keeps everything
                    listening = control.poll(waitingForSilence > 0) or rec is None
                    # Push to talk drops a pending rb-llm answer: the pilot moved on
                    if control.triggered and llm_worker is not None and llm_worker.pending:
                        llm_worker.cancel()
                        voiceEvent("THINKING", "", "", 0, CONFIG, ctx)
                    if not listening and waitingForSilence == 0:
                        lastSample = data
                        continue
                    
                    if(level > THRESHOLD):
                        print(f"RMS={level:4.0f} SPEAKING: {waitingForSilence}")
                        if(waitingForSilence==0):
                            if(lastSample!=None):
                                wavInput += lastSample
                                if rec is not None:
                                    rec.AcceptWaveform(lastSample)
                                lastSample = None
                            speaking_event(1)
                        waitingForSilence = TRAILLEN
                        wavInput += data
                    else:
                        if(waitingForSilence>0):
                            print(f"RMS={level:4.0f} NO-SPEAK: {waitingForSilence}")
                            wavInput += data
                            waitingForSilence = waitingForSilence - 1
                        if(waitingForSilence == 1):
                            speaking_event(0)
                            waitingForSilence = 0
    
                    lastSample = data

                    if rec is None:
                        # Recorder without recognition: the silence cuts the files
                        if wavInput and (waitingForSilence == 0 or len(wavInput) >= RECORDING_MAX_BYTES):
                            save_input(wavInput)
                            wavInput = b''
                            # Already in the file just written
                            lastSample = None
                    elif waitingForSilence>0 and rec.AcceptWaveform(data):
                        result = json.loads(rec.Result())
                        text = result.get('text', '').strip()
                        if text:
                            print(f'Recognized: {text}')
                            rec.Reset()

                            timestamp = save_input(wavInput)
                            wavInput = b''
                            waitingForSilence = 0
                            speaking_event(0)

                            # Use Piper HTTP server for TTS (raw output)
                            history.append({"role": "user", "content": text,"timestamp":timestamp})
                            # After a trigger the pilot need not say a wake word
                            triggered = control.triggered
                            control.end_trigger()
                            session = dict(ctx.Context)
                            reply, nlu = recognition.assistant.route_utterance(text, ctx, CONFIG, require_wake_word=not triggered)
                            # Every matcher score, logged with the utterance (docs/llm-integration.md)
                            history[-1]["nlu"] = nlu
                            print(f"NLU {nlu['route']} llm_candidate={nlu['llm_candidate']} {nlu['match']}")
                            # A new utterance for the RB drops a pending rb-llm answer (radio talk does not)
                            if nlu["route"] != "silent" and llm_worker is not None and llm_worker.pending:
                                llm_worker.cancel()
                            if recognition.rbllm.should_ask(nlu, llm):
                                # Not sure: rb-llm answers. Beep, keep listening, speak the answer when it comes
                                llm_worker.submit(text, nlu, session, history, recognition.rbllm.fallback_reply(nlu, reply, CONFIG),
                                                  entry=history[-1])
                                nlu["route"] = "llm"
                                # The keyword guess was not trusted: follow-ups keep the previous topic
                                ctx.Context["last_component"] = session.get("last_component", "")
                                ctx.Context["last_parameter"] = session.get("last_parameter", "")
                                print(f'rb-llm asked: {text}')
                                voiceEvent("THINKING", text, "", 1, CONFIG, ctx)
                                if speech is not None:
                                    speech.play(beep)
                                after_playback()
                                save_history()
                                break
                            print(f'Reply: {reply}')
                            if(reply and reply != ""):
                                voiceEvent("VOICE",text,reply,0, CONFIG,ctx)
                                timestamp = datetime.now().strftime('%Y%m%d%H%M%S')
                                history.append({"role": "assistant", "content": reply,"timestamp":timestamp})                                
                                speak(reply, timestamp)
                                after_playback()
                            else:
                                voiceEvent("VOICE",text,"",0, CONFIG,ctx)
                            save_history()
                            break

                        else:
                            print(f'No text')
                            wavInput = b''
                            waitingForSilence = 0
                            speaking_event(0)
                    #else:
                    #    print("Partial:", rec.PartialResult())
                except queue.Empty:
                    # Brief sleep/yield if empty
                    time.sleep(0.001)
                    # The microphone delivers all the time: a second without audio is a fault. An
                    # utterance or a trigger window left open would hold back every alert
                    if waitingForSilence > 0:
                        print("Microphone silent: utterance closed")
                        if rec is None:
                            save_input(wavInput)
                            wavInput = b''
                        waitingForSilence = 0
                        speaking_event(0)
                    control.poll(False)
                    if not recorder.alive():
                        print("Recording ended, restarting...")
                        break
                except Exception as e:
                    print(traceback.format_exc())
                    # Start from a clean capture
                    recorder.stop()
                    break
    except KeyboardInterrupt:
        print("\nInterrupted")
    except Exception as e:
        print(traceback.format_exc())        
    finally:
        if bridge is not None:
            bridge.stop()
        if alert_speaker is not None:
            alert_speaker.stop()
        recorder.stop()
        if speech is not None:
            speech.stop()
    return 1


def main():
    sys.exit(startVR())

if __name__ == "__main__":
    main()
