
#!/usr/bin/env python3
"""
Priority VR Assistant - ENHANCED with Autopilot & Airfields Special Handlers
Supports: GET/SET/DELETE destination, GET airfield {name}
"""
import json
import difflib
import re
import string
import requests
from typing import Dict, Any, Optional, Tuple, List
import traceback
import time
from RuleEvaluator import RuleEvaluator
from flightdata import SITUATION_PATH, read_flight_data
from math import radians, sin, cos, sqrt, atan2, degrees
from text_to_num import text2num



def parse_frequency(text: str, lang: str = "it", rules: dict = None) -> string:
    words = text.lower().split()
    decimal_markers = [m.lower() for m in rules["main_words"]]
    numberString = ""
    punctuationDone = 0
    for i, w in enumerate(words):
        if w in decimal_markers:
            if punctuationDone == 0:
                numberString=numberString+"."
            punctuationDone = punctuationDone + 1
            continue
        try:
            intValue = int(text2num(w, lang=lang))
            numberString=numberString+f"{intValue}"
        except Exception as e:
            continue
    if punctuationDone == 0 and len(numberString)>2:
        numberString = numberString[:3] + "."+numberString[3:]
    while len(numberString)<7:
        numberString = numberString + "0"
    return numberString


def gps_distance_bearing(lat1, lon1, lat2, lon2):
    """
    Calcola distanza in km e bearing (prua) da (lat1, lon1) a (lat2, lon2).
    
    Args:
        lat1, lon1: Coordinate A in gradi decimali.
        lat2, lon2: Coordinate B in gradi decimali.
    
    Returns:
        tuple: (distanza_km, bearing_gradi)
    """
    # Converti in radianti
    lat1, lon1, lat2, lon2 = map(radians, [lat1, lon1, lat2, lon2])
    
    # Distanza Haversine
    dlat = lat2 - lat1
    dlon = lon2 - lon1
    a = sin(dlat/2)**2 + cos(lat1) * cos(lat2) * sin(dlon/2)**2
    c = 2 * atan2(sqrt(a), sqrt(1 - a))
    distanza = 6371.0 * c  # Raggio Terra in km [web:8][web:12]
    
    # Bearing iniziale
    x = sin(dlon) * cos(lat2)
    y = cos(lat1) * sin(lat2) - sin(lat1) * cos(lat2) * cos(dlon)
    bearing = atan2(x, y)
    bearing = degrees(bearing)
    bearing = (bearing + 360) % 360  # Normalizza 0-360 [web:8][web:12]
    
    return distanza, bearing


CONFIG: Dict[str, Any] = {}
ctx = None

# The audio input carries the radio and the intercom, so most utterances are not for the assistant.
# A wake word counts only when it opens the utterance, and from WAKE_WORD_MIN: in flight recordings
# "copiate" ~ copriwater (0.82) and "secondo" ~ secondario (0.82) triggered replies, and so did
# wake words inside radio phrases ("tipo di aeromobile", "acceso il computer")
WAKE_WORD_MIN = 0.85

def detect_wake_word(
    text: str,
    wake_words: list[str],
    min_score: float = WAKE_WORD_MIN
) -> Tuple[float,Optional[str], Optional[str]]:
    """
    Detects fuzzy wake word match at the start of the text (std lib only).
    Returns (score 0-1, wake_word, remaining after match), or (0, None, None).
    Compares each wake word with the first 1 to 3 words using SequenceMatcher ratio,
    so a wake word Vosk splits ("copri water") still matches.
    """
    if not text or not wake_words:
        return 0,None,None

    candidates = []  # (score, end_idx, ww)

    # Extract word spans (handles punctuation)
    words_spans = list(re.finditer(r"\b\w+\b", text))
    if not words_spans:
        return 0,None,None

    for ww in wake_words:
        ww_lower = ww.lower()
        for length in range(1, min(3, len(words_spans)) + 1):
            span_end = words_spans[length - 1].end()
            candidate = text[words_spans[0].start():span_end].strip()
            score = difflib.SequenceMatcher(None, ww_lower, candidate.lower()).ratio()
            if score >= min_score:
                candidates.append((score, span_end, ww))

    if not candidates:
        return 0,None,None

    # Best score, earliest position tiebreaker
    candidates.sort(key=lambda x: (-x[0], x[1]))
    best_score, end_idx, best_word = candidates[0]
    
    remaining = text[end_idx:].strip()
    return best_score, best_word, remaining



class SessionContext:
    def __init__(self):
        self.Context: Dict[str, str] = {}
        bobby = {
            "alternatorout":2,"amps":10,"batteryvoltage":12,"cht1":300,"cht2":200,"cht3":0,"cht4":0,"egt1":0,"egt2":0,"egt3":0,"egt4":0,"enginerpm":0,"fuel":0,"fuel1":0,"fuel2":0,"fuelpressure":0,"fuelremaining":0,"manifoldpressure":0,"oilpressure":0,"oiltemperature":0,"outsidetemperature":0,
            "AHRSGLoad": 0.9589144596,
            "AHRSGLoadMax": 2.3107541336,
            "AHRSGLoadMin": 0.3732092102,
            "AHRSGyroHeading": 3276.7,
            "AHRSMagHeading": 148.1412659798,
            "AHRSPitch": 12.2648697825,
            "AHRSRoll": -2.6020340371,
            "AHRSSlipSkid": 5.8550493165,
            "AHRSTurnRate": 3276.7,
            "BaroGasResistance": 0.0,
            "BaroHumidity": 0.0,
            "BaroPpm": 0.0,
            "BaroPressureAltitude": 498.5318908691,
            "BaroTemperature": 28.75,
            "BaroVerticalSpeed": -4.9377374649,
            "GPSAltitudeMSL": 748.3596191406,
            "GPSFixQuality": 1,
            "GPSGroundSpeed": 0.0529999994,
            "GPSLatitude": 43.1047019958,
            "GPSLongitude": 12.2512989044,
            "GPSTime": "2026-02-21 16:33:10.58 +0000 UTC",
            "GPSTrueCourse": 328.6600036621,
            "GPSTurnRate": 0.0,
            "GPSVerticalSpeed": 0.0
        }
        self.Context["last_component"]=""
        self.Context["last_parameter"]=""
        self.Context["last_wwword"]=""
        self.Context["last_target"]=""


def normalize_text(text: str) -> str:
    text = text.lower()
    text = re.sub(r'[^\w\s]', ' ', text)
    return text.strip()

def remove_skip_words(text: str, skip_words: List[str]) -> str:
    filtered = []
    for w in text.split():
        # Vosk writes an elided article attached to its noun: "l'altimetro" is "altimetro" when "l'" is a skip word
        head, apostrophe, tail = w.partition("'")
        if apostrophe and tail and head + apostrophe in skip_words:
            w = tail
        if w not in skip_words:
            filtered.append(w)
    return ' '.join(filtered)

