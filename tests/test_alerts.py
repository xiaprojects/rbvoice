"""
Spoken alerts (alerts.py, docs/tts-integration.md): which text an RB-01 alert gets, the queue,
the /alerts WebSocket, and the alert_speech section of every case file.

tests/fixtures/alertsMapping.json is a copy of roastbeef web/settings/alertsMapping.json.
"""
import json
import re
import string
import threading
from pathlib import Path

import pytest

import alerts
from alerts import AlertSpeaker, alert_priority, alert_text, load_mapping, load_rule_names
from conftest import LANGUAGES, REFERENCE, ROOT, RULES, load_cases
from test_bridge import FakeBridgeWS

MAPPING = json.loads((ROOT / "tests" / "fixtures" / "alertsMapping.json").read_text(encoding="utf-8"))
RULE_NAMES = load_rule_names(str(RULES))
SPEECH = load_cases(REFERENCE)["alert_speech"]
ROASTBEEF = ROOT.parent / "roastbeef"


def type_of(ident):
    return next(i for i, row in enumerate(MAPPING["en-US"]) if row["Id"] == ident)


EMS_YELLOW = type_of("EVENT_TYPE_EMS_RULE_YELLOW")
EMS_RED = type_of("EVENT_TYPE_EMS_RULE_RED")
TERRAIN = type_of("EVENT_TYPE_TERRAIN_WARNING")
HEIGHT = type_of("EVENT_TYPE_RALT_50")
INFO = type_of("EVENT_TYPE_UNKOWN_INFO")


def say(alert):
    return alert_text(alert, SPEECH, RULE_NAMES, MAPPING)


def default_tts(alert_type, lang="en-US"):
    return MAPPING[lang][alert_type]["Text"]


# --- Which text -----------------------------------------------------------------------------

def test_rule_alert_of_an_rb01_without_tts_field():
    """An RB-01 from before the Tts field: the case file speaks the engine rule."""
    assert say({"Id": 1, "Type": EMS_YELLOW, "Title": "OILAVG yellow 110", "Active": True}) == \
        "Attenzione, temperatura olio in arco giallo, 110"
    assert say({"Type": EMS_RED, "Title": "CHTMAX red 230"}) == "Pericolo, temperatura cilindri in arco rosso, 230"


@pytest.mark.parametrize("lang", ["en-US", "it-IT"])
def test_rb01_default_tts_is_localized(lang):
    """Tts equal to the mapping Text, in any of its languages, is the RB-01 default."""
    alert = {"Type": EMS_YELLOW, "Title": "OILAVG yellow 110", "Tts": default_tts(EMS_YELLOW, lang)}
    assert say(alert) == "Attenzione, temperatura olio in arco giallo, 110"


@pytest.mark.parametrize("tts", ["", "   ", None, 3])
def test_empty_tts_is_silence(tts):
    """The RB-01 switch is off, or the sender asked for silence."""
    assert say({"Type": EMS_RED, "Title": "OILAVG red 120", "Tts": tts}) is None


def test_own_tts_is_spoken_as_is():
    alert = {"Type": INFO, "Title": "Oil temp", "Tts": " Warning: Oil temperature in yellow arc "}
    assert say(alert) == "Warning: Oil temperature in yellow arc"
    # Even on a rule alert: the sender chose the words
    assert say({"Type": EMS_YELLOW, "Title": "OILAVG yellow 110", "Tts": "Olio caldo"}) == "Olio caldo"


def test_type_sentence():
    assert say({"Type": TERRAIN, "Title": "", "Tts": default_tts(TERRAIN)}) == "Terreno, cabra"
    assert say({"Type": TERRAIN, "Title": ""}) == "Terreno, cabra"


def test_type_sentence_comes_before_the_rule():
    """A rule with its own mapping row (EVENT_TYPE_ICINGCARB_RED) gets that row's sentence, not 'arco rosso, 75'."""
    alert = {"Type": type_of("EVENT_TYPE_ICINGCARB_RED"), "Title": "ICINGCARB red 75"}
    assert say(alert) == SPEECH["types"]["EVENT_TYPE_ICINGCARB_RED"]


def test_rule_template_override():
    assert say({"Type": EMS_RED, "Title": "UNDERVOLTAGE red 1"}) == "Pericolo, sottotensione"


@pytest.mark.parametrize("alert", [
    {"Type": HEIGHT, "Title": "", "Tts": default_tts(HEIGHT)},  # RB-01 default without a sentence
    {"Type": HEIGHT, "Title": ""},                               # no Tts, no sentence
    {"Type": EMS_YELLOW, "Title": "NOSUCHRULE yellow 3"},       # not a rule of the rules file
    {"Type": EMS_YELLOW, "Title": "OILAVG green 90"},           # rules never raise green
    {"Type": 999, "Title": "OILAVG"},
    "not an alert",
])
def test_silent(alert):
    assert say(alert) is None


