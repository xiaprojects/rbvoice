#!/usr/bin/env python3
import argparse
import json
import os
import sys
import subprocess
import queue
import threading
import time
import requests
import math
from datetime import datetime
from vosk import Model, KaldiRecognizer, SetLogLevel
from assistant import route_utterance,SessionContext,CONFIG,ctx,SPELLING_ALPHABET
from bridge import BridgeFloat, VoiceControl
from alerts import AlertSpeaker, load_mapping, load_rule_names
from recording import Recorder, write_durable
from rbllm_client import RbLlmClient, LlmWorker, load_whitelist, should_ask, fallback_reply, beep_pcm
import traceback
import struct
from array import array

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


def wave_save_file(wavfile, pcm_data, hz):
    """Save raw PCM to WAV: prepends correct header with sizes."""
    header = create_wav_header(hz, num_samples=len(pcm_data)//2)  # //2 for 16-bit samples
    write_durable(wavfile, [header, pcm_data])
    print(f"Saved {wavfile} ({len(pcm_data)} bytes, {hz}Hz)")
    
    subprocess.Popen(
        ['bash', '-c', f"$PWD/bin/remotecopy.sh {wavfile}"],  # Example long-running command
        stdout=subprocess.DEVNULL,
        stderr=subprocess.STDOUT,
        preexec_fn=os.setsid,  # New session, detaches from parent
        close_fds=True
    )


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

piper_proc = None
piper_out_queue = None
piper_lock = None

import requests
import json


def _piper_stdout_reader():
    global piper_proc, piper_out_queue
    try:
        while piper_proc is not None:
            chunk = piper_proc.stdout.read(4096)
            if not chunk:
                break
            piper_out_queue.put(chunk)
    except Exception:
        print(traceback.format_exc())
    finally:
        print("Piper stdout reader exiting")


def speak(reply: str, timestamp: str, SAMPLE_RATE_PLAY: int, DEV: str, RECORDINGSPATH: str):
    global piper_proc, piper_out_queue, piper_lock

    if piper_proc is None or piper_proc.poll() is not None:
        raise RuntimeError("Piper process is not running")

    text = (reply or "").strip()
    if not text:
        return

    # Send text to the persistent piper process
    with piper_lock:
        piper_proc.stdin.write((text + "\n").encode('utf-8'))
        piper_proc.stdin.flush()

    # Play and capture the output audio for this utterance.
    full_audio_bytes = bytearray()
    #playproc = subprocess.Popen([
    #    'aplay', '-D', DEV, '-f', 'S16_LE', '-c', '1', '-r', f"{SAMPLE_RATE_PLAY}", '-t', 'raw'
    #], stdin=subprocess.PIPE)
    #playproc = subprocess.Popen([
    #    'pw-play',"--channels=1","--format=s16", f"--rate={SAMPLE_RATE_PLAY}","-a","-"
    #], stdin=subprocess.PIPE)
    playproc = subprocess.Popen([
        'pipe-play.sh',DEV,f"{SAMPLE_RATE_PLAY}"
    ], stdin=subprocess.PIPE)

    try:
        first_received = False
        silent_cycles = 0

        while True:
            try:
                chunk = piper_out_queue.get(timeout=0.25)
                if chunk:
                    first_received = True
                    silent_cycles = 0
                    playproc.stdin.write(chunk)
                    playproc.stdin.flush()
                    full_audio_bytes.extend(chunk)
            except queue.Empty:
                if first_received:
                    silent_cycles += 1
                    if silent_cycles >= 4:
                        break
                else:
                    # If no output from pipers in first second, keep waiting a little
                    if not piper_proc or (piper_proc.poll() is not None):
                        break

        try:
            playproc.stdin.close()
        except Exception:
            pass

    except Exception as e:
        print(f"Streaming error: {e}")
        try:
            playproc.stdin.close()
        except Exception:
            pass
    finally:
        playproc.wait(timeout=30)

    wavfile = f'{RECORDINGSPATH}/vrout_{timestamp}.wav'
    wave_save_file(wavfile, bytes(full_audio_bytes), SAMPLE_RATE_PLAY)


def play_pcm(pcm: bytes, SAMPLE_RATE_PLAY: int, DEV: str):
    """Play raw S16LE mono audio through pipe-play.sh, as speak() does; never raises."""
    try:
        playproc = subprocess.Popen(['pipe-play.sh', DEV, f"{SAMPLE_RATE_PLAY}"], stdin=subprocess.PIPE)
        playproc.communicate(pcm, timeout=5)
    except Exception:
        print(traceback.format_exc())


def startPiper(args):
    global piper_proc, piper_out_queue, piper_lock

    if not os.path.isfile(args.piper_model):
        raise RuntimeError(f"PIPER model not found: {args.piper_model}")
    if not os.path.isfile(args.piper_json):
        raise RuntimeError(f"PIPER config not found: {args.piper_json}")

    piper_cmd = [
        'piper', '--model', args.piper_model,
        '--config', args.piper_json,
        '--output_raw'
    ]
    print(f"Starting Piper process: {piper_cmd}")

    piper_proc = subprocess.Popen(
        piper_cmd,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        bufsize=0
    )
    piper_out_queue = queue.Queue()
    piper_lock = threading.Lock()

    reader = threading.Thread(target=_piper_stdout_reader, daemon=True)
    reader.start()

    return piper_proc
from typing import Dict
import queue
import threading
import requests
import traceback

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

def startVR():
    parser = argparse.ArgumentParser()
    parser.add_argument('--server',  required=True, help='Url server')
    parser.add_argument('--cases',  required=True, help='Language Cases')
    parser.add_argument('--rec', required=True, help='Write Wav recordings here')
    parser.add_argument('--dev', required=True, help='Bluetooth DEV MAC address')
    parser.add_argument('--out', required=True, help='Bluetooth DEV MAC address')
    parser.add_argument('--model',  required=True, help='Path to Vosk model')
    parser.add_argument('--piper-model', required=True, help='Path to Piper .onnx model')
    parser.add_argument('--piper-json', required=True, help='Path to Piper .onnx.json config')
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
    args = parser.parse_args()

    DEV = args.dev
    DEVOUT = args.out
    SAMPLE_RATE_RECORDING = 16000
    # No real improvements
    #SAMPLE_RATE_RECORDING = 22500
    SAMPLE_RATE_PLAY = 22500
    RECORDINGSPATH=args.rec
    RBDIR = args.rb_dir
    TRAILLEN = 50
    THRESHOLD = args.threshold
    # After the RB speaks, audio this much later is dropped too (playback latency, Bluetooth)
    ECHO_GUARD_S = 0.3

    print("Piper starting...")
    piper_proc = startPiper(args)
    start_voice_event_worker()

    print("Vosk starting...")
    model = Model(args.model)
    print("Recognizer starting...")
    SetLogLevel(-1)
    

    history = []
    ctx = SessionContext()
    bridge = None
    with open(args.cases, 'r') as f:
        CONFIG = json.load(f)

    CONFIG["base_url"] = args.server
    CONFIG["rules_path"] = os.path.join(args.rb_dir, "rbvoice-aircraft-rules.json")

    # rb-llm is optional: rbvoice never waits for it, a background thread follows its health
    llm = None
    llm_worker = None
    if args.llm_mode != 'off' and args.llm_url:
        whitelist = load_whitelist(args.llm_whitelist or os.path.join(args.rb_dir, "rbvoice-llm-whitelist.json"))
        llm = RbLlmClient(args.llm_url, CONFIG["language"], args.server, args.rb_dir, args.llm_deadline,
                          whitelist, CONFIG["rules_path"])
        llm.start()
        llm_worker = LlmWorker(llm)
        print(f"rb-llm {args.llm_mode} mode at {args.llm_url}, deadline {llm.deadline_ms} ms")
    beep = beep_pcm(SAMPLE_RATE_PLAY)



    #supportedGrammar = extractCommandsFromAirfields(CONFIG,supportedGrammar)
    stringOfCommands = buildGrammar(CONFIG, args.rb_dir)
    print(stringOfCommands)
    #rec.SetWords(True)
    rec = KaldiRecognizer(model, SAMPLE_RATE_RECORDING, stringOfCommands)
    #rec.SetGrammar(stringOfCommands)
    #rec.SetEndpointerDelays(2.0, 0.7, 5.0)
    startupTime = datetime.now().strftime('%Y%m%d%H%M%S')
    historyFile = f'{RECORDINGSPATH}/vr_{startupTime}.json'
    welcomePhrase = CONFIG["answers"]["startup"]
    print(welcomePhrase)
    speak(welcomePhrase,startupTime,SAMPLE_RATE_PLAY, DEVOUT, RECORDINGSPATH)

    # Initialization complete: publish the wake word default on the RB-01 bridge, then follow it.
    # The RB-01 can switch the wake word off and on, and trigger listening (push to talk).
    bridge = BridgeFloat(CONFIG["base_url"], lambda data: control.on_bridge(data))
    control = VoiceControl(CONFIG.get("wake_word_enabled", True), args.trigger_window, bridge)
    control.publish()
    bridge.start()
    if not control.wake_word_enabled:
        print("Wake word disabled: listening only after a trigger")

    # Spoken alerts: the RB-01 /alerts WebSocket, spoken when nobody is talking (docs/tts-integration.md)
    alert_speaker = None
    alert_speech = CONFIG.get("alert_speech") or {}
    if args.alerts == 'on' and alert_speech.get("enabled", True):
        alert_speaker = AlertSpeaker(CONFIG["base_url"], alert_speech, load_rule_names(CONFIG["rules_path"]),
                                     load_mapping(RBDIR, CONFIG["base_url"]))
        alert_speaker.start()
    # Last time the microphone heard voice, listening or not: alerts wait for it to stop
    last_loud = 0.0

    def save_history():
        write_durable(historyFile, json.dumps(history).encode("utf-8"), atomic=True)

    # One capture process for the whole session: restarting it per utterance lost the
    # start of the next one
    recorder = Recorder(['pipe-rec.sh', DEV, f"{SAMPLE_RATE_RECORDING}", os.path.join(RBDIR, "noise.prof")])

    def after_playback():
        """Drop what was captured while the RB spoke, so it does not hear itself."""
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
        speak(reply, timestamp, SAMPLE_RATE_PLAY, DEVOUT, RECORDINGSPATH)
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
        speak(item.text, timestamp, SAMPLE_RATE_PLAY, DEVOUT, RECORDINGSPATH)
        after_playback()
        return True

    def quiet_for_alert() -> bool:
        """No utterance in progress, no push-to-talk window open, and no voice on the microphone
        (radio calls and passengers included) for alert_speaker.quiet_s."""
        return (alert_speaker is not None and alert_speaker.pending > 0 and not control.triggered
                and time.monotonic() - last_loud >= alert_speaker.quiet_s)

    try:
        while True:
            rec.Reset()
            recorder.ensure_running()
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
                    listening = control.poll(waitingForSilence > 0)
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
                                rec.AcceptWaveform(lastSample)
                                lastSample = None
                            voiceEvent("SPEAKING","", "",1, CONFIG,ctx)
                        waitingForSilence = TRAILLEN
                        wavInput += data
                    else:
                        if(waitingForSilence>0):
                            print(f"RMS={level:4.0f} NO-SPEAK: {waitingForSilence}")
                            wavInput += data
                            waitingForSilence = waitingForSilence - 1
                        if(waitingForSilence == 1):
                            voiceEvent("SPEAKING","", "",0, CONFIG,ctx)
                            waitingForSilence = 0
    
                    lastSample = data

                    if waitingForSilence>0 and rec.AcceptWaveform(data):
                        result = json.loads(rec.Result())
                        text = result.get('text', '').strip()
                        if text:
                            print(f'Recognized: {text}')
                            rec.Reset()

                            timestamp = datetime.now().strftime('%Y%m%d%H%M%S')
                            wavfile = f'{RECORDINGSPATH}/vrin_{timestamp}.wav'
                            wave_save_file(wavfile,wavInput,SAMPLE_RATE_RECORDING)
                            wavInput = b''
                            waitingForSilence = 0
                            voiceEvent("SPEAKING","", "",0, CONFIG,ctx)

                            # Use Piper HTTP server for TTS (raw output)
                            history.append({"role": "user", "content": text,"timestamp":timestamp})
                            # After a trigger the pilot need not say a wake word
                            triggered = control.triggered
                            control.end_trigger()
                            session = dict(ctx.Context)
                            reply, nlu = route_utterance(text, ctx, CONFIG, require_wake_word=not triggered)
                            # Every matcher score, logged with the utterance (docs/llm-integration.md)
                            history[-1]["nlu"] = nlu
                            print(f"NLU {nlu['route']} llm_candidate={nlu['llm_candidate']} {nlu['match']}")
                            # A new utterance for the RB drops a pending rb-llm answer (radio talk does not)
                            if nlu["route"] != "silent" and llm_worker is not None and llm_worker.pending:
                                llm_worker.cancel()
                            if should_ask(nlu, llm):
                                # Not sure: rb-llm answers. Beep, keep listening, speak the answer when it comes
                                llm_worker.submit(text, nlu, session, history, fallback_reply(nlu, reply, CONFIG),
                                                  entry=history[-1])
                                nlu["route"] = "llm"
                                # The keyword guess was not trusted: follow-ups keep the previous topic
                                ctx.Context["last_component"] = session.get("last_component", "")
                                ctx.Context["last_parameter"] = session.get("last_parameter", "")
                                print(f'rb-llm asked: {text}')
                                voiceEvent("THINKING", text, "", 1, CONFIG, ctx)
                                play_pcm(beep, SAMPLE_RATE_PLAY, DEVOUT)
                                after_playback()
                                save_history()
                                break
                            print(f'Reply: {reply}')
                            if(reply and reply != ""):
                                voiceEvent("VOICE",text,reply,0, CONFIG,ctx)
                                timestamp = datetime.now().strftime('%Y%m%d%H%M%S')
                                history.append({"role": "assistant", "content": reply,"timestamp":timestamp})                                
                                speak(reply,timestamp,SAMPLE_RATE_PLAY, DEVOUT, RECORDINGSPATH)
                                after_playback()
                            else:
                                voiceEvent("VOICE",text,"",0, CONFIG,ctx)
                            save_history()
                            break

                        else:
                            print(f'No text')
                            wavInput = b''
                            waitingForSilence = 0
                            voiceEvent("SPEAKING","", "",0, CONFIG,ctx)
                    #else:
                    #    print("Partial:", rec.PartialResult())
                except queue.Empty:
                    # Brief sleep/yield if empty
                    time.sleep(0.001)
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
        # Stop Piper process
        if piper_proc is not None:
            piper_proc.terminate()
            piper_proc.wait()


def main():
    startVR()

if __name__ == "__main__":
    main()