def apply_aliases(text: str, aliases: Dict[str, str]) -> str:
    """Rewrite what Vosk can write into the term the keywords use: "vario metro" -> "variometro".
    Vosk only outputs words of its model vocabulary, so a term outside it ("variometro", "qnh")
    arrives split or spelled. Whole words only, longest alias first, in a single pass.
    A word may follow an elision: Vosk writes "l'età" as one word."""
    text = text.lower()
    if not aliases:
        return text
    spoken = sorted(aliases, key=len, reverse=True)
    pattern = r"(?<![^\s'])(?:" + "|".join(re.escape(s) for s in spoken) + r")(?!\S)"
    return re.sub(pattern, lambda m: aliases[m.group(0)], text)

def similarity_ratio(a: str, b: str) -> float:
    score, is_match, extracted = improved_similarity(a,b,0.7)
    return score
    #return difflib.SequenceMatcher(None, a, b).ratio()

def improved_similarity2(a: str, b: str, threshold: float = 0.8) -> tuple[float, bool, str]:
    """
    Enhanced matching for verb-in-phrase with partial ratio and prefix boost.
    Returns (score, is_match, extracted).
    """
    # Normalize: lowercase, remove punctuation
    a_norm = re.sub(f'[{string.punctuation}]', '', a.lower())
    b_norm = re.sub(f'[{string.punctuation}]', '', b.lower())
    
    # difflib partial via longest match
    matcher = difflib.SequenceMatcher(None, a_norm, b_norm)
    longest = max(m.size for m in matcher.get_matching_blocks())
    partial_ratio = 2.0 * longest / len(a_norm) if a_norm else 0.0
    
    # Prefix boost (common for commands)
    prefix_ratio = 1.0 if b_norm.startswith(a_norm) else partial_ratio * 0.9
    
    score = max(partial_ratio, prefix_ratio)
    is_match = score >= threshold
    extracted = b_norm[matcher.find_longest_match(0, len(a_norm), 0, len(b_norm)).b : 
                       matcher.find_longest_match(0, len(a_norm), 0, len(b_norm)).b + longest]
    
    return score, is_match, extracted


def improved_similarity(a: str, b: str, threshold: float = 0.8) -> tuple[float, bool, str]:
    a_norm = re.sub(f'[{string.punctuation}]', '', a.lower())
    b_norm = re.sub(f'[{string.punctuation}]', '', b.lower())
    
    if not a_norm or not b_norm:
        return 0.0, False, ''
    
    # Bidirectional partial ratios
    matcher_ab = difflib.SequenceMatcher(None, a_norm, b_norm)
    longest_ab = max(m.size for m in matcher_ab.get_matching_blocks())
    partial_ab = min(1.0, 2.0 * longest_ab / len(a_norm))
    
    matcher_ba = difflib.SequenceMatcher(None, b_norm, a_norm)
    longest_ba = max(m.size for m in matcher_ba.get_matching_blocks())
    partial_ba = min(1.0, 2.0 * longest_ba / len(b_norm))
    
    partial_ratio = (partial_ab + partial_ba) / 2  # Symmetric average
    
    # Prefix boost if either starts with the other
    prefix_boost = 1.2 if (b_norm.startswith(a_norm) or a_norm.startswith(b_norm)) else 0.9
    prefix_ratio = partial_ratio * prefix_boost
    
    score = max(partial_ratio, prefix_ratio)
    is_match = score >= threshold
    
    # Extract from longer match
    if longest_ab >= longest_ba:
        lmatch = matcher_ab.find_longest_match(0, len(a_norm), 0, len(b_norm))
        extracted = b_norm[lmatch.b: lmatch.b + longest_ab]
    else:
        lmatch = matcher_ba.find_longest_match(0, len(b_norm), 0, len(a_norm))
        extracted = a_norm[lmatch.b: lmatch.b + longest_ba]
    
    return score, is_match, extracted


def find_fuzzy_word_match(text: str, phrase: str, threshold: float = 0.5):
    """Fuzzy match on whole words only."""
    words = re.findall(r'\b\w+\b', text)
    p_norm = normalize_text(phrase)
    best_ratio = 0
    best_word_idx = -1
    for i, word in enumerate(words):
        ratio = similarity_ratio(p_norm, word)
        if ratio > best_ratio and ratio >= threshold:
            best_ratio = ratio
            best_word_idx = i
    if best_word_idx >= 0:
        before_words = ' '.join(words[:best_word_idx])
        after_words = ' '.join(words[best_word_idx+1:])
        return f"{before_words} {after_words}".strip(), best_word_idx, best_ratio
    return text, -1, 0

def remove_matched_phrase(text: str, phrase: str, threshold: float = 0.5) -> str:
    t_norm = normalize_text(text)
    p_norm = normalize_text(phrase)
    result, idx, ratio = find_fuzzy_word_match(t_norm, p_norm, threshold)
    print(f"O {t_norm}:{p_norm}:{result}")
    print(f"Word match idx {idx} ratio {ratio:.3f}")
    return result


def extract_json_path(data: dict, path: str) -> any:
    """Extract dict or value from dotted json_path."""
    keys = path.split('.')
    current = data
    for key in keys:
        if isinstance(current, dict):
            if key == "":
                return current
            current = current.get(key)
            if current is None:
                return current
        else:
            return current
    return current  # Returns dict if path ends at object, value otherwise


def detect_incontext(text: str, context: Dict[str, str], skip_words: List[str]) -> Tuple[str, str]:
    text_clean = remove_skip_words(text, skip_words)
    if not text_clean:
        return None, text
    candidates = []
    for action,value in context.items():
            ratio = similarity_ratio(action, text_clean)
            print(f"Z {action},{ratio}")
            candidates.append((ratio, action))
    if not candidates:
        return None, text_clean
    best_score, best_action = max(candidates, key=lambda x: x[0])
    if best_score > 0.60:
        return best_action, remove_matched_phrase(text_clean, best_action)
    return None, text_clean


def detect_action(text: str, actions_cfg: Dict[str, List[str]], default_action: str, skip_words: List[str]) -> Tuple[str, str]:
    action, text, score, phrase = detect_action_scored(text, actions_cfg, default_action, skip_words)
    return action, text


def detect_action_scored(text: str, actions_cfg: Dict[str, List[str]], default_action: str,
                         skip_words: List[str]) -> Tuple[str, str, float, str]:
    """detect_action, plus the score and trigger that chose the action (0 and "" for the default)."""
    text_clean = remove_skip_words(text, skip_words)
    print(f"Y {text_clean}")
    if not text_clean:
        return default_action, text, 0.0, ""
    print(f"U {text_clean}")
    candidates = []
    for action, triggers in actions_cfg.items():
        for trig in triggers:
            ratio = similarity_ratio(trig, text_clean)
            print(f"P {text_clean},{trig},{ratio}")
            if ratio > 0.6:
                candidates.append((ratio, action, trig))
    if not candidates:
        return default_action, text_clean, 0.0, ""
    best_score, best_action, best_phrase = max(candidates, key=lambda x: x[0])
    if best_score > 0.6:
        print(f"Y {text_clean},{best_phrase},{best_score}")
        return best_action, remove_matched_phrase(text_clean, best_phrase), best_score, best_phrase
    return default_action, text_clean, 0.0, ""