def test_bad_template_is_silent():
    speech = {"rule_templates": {"yellow": "{labl}"}, "rule_labels": {}}
    assert alert_text({"Type": EMS_YELLOW, "Title": "OILAVG yellow 110"}, speech, RULE_NAMES, MAPPING) is None


def test_priority():
    assert alert_priority({"Type": EMS_RED, "Title": "OILAVG red 120"}, RULE_NAMES, MAPPING) == alerts.PRIORITY_RED
    assert alert_priority({"Type": EMS_YELLOW, "Title": "OILAVG yellow 110"}, RULE_NAMES, MAPPING) == alerts.PRIORITY_YELLOW
    assert alert_priority({"Type": TERRAIN}, RULE_NAMES, MAPPING) == alerts.PRIORITY_RED
    assert alert_priority({"Type": INFO}, RULE_NAMES, MAPPING) == alerts.PRIORITY_OTHER


def test_load_mapping_from_rb_dir(tmp_path):
    (tmp_path / "alertsMapping.json").write_text(json.dumps(MAPPING))
    assert load_mapping(str(tmp_path)) == MAPPING
    assert load_mapping(str(tmp_path / "missing")) == {}


# --- Queue ----------------------------------------------------------------------------------

class Clock:
    def __init__(self):
        self.now = 100.0

    def __call__(self):
        return self.now


def speaker(clock=None):
    return AlertSpeaker("http://127.0.0.1:1", SPEECH, RULE_NAMES, MAPPING, clock=clock or Clock())


def test_red_before_yellow_before_the_rest_then_oldest():
    s = speaker()
    s.offer({"Id": 1, "Type": INFO, "Tts": "info"})
    s.offer({"Id": 2, "Type": EMS_YELLOW, "Title": "OILAVG yellow 110"})
    s.offer({"Id": 3, "Type": EMS_RED, "Title": "CHTMAX red 230"})
    s.offer({"Id": 4, "Type": EMS_RED, "Title": "OILAVG red 120"})
    assert [s.next().alert["Id"] for _ in range(4)] == [3, 4, 2, 1]
    assert s.next() is None


def test_silent_alerts_and_repeated_ids_are_not_queued():
    s = speaker()
    assert not s.offer({"Id": 1, "Type": EMS_RED, "Title": "OILAVG red 120", "Tts": ""})
    assert s.offer({"Id": 2, "Type": EMS_RED, "Title": "OILAVG red 120"})
    assert not s.offer({"Id": 2, "Type": EMS_RED, "Title": "OILAVG red 120"})
    assert s.pending == 1


def test_old_alerts_are_dropped():
    clock = Clock()
    s = speaker(clock)
    s.offer({"Id": 1, "Type": EMS_RED, "Title": "OILAVG red 120"})
    clock.now += SPEECH["max_age_s"] + 1
    s.offer({"Id": 2, "Type": EMS_YELLOW, "Title": "OILAVG yellow 110"})
    assert s.next().alert["Id"] == 2
    assert s.next() is None


def test_full_queue_drops_the_lowest_priority():
    s = speaker()
    s.offer({"Id": 0, "Type": INFO, "Tts": "info"})
    for i in range(1, alerts.QUEUE_MAX + 1):
        s.offer({"Id": i, "Type": EMS_RED, "Title": "OILAVG red 120"})
    assert s.pending == alerts.QUEUE_MAX
    assert all(s.next().alert["Id"] != 0 for _ in range(alerts.QUEUE_MAX))


def test_quiet_and_age_come_from_the_case_file():
    s = speaker()
    assert s.quiet_s == SPEECH["quiet_s"] and s.max_age_s == SPEECH["max_age_s"]


# --- WebSocket ------------------------------------------------------------------------------

def test_follows_alerts_websocket():
    server = FakeBridgeWS()
    s = AlertSpeaker(f"http://127.0.0.1:{server.port}", SPEECH, RULE_NAMES, MAPPING)
    try:
        s.start()
        assert server.accepted.wait(5)
        assert b"GET /alerts HTTP/1.1" in server.request
        server.send(0x1, json.dumps({"Id": 7, "Type": EMS_YELLOW, "Title": "OILAVG yellow 110",
                                     "Active": True, "Tts": default_tts(EMS_YELLOW)}).encode())
        server.send(0x1, b"not json")
        server.send(0x1, json.dumps({"Id": 8, "Type": INFO, "Tts": "Hello pilot"}).encode())
        done = threading.Event()
        for _ in range(50):
            if s.pending == 2:
                done.set()
                break
            done.wait(0.1)
        assert done.is_set()
        assert s.next().text == "Attenzione, temperatura olio in arco giallo, 110"
        assert s.next().text == "Hello pilot"
    finally:
        s.stop()
        server.close()


# --- Case files -----------------------------------------------------------------------------

def template_fields(template):
    return {name for _, name, _, _ in string.Formatter().parse(template) if name is not None}