def detect_component(text: str, components_cfg: Dict[str, Any], skip_words: List[str]) -> Tuple[Optional[str], Optional[str], str]:
    text_clean = remove_skip_words(text, skip_words)
    if not text_clean:
        return None, None, text_clean
    best_comp_score = 0.0
    best_component = None
    best_parameter = None
    best_phrase = None
    for comp_name, comp_cfg in components_cfg.items():
        keywords = comp_cfg.get('keywords', {})
        for kw, kw_param in keywords.items():
            score = similarity_ratio(kw, text_clean)
            if score > best_comp_score:
                best_comp_score = score
                best_component = comp_name
                best_parameter = kw_param
                best_phrase = kw
    if best_comp_score > 0.60:  # Keyword match
        remaining = remove_matched_phrase(text_clean, best_phrase)
        return best_component, best_parameter, remaining
    return None, None, text_clean
def detect_parameter(text: str, component: Optional[str], components_cfg: Dict[str, Any], skip_words: List[str]) -> Tuple[Optional[str], str, float]:
    # IMPROVED ITERATIVE VERSION
    original_text = text
    iterations = 0
    max_iters = 3

    while iterations < max_iters:
        text_clean = remove_skip_words(text, skip_words)
        if not text_clean:
            break

        best_score = 0.0
        best_param = None
        best_phrase = None

        # Priority 1: Component endpoints (exact param names)
        #if component and component in components_cfg:
        #    for p in components_cfg[component]['endpoints'].keys():
        #        score = similarity_ratio(p, text_clean)
        #        print(f"D {p}:{text_clean}:{score}")
        #        if score > best_score and score > 0.70:
        #            best_score = score
        #            best_param = p
        #            best_phrase = p

        # Priority 2: Keywords -> param mapping
        if best_score < 0.60:
            if component and component in components_cfg:
                kw_map = components_cfg[component].get('keywords', {})
                for kw, param in kw_map.items():
                    score = similarity_ratio(kw, text_clean)
                    print(f"E {kw}:{text_clean}:{score:.1f} > {best_score:.1f} => {param}")
                    if score > best_score:
                        print(f"G {kw}:{text_clean}:{score:.1f} > {best_score:.1f} => {param}")
                        best_score = score
                        best_param = param
                        best_phrase = kw

        if best_param and best_score > 0.60:
            remaining = remove_matched_phrase(text_clean, best_phrase)
            print(f"R {best_param}:{remaining}:{best_score}")
            return best_param, remaining, best_score

        # Remove first word and retry
        words = text.split()
        if len(words) > 1:
            text = ' '.join(words[1:])
        else:
            break
        iterations += 1

    return None, normalize_text(original_text), 0

# A case file from before "notAvailable" (an update never replaces the case files of a unit)
NOT_AVAILABLE = {"it": "dato non disponibile", "en": "not available", "fr": "donnée non disponible",
                 "es": "dato no disponible", "de": "nicht verfügbar"}


def not_available(config: Dict) -> str:
    return config['answers'].get('notAvailable') or NOT_AVAILABLE.get(config.get('language'), NOT_AVAILABLE["en"])


def handle_traffic(context: str, component: str, action: str, parameter: str, text: str, config: Dict,ctx: SessionContext) -> str:
    comp_cfg = config['components'][component]
    base_url = config['base_url'].rstrip('/')
    path = comp_cfg['endpoints'][component]['path']
    url = f"{base_url}/{path}"


    ctx.Context["TrafficCount"]=0
    ctx.Context["TrafficDistance"]=0
    ctx.Context["TrafficLocation"]=""


    resp = requests.get(url, timeout=60.0)
    resp.raise_for_status()
    data = resp.json()

    if(len(data)>0):
        flight = read_flight_data(base_url)
        if not flight.has_position():
            return config["answers"]["autopilotNoGps"]
        mySituationData = flight.situation
        ctx.Context["TrafficCount"]=len(data)
        mostNearbyDistance = 0
        mostNearbyTraffic = None
        for traffic in data:
            if traffic["Position_valid"] == True:
                dist, bearing = gps_distance_bearing(mySituationData["GPSLatitude"], mySituationData["GPSLongitude"], traffic["Lat"], traffic["Lng"])
                if mostNearbyTraffic == None or dist < mostNearbyDistance:
                    mostNearbyDistance = dist
                    mostNearbyTraffic = traffic


        if mostNearbyTraffic != None:
            dist, bearing = gps_distance_bearing(mySituationData["GPSLatitude"], mySituationData["GPSLongitude"], mostNearbyTraffic["Lat"], mostNearbyTraffic["Lng"])
            ctx.Context["TrafficDistance"]=int(dist)
            if not (flight.is_available("GPSTrueCourse") and flight.is_available("BaroPressureAltitude")):
                # Above or below, and the clock, need the own altitude and track
                template = comp_cfg['endpoints'][component].get('reply_template_nodirection')
                return template.format(**ctx.Context) if template else not_available(config)
            clockInt = (12+int((bearing-mySituationData["GPSTrueCourse"])/30))%12
            if mostNearbyTraffic["Alt"]>mySituationData["BaroPressureAltitude"]:
                ctx.Context["TrafficLocation"]=config["answers"]["trafficAbove"]
            else:
                ctx.Context["TrafficLocation"]=config["answers"]["trafficBelow"]

            ctx.Context["TrafficLocation"]=ctx.Context["TrafficLocation"]+" "+config["answers"]["trafficClock"]+f" {clockInt}"
            template = comp_cfg['endpoints'][component]['reply_template']
            print(f"U {template}::{ctx.Context}")
            return template.format(**ctx.Context)
    return config["answers"]["trafficNone"]

def handle_display(context: str, component: str, action: str, parameter: str, text: str, config: Dict,ctx: SessionContext) -> str:
    print(f"context {context}")
    print(f"component {component}")
    print(f"action {action}")
    print(f"parameter {parameter}")
    print(f"text {text}")
    comp_cfg = config['components'][component]
    base_url = config['base_url'].rstrip('/')
    path = comp_cfg['endpoints'][component]['path']
    url = f"{base_url}/{path}"
    resp = requests.put(url, json={
        "source": "voice",
        "target": ctx.Context["last_target"],
        "key": parameter,
        "status": 0,
        }, timeout=60.0)
    resp.raise_for_status()
    print(f"{resp.text}")
    template = comp_cfg['endpoints'][component]['reply_template']
    return template.format(**ctx.Context)

# Station names are matched word by word, like the wake word: every spoken word must match a word
# of the name (similarity_ratio is too lenient on short words: "radio" ~ "PADOVA" 0.73).
# Among names scoring within FREQUENCY_NAME_TIE of the best, the name the words cover most wins
# ("milano" is MILANO, not Milano Linate Airport), then the nearest station (MILANO has four sectors)
FREQUENCY_NAME_WORD_MIN = 0.85
FREQUENCY_NAME_TIE = 0.05


def is_number_word(word: str, lang: str) -> bool:
    try:
        text2num(word, lang=lang)
        return True
    except Exception:
        return False


def is_com_frequency(frequency: str) -> bool:
    """VHF COM band 118.000-136.990 MHz, in the RB-01 radio format "118.500"."""
    match = re.fullmatch(r"(\d{3})\.(\d{3})", frequency)
    return bool(match) and 118000 <= int(match[1] + match[2]) <= 136990


def known_frequencies(config: Dict) -> List[dict]:
    """Named frequencies merged like the RB-01 radio page: db.frequencies.json first, then the airfields."""
    radio_cfg = config['components']['radio']['endpoints']['radio']
    airfields_cfg = config['components']['airfields']['endpoints']['find']
    base_url = config['base_url'].rstrip('/')
    known = []
    try:
        resp = requests.get(base_url + radio_cfg['frequencies_path'], timeout=60.0)
        resp.raise_for_status()
        for freq, item in resp.json().get("global", {}).items():
            gps = item.get("gps", {})
            known.append({"freq": freq, "name": item.get("name", ""), "Lat": gps.get("lat"), "Lon": gps.get("lon")})
    except Exception as e:
        # Older RB-01 images have no frequency database: the airfields are still available
        print(f"Frequency database not available: {e}")

    resp = requests.get(base_url + airfields_cfg['path'], timeout=60.0)
    resp.raise_for_status()
    for airfield in resp.json():
        freq = airfield.get("freq", "")
        if freq and "." not in freq:
            freq = freq + "."  # bad cases where the frequency is "118"
        known.append({"freq": freq.ljust(7, "0"), "name": airfield.get("name", ""), "Lat": airfield.get("Lat"), "Lon": airfield.get("Lon")})

    # Never offer something the radio cannot tune
    return [k for k in known if k["name"] and is_com_frequency(k["freq"])]


def find_frequency_by_name(text: str, known: List[dict], base_url: str) -> Optional[dict]:
    words = normalize_text(text).split()
    if not words:
        return None
    scored = []
    for k in known:
        name_words = normalize_text(k["name"]).split()
        if not name_words:
            continue
        ratios = [max(difflib.SequenceMatcher(None, w, nw).ratio() for nw in name_words) for w in words]
        if min(ratios) >= FREQUENCY_NAME_WORD_MIN:
            coverage = min(1.0, len(words) / len(name_words))
            scored.append((sum(ratios) / len(ratios), coverage, k))
    print(f"Radio name '{' '.join(words)}': {len(scored)} match(es)")
    if not scored:
        return None
    best_score = max(score for score, coverage, k in scored)
    candidates = [(coverage, k) for score, coverage, k in scored if score >= best_score - FREQUENCY_NAME_TIE]
    best_coverage = max(coverage for coverage, k in candidates)
    candidates = [k for coverage, k in candidates if coverage == best_coverage]
    if len(candidates) > 1:
        try:
            mySituation = requests.get(f"{base_url}/getSituation", timeout=60.0)
            mySituation.raise_for_status()
            mySituationData = mySituation.json()
            if mySituationData.get("GPSFixQuality"):
                def distance(k):
                    if k["Lat"] is None or k["Lon"] is None:
                        return float("inf")
                    return gps_distance_bearing(mySituationData["GPSLatitude"], mySituationData["GPSLongitude"], k["Lat"], k["Lon"])[0]
                candidates.sort(key=distance)
        except Exception:
            print(traceback.format_exc())
    return candidates[0]


# With one of these in the sentence it is not clear that the pilot orders something
NEGATIONS = {"non", "not", "don", "ne", "pas", "no", "nicht"}


def spoken_words(text: str, config: Dict) -> List[str]:
    return normalize_text(apply_aliases(text, config.get('aliases', {}))).split()


def phrase_position(phrase: str, words: List[str]) -> int:
    """Where the phrase is spoken, whole words and exact; -1 if it is not."""
    wanted = normalize_text(phrase).split()
    for i in range(len(words) - len(wanted) + 1):
        if wanted and words[i:i + len(wanted)] == wanted:
            return i
    return -1


def keyword_word_position(words: List[str], component: str, config: Dict, parameter: Optional[str] = None) -> int:
    """The first word that is, or nearly is, a word of a keyword of the component; -1 without one."""
    skip_words = config.get('skip_words', [])
    keyword_words = {w for kw, p in config['components'][component]['keywords'].items()
                     if parameter in (None, p) for w in normalize_text(kw).split() if w not in skip_words}
    for i, w in enumerate(words):
        if any(difflib.SequenceMatcher(None, w, k).ratio() >= LEFTOVER_WORD_MIN for k in keyword_words):
            return i
    return -1


def is_radio_order(raw_text: str, config: Dict) -> bool:
    """Whether the pilot orders to set the frequency: only then the radio is written.
    detect_action is not enough: it is fuzzy ("impostata" is "imposta" for it) and its default is a
    question. An order has its verb, exact, before the word "frequency", and no question word."""
    words = spoken_words(raw_text, config)
    if NEGATIONS & set(words) or any(phrase_position(p, words) >= 0 for p in config['actions']['GET']):
        return False
    keyword = keyword_word_position(words, "radio", config)
    verbs = config['actions']['SET'] + config['components']['radio'].get('order_words', [])
    return any(0 <= phrase_position(v, words) < keyword for v in verbs)


def radio_set_reply(config: Dict, ctx: SessionContext) -> str:
    """The frequencies RB-01 has set now."""
    endpoint_cfg = config['components']['radio']['endpoints']['radio']
    resp = requests.get(config['base_url'].rstrip('/') + endpoint_cfg['path'], timeout=60.0)
    resp.raise_for_status()
    radios = resp.json()
    values = {}
    for side in ("Active", "Standby"):
        frequency = str(radios[0].get(f"Frequency{side}") or "") if radios else ""
        if not re.fullmatch(r"\d{3}\.\d{2,3}", frequency):
            return not_available(config)
        label = str(radios[0].get(f"Label{side}") or "").strip()
        values[f"Frequency{side}"] = frequency
        values[f"Label{side}"] = "" if label == "---" else label
    template = endpoint_cfg.get('reply_template_read',
                                "{FrequencyActive} {LabelActive}, standby {FrequencyStandby} {LabelStandby}")
    return template.format(**values)