@pytest.mark.parametrize("lang", LANGUAGES)
def test_alert_speech_structure(lang):
    reference, speech = SPEECH, load_cases(lang)["alert_speech"]
    assert set(speech) == set(reference)
    for key in ("rule_templates", "rule_labels", "types"):
        assert set(speech[key]) == set(reference[key]), key
    for key in ("enabled", "max_age_s", "quiet_s"):
        assert speech[key] == reference[key], key


@pytest.mark.parametrize("lang", LANGUAGES)
def test_alert_speech_templates(lang):
    speech = load_cases(lang)["alert_speech"]
    for key, template in speech["rule_templates"].items():
        assert template_fields(template) <= {"label", "value"}, f"{key}: {template!r}"
        assert template_fields(template) == template_fields(SPEECH["rule_templates"][key]), key
        template.format(label="x", value=1)
        color = key.rsplit("_", 1)[-1]
        assert color in ("yellow", "red"), key
        if "_" in key:
            assert key.rsplit("_", 1)[0] in RULE_NAMES, key
    assert {"yellow", "red"} <= set(speech["rule_templates"])


@pytest.mark.parametrize("lang", LANGUAGES)
def test_alert_rule_labels(lang):
    """Every rule that raises alerts on the RB-01 has a spoken label."""
    labels = load_cases(lang)["alert_speech"]["rule_labels"]
    for rule in json.loads(RULES.read_text())["rules"]:
        if rule.get("alert", True):
            assert labels.get(rule["name"]), rule["name"]
    assert set(labels) <= RULE_NAMES


@pytest.mark.parametrize("lang", LANGUAGES)
def test_alert_types_exist(lang):
    ids = {row["Id"] for row in MAPPING["en-US"]}
    for ident, sentence in load_cases(lang)["alert_speech"]["types"].items():
        assert ident in ids and sentence.strip(), ident


# Rows of alertsMapping.json that need no sentence of their own
NO_SENTENCE = {
    # Spoken from the engine rule in the Title, which "types" would hide
    "EVENT_TYPE_EMS_RULE_YELLOW", "EVENT_TYPE_EMS_RULE_RED",
    # Heights: a queued one would be spoken too late. Their sender sets "Tts": "", and the RB-01 plays them
    *(f"EVENT_TYPE_RALT_{height}" for height in (500, 200, 100, 50, 40, 30, 20, 10, "MINIMUMS")),
}


@pytest.mark.parametrize("lang", LANGUAGES)
def test_every_alert_has_a_sentence(lang):
    """The RB-01 display stays silent for an alert it expects the voice to speak: without a sentence
    here nobody announces it."""
    ids = {row["Id"] for row in MAPPING["en-US"]}
    assert NO_SENTENCE <= ids
    assert ids - set(load_cases(lang)["alert_speech"]["types"]) == NO_SENTENCE


# --- Contract with roastbeef (when checked out next to rbvoice) -------------------------------

needs_roastbeef = pytest.mark.skipif(not (ROASTBEEF / "main" / "ems.go").exists(),
                                     reason="../roastbeef not checked out")


@needs_roastbeef
def test_ems_title_format_matches():
    """alerts.RULE_TITLE parses the Title main/ems.go writes for a rule alert."""
    source = (ROASTBEEF / "main" / "ems.go").read_text(encoding="utf-8")
    assert re.search(r'Title:\s*fmt\.Sprintf\("%s %s %\.0f",\s*rule\.Name,\s*color,\s*value\)', source), \
        "main/ems.go changed the rule alert Title: update alerts.RULE_TITLE"


@needs_roastbeef
def test_mapping_fixture_matches_roastbeef():
    source = json.loads((ROASTBEEF / "web" / "settings" / "alertsMapping.json").read_text(encoding="utf-8"))
    assert [r["Id"] for r in source["en-US"]] == [r["Id"] for r in MAPPING["en-US"]], \
        "copy roastbeef web/settings/alertsMapping.json to tests/fixtures/"


@pytest.mark.parametrize("alert, spoken", [
    # Captured from the roastbeef build with Alerts_Tts (2026-12-10): POST /alert with a Tts
    ({"Id": 16573942, "Type": 1, "Title": "posted", "Timestamp": "2026-12-10T16:57:39.415196961+01:00",
      "TimestampEnd": "2026-12-10T16:57:39.415196961+01:00", "Active": False, "ActiveSeconds": 0,
      "Tts": "Fuel below ten litres"}, "Fuel below ten litres"),
    # POST without Tts: the en-US row Text, the RB-01 default, with the Italian sentence for type 1
    ({"Id": 16573943, "Type": 1, "Title": "posted", "Active": False, "Tts": "Info"}, "Informazione, guarda il display"),
    # POST with "" or Alerts_Tts off
    ({"Id": 16573944, "Type": 1, "Title": "posted", "Active": False, "Tts": ""}, None),
    ({"Id": 0, "Type": 7, "Title": "Startup", "Active": False, "Tts": "System up and running"},
     "Sistema avviato e funzionante"),
])
def test_rb01_payloads(alert, spoken):
    assert say(alert) == spoken