def handle_radio(context: str, component: str, action: str, parameter: str, text: str, config: Dict,ctx: SessionContext) -> str:
    #imposta frequenza radio centodicotto decimali centocinquanta
    #imposta frequenza radio perugia approach
    print(f"context {context}")
    print(f"component {component}")
    print(f"action {action}")
    print(f"parameter {parameter}")
    print(f"text {text}")
    comp_cfg = config['components'][component]
    base_url = config['base_url'].rstrip('/')
    path = comp_cfg['endpoints'][component]['path']
    template = comp_cfg['endpoints'][component]['reply_template']

    # Only an order writes: everything below that is not a SET answers and returns
    station_template = comp_cfg['endpoints'][component].get('reply_template_station', "{LabelStation} {FrequencyStation}")
    known = known_frequencies(config)
    frequency = parse_frequency(text,config["language"],config["numbers"])
    if is_com_frequency(frequency):
        label = next((k["name"] for k in known if k["freq"] == frequency), "")
        if action != "SET":
            if not label:
                return radio_set_reply(config, ctx)
            return station_template.format(FrequencyStation=frequency, LabelStation=label)
    else:
        # No frequency spoken: try the known frequency names. Only one word of the keyword
        # ("frequenza radio") is removed upstream, so drop the remaining keyword words first.
        # Numbers never name a station: "cinque" alone must not match "Massa Cinquale"
        keyword_words = {w for kw in comp_cfg['keywords'] for w in normalize_text(kw).split()}
        decimal_markers = {m.lower() for m in config["numbers"]["main_words"]}
        # The verbs and the words about the radio itself ("impostata", "active") name no station either
        phrases = comp_cfg.get('order_words', []) + config['actions']['SET']
        if action != "SET":
            phrases = phrases + config['actions']['GET'] + config['actions']['DEL'] + comp_cfg.get('state_words', [])
        other_words = {w for p in phrases for w in normalize_text(p).split()}
        name_text = " ".join(w for w in normalize_text(text).split()
                             if w not in keyword_words and w not in decimal_markers and w not in other_words
                             and not is_number_word(w, config["language"]))
        if action != "SET" and not name_text:
            return radio_set_reply(config, ctx)
        match = find_frequency_by_name(name_text, known, base_url)
        if match is None:
            return config['answers']['radioNotFound']
        frequency = match["freq"]
        label = match["name"]
        if action != "SET":
            return station_template.format(FrequencyStation=frequency, LabelStation=label)
    ctx.Context["FrequencyStandby"] = frequency
    ctx.Context["LabelStandby"] = label

    urlRadioGet = f"{base_url}{path}"
    radioGet = requests.get(urlRadioGet, timeout=60.0)
    radioGet.raise_for_status()
    radioData = radioGet.json()
    if len(radioData):
        radioData[0]["FrequencyStandby"] = frequency
        radioData[0]["LabelStandby"] = label or "---"

        urlRadioPost = f"{base_url}{path}/0"
        urlRadioResult=requests.post(urlRadioPost, json=radioData[0], timeout=60.0)
        print(f"{urlRadioResult.text}")
        urlRadioResult.raise_for_status()
    return template.format(**ctx.Context)

# RB-01 autopilot (roastbeef main/autopilot.go): GET /autopilot returns the plan as a list of
# Waypoint {Lat, Lon, Ele (int feet), Status, Cmt}, POST replaces the plan, PUT starts, DELETE stops
WAYPOINT_STATUS_PATH = 0
WAYPOINT_STATUS_TARGET = 1
WAYPOINT_STATUS_PAST = 2
KM_PER_NM = 1.852
# Below this ground speed (knots) a time to destination is meaningless: RB-01 Hobbs meter uses 50 km/h
AUTOPILOT_MIN_GROUND_SPEED = 27
# Engaging the autopilot needs a clear airfield match: generic words like "campo" match many airfields
AIRFIELD_MIN_SCORE = 0.7
AIRFIELD_MIN_MARGIN = 0.08


def autopilot_target(waypoints: list) -> Optional[dict]:
    """The waypoint the autopilot steers to, else the last one not yet passed."""
    for w in waypoints:
        if w.get("Status") == WAYPOINT_STATUS_TARGET:
            return w
    for w in reversed(waypoints):
        if w.get("Status") != WAYPOINT_STATUS_PAST:
            return w
    return None


def autopilot_reply(target: dict, template_key: str, config: Dict, ctx: SessionContext) -> str:
    endpoint_cfg = config['components']['autopilot']['endpoints']['destination']
    base_url = config['base_url'].rstrip('/')
    cmt = target.get("Cmt", "")
    ctx.Context["Cmt"] = cmt
    ctx.Context["DestinationName"] = cmt.split(",")[0].strip()

    flight = read_flight_data(base_url)
    mySituationData = flight.situation
    if not flight.has_position():
        return f"{ctx.Context['DestinationName']}, {config['answers']['autopilotNoGps']}"

    dist, bearing = gps_distance_bearing(mySituationData["GPSLatitude"], mySituationData["GPSLongitude"], target["Lat"], target["Lon"])
    ctx.Context["NMToDestination"] = dist / KM_PER_NM
    ctx.Context["BearingToDestination"] = bearing
    groundSpeed = mySituationData["GPSGroundSpeed"] if flight.is_available("GPSGroundSpeed") else 0  # knots
    if groundSpeed >= AUTOPILOT_MIN_GROUND_SPEED:
        ctx.Context["MinutesToDestination"] = 60.0 * ctx.Context["NMToDestination"] / groundSpeed
    elif template_key == "reply_template":
        template_key = "reply_template_stationary"
    template = endpoint_cfg[template_key]
    print(f"U {template}::{ctx.Context}")
    return template.format(**ctx.Context)


def autopilot_direct_to(airfield: dict, config: Dict, ctx: SessionContext) -> str:
    """Same flight plan as the RB-01 directToAirfield(): current position (passed) then the airfield."""
    endpoint_cfg = config['components']['autopilot']['endpoints']['destination']
    base_url = config['base_url'].rstrip('/')
    url = base_url + endpoint_cfg['path']

    mySituation = requests.get(f"{base_url}/getSituation", timeout=60.0)
    mySituation.raise_for_status()
    mySituationData = mySituation.json()

    # Cmt formatted like the RB-01 airfields page, so the HSI shows the same label
    cmt = ", ".join(str(airfield[k]) for k in ("name", "local_code", "gps_code") if airfield.get(k))
    target = {
        "Lat": airfield["Lat"],
        "Lon": airfield["Lon"],
        "Ele": int(airfield.get("Ele", 0)),  # Waypoint.Ele is an int32: a float would make the server reject the plan
        "Status": WAYPOINT_STATUS_TARGET,
        "Cmt": cmt,
    }
    waypoints = [
        {
            "Lat": mySituationData["GPSLatitude"],
            "Lon": mySituationData["GPSLongitude"],
            "Ele": int(mySituationData.get("BaroPressureAltitude", 0)),
            "Status": WAYPOINT_STATUS_PAST,
            "Cmt": "Current Position",
        },
        target,
    ]
    requests.post(url, json=waypoints, timeout=60.0).raise_for_status()
    requests.put(url, timeout=60.0).raise_for_status()
    return autopilot_reply(target, "reply_template_set", config, ctx)


def autopilot_direct_to_by_name(text: str, config: Dict, ctx: SessionContext) -> str:
    ranking = find_airfields(text, config)
    if not ranking:
        return config['answers']['didnotfindairfield']
    best_score, airfield = ranking[0]
    second_score = ranking[1][0] if len(ranking) > 1 else 0.0
    print(f"Autopilot airfield '{text}': {airfield.get('name')} {best_score:.2f} (next {second_score:.2f})")
    if best_score < AIRFIELD_MIN_SCORE or best_score - second_score < AIRFIELD_MIN_MARGIN:
        return config['answers']['didnotfindairfield']
    return autopilot_direct_to(airfield, config, ctx)


def handle_autopilot(context: str, component: str, action: str, parameter: str, text: str, config: Dict,ctx: SessionContext) -> str:
    endpoint_cfg = config['components']['autopilot']['endpoints']['destination']
    base_url = config['base_url'].rstrip('/')
    url = base_url + endpoint_cfg['path']

    try:
        if action == "DEL":
            requests.delete(url, timeout=60.0).raise_for_status()
            return endpoint_cfg['reply_template_stop']

        if action == "SET" and normalize_text(text):
            # "imposta destinazione perugia": direct to the named airfield
            return autopilot_direct_to_by_name(text, config, ctx)

        resp = requests.get(url, timeout=60.0)
        resp.raise_for_status()
        target = autopilot_target(resp.json() or [])
        if target is None:
            return config['answers']['autopilotNone']

        if action == "SET":
            # "avvia autopilota" without a destination: engage the plan already loaded
            requests.put(url, timeout=60.0).raise_for_status()
            return autopilot_reply(target, "reply_template_set", config, ctx)

        return autopilot_reply(target, "reply_template", config, ctx)
    except Exception as e:
        print(traceback.format_exc())
        return config['answers']['autopilotError']

def handle_timers(context: str, component: str, action: str, parameter: str, text: str, config: Dict,ctx: SessionContext) -> str:
    comp_cfg = config['components']['timers']
    base_url = config['base_url'].rstrip('/')
    path = comp_cfg['endpoints']['timer']['path']
    url = f"{base_url}/{path}"

    #{"0":{"className":"keypadSelectedYes","name":"Timer 1","text":"20:00","timerId":0,"CountDown":1200,"Epoch":1773077828,"Status":true,"triggered":"","Fired":false}}
    #

    if action == "SET" or action == "DEL":
        try:
            resp = requests.get(url, timeout=60.0)
            resp.raise_for_status()
            data = resp.json()

            search_name = normalize_text(text)
            nextValueIs = True
            if action == "DEL":
                nextValueIs = False
            if similarity_ratio(search_name,config['answers']['delete'])>0.7 or similarity_ratio(search_name,config['answers']['cancel'])>0.7 or similarity_ratio(search_name,config['answers']['stop'])>0.7:
                nextValueIs = False

            # Voice acts on the first timer only
            best_match = None
            for t in data:
                best_match = t
                break

            if best_match:
                # Same as the RB-01 timerStart(): the server only fires a timer whose Fired is false
                best_match["Status"] = nextValueIs
                best_match["Epoch"] = int(time.time())
                best_match["Fired"] = False
                payload = json.dumps({"0":best_match}).encode("utf-8")
                print(f"{payload}")
                requests.post(url,payload)
                return handle_timers(context, component,"GET", parameter, text, config,ctx)
                
            else:
                return ""
        except Exception as e:
            print(traceback.format_exc())
            return ""



    if action == "GET":
        try:
            resp = requests.get(url, timeout=60.0)
            resp.raise_for_status()
            data = resp.json()

            best_match = None
            best_ratio = 0.0
            search_name = normalize_text(text)

            for t in data:
                best_match = t
                best_ratio = 1
                break

            if best_match:
                ctx.Context["timer name"]="1"
                if best_match["Status"] == True:
                    ctx.Context["timer status"]=config['answers']['started']
                    elapsed = int(time.time() - best_match["Epoch"])
                    print(f"{time.time()} - {best_match['Epoch']}")
                    remaining = int(best_match["CountDown"] - elapsed)
                    if(remaining>0):
                        ctx.Context["timer count"]=f"{int(remaining/60)} {config['answers']['minutes']} {config['answers']['and']} {int(remaining%60)} {config['answers']['seconds']}"
                    else:
                        ctx.Context["timer count"]=f"{int(elapsed/60)} {config['answers']['minutes']} {config['answers']['and']} {int(elapsed%60)} {config['answers']['seconds']}"

                else:
                    ctx.Context["timer count"]=f"{int(best_match['CountDown']/60)} {config['answers']['minutes']} {config['answers']['and']} {int(best_match['CountDown']%60)} {config['answers']['seconds']}"
                    ctx.Context["timer status"]=config['answers']['stopped']
                    
                ctx.Context["timer fired"]="no"
                print(f"{json.dumps(ctx.Context).encode('utf-8')}")
                template = comp_cfg['endpoints']['timer']['reply_template']
                print(f"U {template}::{ctx.Context}")
                return template.format(**ctx.Context)
            else:
                return ""
        except Exception as e:
            print(traceback.format_exc())
            return ""
    return ""


# ICAO spelling alphabet, with the spellings the Vosk vocabularies use ("alpha", "juliet")
SPELLING_ALPHABET = {
    "alfa": "A", "alpha": "A", "bravo": "B", "charlie": "C", "delta": "D", "echo": "E", "foxtrot": "F",
    "golf": "G", "hotel": "H", "india": "I", "juliett": "J", "juliet": "J", "juliette": "J", "kilo": "K",
    "lima": "L", "mike": "M", "november": "N", "oscar": "O", "papa": "P", "quebec": "Q", "romeo": "R",
    "sierra": "S", "tango": "T", "uniform": "U", "victor": "V", "whiskey": "W", "whisky": "W", "xray": "X",
    "yankee": "Y", "zulu": "Z", "niner": "9",
}
# Fewer spelled symbols are ordinary words: "lima", "golf" or "hotel alfa" name no airfield code
SPELLED_CODE_MIN = 3
# Fields holding the codes of db.airfields.json: "LIRZ", "PG10", "IT-0003" (spelled without the dash)
AIRFIELD_CODE_FIELDS = ("icao_code", "gps_code", "local_code", "ident")


def spelled_code(text: str, lang: str) -> str:
    """The longest run of spelled letters and single digits: "lima india romeo zulu" -> "LIRZ".
    Digits are number words of the language ("papa golf zero due" -> "PG02"); a code has a letter."""
    best = run = ""
    for w in normalize_text(text).split():
        symbol = SPELLING_ALPHABET.get(w)
        if symbol is None and is_number_word(w, lang):
            digit = int(text2num(w, lang=lang))
            symbol = str(digit) if 0 <= digit <= 9 else None
        run = run + symbol if symbol else ""
        if len(run) > len(best):
            best = run
    if len(best) < SPELLED_CODE_MIN or best.isdigit():
        return ""
    return best


def airfield_codes(airfield: dict) -> set:
    return {re.sub(r"[^A-Z0-9]", "", str(airfield.get(k) or "").upper()) for k in AIRFIELD_CODE_FIELDS} - {""}


def find_airfields(text: str, config: Dict) -> List[Tuple[float, dict]]:
    """Airfields ranked by name similarity to text, best first; ties keep the database order.
    A spelled code ("lima india romeo zulu") returns only the airfields with that code."""
    comp_cfg = config['components']['airfields']
    base_url = config['base_url'].rstrip('/')
    path = comp_cfg['endpoints']['find']['path']
    url = f"{base_url}/{path}"

    resp = requests.get(url, timeout=60.0)
    resp.raise_for_status()
    data = resp.json()
    if not isinstance(data, list):
        return []

    code = spelled_code(text, config['language'])
    if code:
        by_code = [a for a in data if code in airfield_codes(a)]
        print(f"Airfield code '{code}': {len(by_code)} match(es)")
        # A misheard code ("lima alfa foxtrot") matches nothing: no name fallback, it could pick any airfield.
        # Same score for all: a code shared by two airfields is not a clear match for direct to
        return [(1.0, a) for a in by_code]

    search_name = normalize_text(text)
    ranking = []
    for airfield in data:
        airfield_name = normalize_text(airfield.get('name', ''))
        ratio = similarity_ratio(search_name, airfield_name)
        if ratio > 0:
            ranking.append((ratio, airfield))
    ranking.sort(key=lambda r: -r[0])
    return ranking


def handle_airfields(context: str, component: str, action: str, parameter: str, text: str, config: Dict,ctx: SessionContext) -> str:
    comp_cfg = config['components']['airfields']
    base_url = config['base_url'].rstrip('/')

    # No direct to from here: "radio" is also an airfields keyword, so "imposta radio foligno" would
    # engage the autopilot. Direct to needs an autopilot keyword ("imposta destinazione foligno").
    if action == "GET":
        try:
            ranking = find_airfields(text, config)
            best_match = ranking[0][1] if ranking else None

            if best_match:
                for k,v in best_match.items():
                    ctx.Context[k]=v
                template = comp_cfg['endpoints']['find']['reply_template']


                flight = read_flight_data(base_url)
                if not flight.has_position():
                    template = comp_cfg['endpoints']['find'].get('reply_template_nogps', "{name}")
                    return f"{template.format(**ctx.Context)}, {config['answers']['autopilotNoGps']}"
                mySituationData = flight.situation
                dist, bearing = gps_distance_bearing(mySituationData["GPSLatitude"], mySituationData["GPSLongitude"], best_match["Lat"], best_match["Lon"])
                ctx.Context["POIDISTANCE"]=dist
                ctx.Context["POIBEARING"]=bearing

                print(f"{json.dumps(ctx.Context).encode('utf-8')}")
                return template.format(**ctx.Context)
            else:
                return config['answers']['didnotfindairfield']
        except Exception as e:
            return config['answers']['didnotfindairfield']

    return ""

class ValueHelper:
    def __init__(self, config):
        self.config = config

    def helper_EMS_EngineStatus(self,parameter,values_dict) -> any:
        if isinstance(values_dict, dict) and values_dict:
            evaluator = RuleEvaluator.from_file(self.config.get("rules_path", "/boot/firmware/rb/rbvoice-aircraft-rules.json"))
            results = evaluator.evaluate_rules(values_dict)
            for r in results:
                print(f"Aircraft Rule '{r.rule_name}': {r.color.value} (value: {r.result_value:.2f})")
                values_dict[r.rule_name]=self.config['answers'][r.color.value]
                if r.probe_name != None and r.probe_name != "":
                    # A rule added on the device before its case file has the label must not silence the reply
                    values_dict[r.rule_name+"PROBELABEL"]=self.config['answers'].get(r.probe_name, r.probe_name)
                else:
                    values_dict[r.rule_name+"PROBELABEL"]=""
                values_dict[r.rule_name+"PROBE"]=r.probe_name
                values_dict[r.rule_name+"VALUE"]=r.result_value
            return values_dict
        else:
            return values_dict

    def helper_GPSTime(self,parameter,values_dict) -> any:
        if isinstance(values_dict, dict) and values_dict:
            return values_dict
        else:
            match = re.search(r'T(\d{2}):(\d{2}):', values_dict)
            if match:
                hour, minute = match.groups()
                return f"{hour}:{minute}"
            return values_dict


# Version of the "nlu" object logged with each pilot utterance (vr_<ts>.json, voicetest.py --json)
NLU_VERSION = 1
# A keyword match below this score is not sure enough to skip the LLM. Exact and prefix matches score
# 1.2; the lowest rbvoice-test phrase is "visualizza acca esse i" at 0.75. Provisional: retune it
# from the "nlu" scores of field recordings (docs/llm-integration.md).
LLM_CONFIDENT = 0.7
# This many words left unexplained by the match make it unsure ("che tempo fa domani" -> autopilot)
LLM_LEFTOVER_MAX = 2
# Components whose GET takes a name or code from the leftover words ("trova aeroporto perugia")
ARGUMENT_COMPONENTS = ("airfields", "radio")
# Actions the LLM never takes over: /v1/ask only answers, and a spoken reply could sound like it acted
LLM_FORBIDDEN_ACTIONS = ("SET", "DEL")
# Components that act on a SET or DEL: one of their keyword words must be in the sentence
ORDER_COMPONENTS = ("autopilot", "timers", "display")


def handle_utterance(raw_text: str, ctx: SessionContext, config: Dict[str, Any],
                     require_wake_word: bool = True) -> str:
  """
  The reply to one utterance, "" to stay silent. require_wake_word is False for an utterance heard
  after a trigger (push to talk): a wake word is then optional, and still names the display.
  """
  return route_utterance(raw_text, ctx, config, require_wake_word)[0]


# A word of the utterance is explained by a keyword word at least this similar (difflib ratio)
LEFTOVER_WORD_MIN = 0.8


def leftover_words(text: str, component: str, parameter: str, action_phrase: str,
                   config: Dict[str, Any]) -> List[str]:
  """The words of text (after the wake word, skip words removed) that neither the action trigger
  nor a keyword of the matched parameter explains. The matcher scores a keyword found anywhere in
  the sentence, and detect_action always removes a word: in "che tempo fa domani" the autopilot
  keyword "tempo" scores 1.2, the action matcher eats "domani", and "fa domani" is left over."""
  keyword_words = {w for kw, p in config['components'].get(component, {}).get('keywords', {}).items()
                   if p == parameter for w in kw.split()} | set(action_phrase.split())
  return [w for w in normalize_text(text).split()
          if not any(difflib.SequenceMatcher(None, w, k).ratio() >= LEFTOVER_WORD_MIN for k in keyword_words)]


def llm_candidate(nlu: Dict[str, Any]) -> bool:
  """Whether an utterance may go to the LLM: addressed to the RB, not a SET/DEL, and not a sure match."""
  if nlu["route"] == "silent" or nlu["action"]["value"] in LLM_FORBIDDEN_ACTIONS:
    return False
  match = nlu["match"]
  unexplained = len(match["leftover"]) >= LLM_LEFTOVER_MAX and match["component"] not in ARGUMENT_COMPONENTS
  return not match["parameter"] or match["from_context"] or match["score"] < LLM_CONFIDENT or unexplained


def route_utterance(raw_text: str, ctx: SessionContext, config: Dict[str, Any],
                    require_wake_word: bool = True) -> Tuple[str, Dict[str, Any]]:
  """
  handle_utterance(), plus the "nlu" object: every score the matcher computed and the route taken.
  route is "silent" (not for the RB), "internal" (answered), "didnotget" (nothing matched) or
  "error" (a handler raised, or replied nothing). llm_candidate says whether the LLM may answer it.
  """
  nlu: Dict[str, Any] = {
    "version": NLU_VERSION,
    "aliases": "", "skip": "",
    "wake": {"word": None, "score": 0.0, "triggered": not require_wake_word},
    "action": {"value": None, "phrase": "", "score": 0.0},
    "match": {"component": None, "parameter": None, "score": 0.0, "from_context": False, "leftover": []},
    "scores": {},
    "runner_up": None,
    "route": "silent",
    "llm_candidate": False,
  }
  reply = _route(raw_text, ctx, config, require_wake_word, nlu)
  if nlu["route"] == "internal" and not reply:
    nlu["route"] = "error"
  nlu["llm_candidate"] = llm_candidate(nlu)
  return reply, nlu


def _route(raw_text: str, ctx: SessionContext, config: Dict[str, Any],
           require_wake_word: bool, nlu: Dict[str, Any]) -> str:
  try:
    if raw_text == None or raw_text == "":
        return ""
    valueHelper = ValueHelper(config)
    skip_words = config.get('skip_words', [])
    # Aliases first: spelled acronyms use skip words ("e gi ti" is EGT, "e" is a skip word)
    aliased = apply_aliases(raw_text, config.get('aliases', {}))
    text_without_skip = remove_skip_words(aliased, skip_words)
    nlu["aliases"], nlu["skip"] = aliased, text_without_skip

    wwscore, wwword, text = detect_wake_word(text_without_skip,config['wake_words'])
    if wwscore < 0.1 or wwword == None or  text == None:
        if require_wake_word:
            print(f"607 {raw_text}:{text_without_skip} No wake up word")
            return ""
        # Triggered without a wake word: no display named, so the target "" reaches every display
        wwword, text = "", text_without_skip
    else:
        nlu["wake"].update(word=wwword, score=round(wwscore, 3))
    nlu["route"] = "error"


    print(f"U {ctx.Context}")

    after_wake = text
    action, text, action_score, action_phrase = detect_action_scored(
        text, config['actions'], config['defaults']['action'], skip_words)
    nlu["action"].update(value=action, phrase=action_phrase, score=round(action_score, 3))
    print(f"A {text}:{action}")
    component = None
    parameter = None
    
    best_score = 0.0
    out_text = text
    scores = []

    for componentIn in config['components']:
        print(f"B {text}:{action}:{component}")
        newParameter, newText, score = detect_parameter(text, componentIn, config['components'], skip_words)
        print(f"C {text}:{action}:{componentIn}:{newParameter}:{score}>{best_score}")
        if newParameter:
            nlu["scores"][componentIn] = [round(score, 3), newParameter]
            scores.append((score, componentIn, newParameter))
        if newParameter and score > best_score:
            best_score = score
            parameter = newParameter
            component = componentIn
            out_text = newText

    # The best match of another component: a small margin means an ambiguous phrase
    others = sorted((s for s in scores if s[1] != component), reverse=True)
    if others:
        nlu["runner_up"] = {"component": others[0][1], "parameter": others[0][2], "score": round(others[0][0], 3)}

    text = out_text
    from_context = parameter is None and bool(ctx.Context["last_parameter"])
    component = component or ctx.Context["last_component"]
    parameter = parameter or ctx.Context["last_parameter"]
    nlu["match"].update(component=component or None, parameter=parameter or None,
                        score=round(best_score, 3), from_context=from_context,
                        leftover=leftover_words(remove_skip_words(after_wake, skip_words), component, parameter,
                                                action_phrase, config) if component else [])

    ctx.Context["last_wwword"] = wwword
    # An RB-01 display named on its voice page ("primario", "secondario", "display") ignores commands
    # whose target differs: display_targets maps a translated wake word ("primary") to that name
    ctx.Context["last_target"] = config.get('display_targets', {}).get(wwword, wwword)

    # An order never takes its object from the sentence before: "avvia" after a question about the
    # destination engaged the autopilot. The keyword match is fuzzy, so starting and stopping also
    # needs a keyword word in this sentence. The topic stays as it was
    if action in ("SET", "DEL") and parameter and (
            from_context or (component in ORDER_COMPONENTS
                             and keyword_word_position(spoken_words(raw_text, config), component, config, parameter) < 0)):
        print(f"{action} without its object: {component}::{parameter} not taken")
        nlu["route"] = "didnotget"
        return config['answers']['didnotget']

    if component == "radio" and action != "DEL":
        # A question reads, an order writes; when it is not clear, read
        action = "SET" if is_radio_order(raw_text, config) else "GET"
        nlu["action"]["value"] = action

    ctx.Context["last_component"] = component
    ctx.Context["last_parameter"] = parameter

    print(f"{component}::{parameter}")

    if not component or not parameter:
        nlu["route"] = "didnotget"
        return config['answers']['didnotget']
    nlu["route"] = "internal"

    # SPECIAL HANDLERS
    if component == "autopilot":
        return handle_autopilot(raw_text, component, action, parameter, text, config, ctx)
    elif component == "airfields":
        return handle_airfields(raw_text, component, action, parameter, text, config, ctx)
    elif component == "timers":
        return handle_timers(raw_text, component, action, parameter, text, config, ctx)
    elif component == "traffic":
        return handle_traffic(raw_text, component, action, parameter, text, config, ctx)
    elif component == "display":
        return handle_display(raw_text, component, action, parameter, text, config, ctx)
    elif component == "radio":
        return handle_radio(raw_text, component, action, parameter, text, config, ctx)

    # STANDARD HANDLER for ems, situation
    comp_cfg = config['components'][component]
    endpoint_cfg = comp_cfg['endpoints'].get(parameter)
    if not endpoint_cfg:
        return f"{parameter} not available for {component}."

    base_url = config['base_url'].rstrip('/').rstrip('/')
    url = base_url + endpoint_cfg['path']

    if endpoint_cfg['path'] == SITUATION_PATH:
        flight = read_flight_data(base_url)
        # json_path is the field, or "" when the template names several
        fields = [endpoint_cfg['json_path']] if endpoint_cfg['json_path'] else \
            [name for _, name, _, _ in string.Formatter().parse(endpoint_cfg['reply_template']) if name]
        missing = [f for f in fields if not flight.is_available(f)]
        if missing:
            print(f"Not available: {missing}")
            return not_available(config)
        data = flight.situation
    else:
        resp = requests.get(url, timeout=60.0)
        resp.raise_for_status()
        data = resp.json()
    values_dict = extract_json_path(data, endpoint_cfg['json_path'])
    if endpoint_cfg['method'] != "" and hasattr(valueHelper,endpoint_cfg['method']):
        method = getattr(valueHelper,endpoint_cfg['method'])
        values_dict = method(parameter,values_dict)
    print(f"Data: {data}")
    print(f"Key: {endpoint_cfg['json_path']}")
    print(f"{json.dumps(ctx.Context).encode('utf-8')}")
    print(f"Ritorno: {values_dict}")
    template = endpoint_cfg['reply_template']
    if isinstance(values_dict, dict) and values_dict:
        print(f"? {template}::{values_dict}")
        return template.format(**values_dict)  # Multiple: {cht1}, {cht2}
    else:
        # Fallback for single value
        key = endpoint_cfg['json_path'].split('.')[-1]
        print(f"! {template}::{key}")
        return template.format(**{key: values_dict})    
  except Exception as e:
        print(traceback.format_exc())
        return ""
  return ""




