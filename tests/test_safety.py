"""
What the voice must never do, in every language, against the fake RB-01 of conftest.py:

- speak a flight value that is missing, old or a "no data" number;
- write the radio when the pilot only asked, or when it is not clear that it was an order;
- start or stop something whose name is not in the same sentence.
"""
import copy
import re

import pytest

import assistant
from conftest import FIXTURE, LANGUAGES, config_for, load_cases

WAKE = {"it": "computer", "en": "computer", "fr": "ordinateur", "es": "ordenador", "de": "computer"}
NO_DATA = 3276.7
NEVER = "0001-01-01T00:00:00Z"
OLD = "0001-01-01T00:08:20Z"  # the clock of the fixture is 00:08:44.8
SITUATION = FIXTURE["/getSituation"]


def say(rb, lang, text, ctx=None, config=None):
    config = config or config_for(lang, rb)
    ctx = ctx or assistant.SessionContext()
    reply, nlu = assistant.route_utterance(f"{WAKE[lang]} {text}", ctx, config)
    return reply, nlu, config


def topic(component, parameter):
    ctx = assistant.SessionContext()
    ctx.Context.update(last_component=component, last_parameter=parameter)
    return ctx


def written(rb):
    """Every request that changes something on the RB-01."""
    return [(method, path) for method, path, _ in rb.requests if method != "GET"]


def cases(phrases):
    return [pytest.param(lang, p, id=f"{lang}: {p}") for lang, ps in phrases.items() for p in ps]


def ask(rb, lang, parameter):
    """The answer about one flight value: a question that keeps the topic "parameter"."""
    question = next(t for t in load_cases(lang)["actions"]["GET"]
                    if re.fullmatch(r"\w+", t) and t not in load_cases(lang)["skip_words"])
    return say(rb, lang, question, topic("situation", parameter))[0]


# V1: flight values

NO_FIX = {"GPSFixQuality": 0}
NO_FIX_ZERO = {"GPSFixQuality": 0, "GPSLatitude": 0, "GPSLongitude": 0, "GPSAltitudeMSL": 0, "GPSSatellites": 0}
GPS_FIELDS = ["GPSAltitudeMSL", "GPSSatellites", "GPSLatitude", "GPSLongitude", "GPSVerticalSpeed", "GPSTrueCourse",
              "GPSTurnRate", "GPSGroundSpeed"]
UNAVAILABLE = [
    *[(f, NO_FIX) for f in GPS_FIELDS],
    ("GPSAltitudeMSL", NO_FIX_ZERO),
    *[(f, {"GPSLastFixLocalTime": OLD}) for f in GPS_FIELDS],
    ("GPSGroundSpeed", {"GPSLastGroundTrackTime": OLD}),
    ("GPSTrueCourse", {"GPSLastGroundTrackTime": OLD}),
    ("GPSTrueCourse", {"GPSGroundSpeed": 1}),  # RB-01 stops updating the track when almost still
    ("GPSTime", {"GPSTime": NEVER}),
    ("GPSTime", {"GPSLastGPSTimeStratuxTime": OLD}),
    *[(f, {f: NO_DATA}) for f in ("AHRSMagHeading", "AHRSGyroHeading", "AHRSPitch", "AHRSRoll", "AHRSSlipSkid",
                                  "AHRSTurnRate", "AHRSGLoad", "AHRSGLoadMin")],
    ("AHRSMagHeading", {"AHRSMagHeading": -NO_DATA}),
    ("AHRSGLoadMax", {"AHRSGLoadMin": NO_DATA, "AHRSGLoadMax": 0}),
    ("attitude", {"AHRSPitch": NO_DATA}),
    ("attitude", {"AHRSRoll": NO_DATA}),
    ("attitude", {"AHRSLastAttitudeTime": OLD}),
    ("AHRSPitch", {"AHRSLastAttitudeTime": NEVER}),
    ("AHRSRoll", {"AHRSLastAttitudeTime": OLD}),
    ("BaroPressureAltitude", {"BaroLastMeasurementTime": OLD}),
    ("BaroPressureAltitude", {"BaroLastMeasurementTime": NEVER, "BaroPressureAltitude": 0}),
    ("BaroPressureAltitude", {"BaroSourceType": 0}),
    ("BaroPressureAltitude", {"BaroSourceType": 4}),  # estimated from the traffic: the HMI shows NO BARO
    ("BaroPressureAltitude", {"BaroPressureAltitude": 99999}),
    ("BaroVerticalSpeed", {"BaroLastMeasurementTime": OLD}),
    ("BaroVerticalSpeed", {"BaroVerticalSpeed": 99999}),
    ("BaroVerticalSpeed", {"BaroSourceType": 3}),  # $PGRMZ has an altitude only
    ("AHRSMagHeading", {"AHRSMagHeading": None}),
    ("GPSAltitudeMSL", {"GPSAltitudeMSL": None}),
]


@pytest.mark.parametrize("lang", LANGUAGES)
@pytest.mark.parametrize("parameter, changes", UNAVAILABLE, ids=[f"{p} {c}" for p, c in UNAVAILABLE])
def test_value_not_available(rb, lang, parameter, changes):
    rb.data["/getSituation"].update({"GPSGroundSpeed": 90, **changes})
    reply = ask(rb, lang, parameter)
    assert not re.search(r"\d", reply), reply
    assert reply == load_cases(lang)["answers"]["notAvailable"]


@pytest.mark.parametrize("lang", LANGUAGES)
@pytest.mark.parametrize("parameter", [p for p in load_cases("it")["components"]["situation"]["endpoints"]
                                       if p not in ("AHRSTurnRate", "AHRSGyroHeading")])  # no data in the capture
def test_good_value_is_spoken(rb, lang, parameter):
    rb.data["/getSituation"]["GPSGroundSpeed"] = 90
    assert re.search(r"\d", ask(rb, lang, parameter))


@pytest.mark.parametrize("parameter, value, spoken", [
    ("BaroPressureAltitude", 0, "0"), ("BaroVerticalSpeed", 0, "0"), ("AHRSMagHeading", 0, "0"), ("AHRSRoll", 0, "0"),
    # The "no data" number of the attitude is an ordinary altitude
    ("BaroPressureAltitude", NO_DATA, "3277"), ("GPSAltitudeMSL", NO_DATA, "3277"),
])
def test_real_value_is_not_refused(rb, parameter, value, spoken):
    rb.data["/getSituation"][parameter] = value
    assert spoken in ask(rb, "it", parameter)


def test_heading_without_attitude(rb):
    """The heading can have another source than the attitude: one missing does not hide the other."""
    rb.data["/getSituation"].update(AHRSLastAttitudeTime=NEVER, AHRSPitch=NO_DATA, AHRSRoll=NO_DATA, AHRSMagHeading=120)
    assert "120" in ask(rb, "it", "AHRSMagHeading")


@pytest.mark.parametrize("status", [None, {}, {"UptimeClock": "?"}])
def test_age_without_status_clock(rb, status):
    """Without the RB-01 clock the newest stamp is "now": one dead sensor is still found."""
    if status is None:
        del rb.data["/getStatus"]
    else:
        rb.data["/getStatus"] = status
    assert "546" in ask(rb, "it", "BaroPressureAltitude")
    rb.data["/getSituation"]["BaroLastMeasurementTime"] = OLD
    assert not re.search(r"\d", ask(rb, "it", "BaroPressureAltitude"))


def test_whole_situation_old(rb):
    """Every stamp stopped together: only the RB-01 clock tells."""
    rb.data["/getStatus"]["UptimeClock"] = "0001-01-01T00:09:30Z"
    for parameter in ("GPSAltitudeMSL", "BaroPressureAltitude", "AHRSPitch"):
        assert not re.search(r"\d", ask(rb, "it", parameter)), parameter


def test_situation_unreachable(rb):
    del rb.data["/getSituation"]
    assert ask(rb, "it", "BaroPressureAltitude") == load_cases("it")["answers"]["notAvailable"]


@pytest.mark.parametrize("lang", LANGUAGES)
@pytest.mark.parametrize("changes", [NO_FIX, NO_FIX_ZERO, {"GPSLastFixLocalTime": OLD}], ids=["no fix", "zero", "old"])
def test_no_distance_without_position(rb, lang, changes):
    """The distances from here: airfield, destination, traffic."""
    rb.data["/getSituation"].update(changes)
    answers = load_cases(lang)["answers"]
    question = {"it": "dimmi", "en": "which", "fr": "combien", "es": "dime", "de": "welche"}[lang]
    reply = say(rb, lang, question, topic("autopilot", "destination"))[0]
    assert reply.endswith(answers["autopilotNoGps"])
    assert say(rb, lang, question, topic("traffic", "traffic"))[0] == answers["autopilotNoGps"]
    find = {"it": "aeroporto", "en": "airport", "fr": "aéroport", "es": "aeropuerto", "de": "flughafen"}[lang]
    reply = say(rb, lang, f"{question} {find} lima india romeo zulu")[0]
    # What does not depend on the position is still told
    assert "118.100" in reply and answers["autopilotNoGps"] in reply
    airfield = next(a for a in FIXTURE["/settings/db.airfields.json"] if a.get("icao_code") == "LIRZ")
    assert set(re.findall(r"[\d.]*\d", reply)) == {"118.100", str(airfield["Ele"])}


@pytest.mark.parametrize("lang", LANGUAGES)
@pytest.mark.parametrize("changes", [{"GPSGroundSpeed": 0}, {"BaroLastMeasurementTime": OLD}], ids=["still", "baro"])
def test_traffic_without_direction(rb, lang, changes):
    """No own track, or no own altitude: the count and the distance only."""
    rb.data["/getSituation"].update({"GPSGroundSpeed": 90, "GPSTrueCourse": 40, **changes})
    config = config_for(lang, rb)
    ctx = assistant.SessionContext()
    reply = assistant.handle_traffic("", "traffic", "GET", "traffic", "", config, ctx)
    assert len(re.findall(r"\d+", reply)) == 2
    assert config["answers"]["trafficAbove"] not in reply and config["answers"]["trafficBelow"] not in reply


# V2: a question reads, an order writes. "perugia approach" is 125.600 in the fixture

QUESTIONS = {
    "it": ["dimmi la frequenza perugia approach", "dimmi la frequenza radio perugia approach",
           "qual è la frequenza radio di perugia approach", "frequenza radio perugia approach"],
    "en": ["what is the frequency of perugia approach", "tell me the radio frequency perugia approach",
           "frequency perugia approach", "find the frequency of perugia approach"],
    "fr": ["dis-moi la fréquence radio perugia approach", "quel est la fréquence radio de perugia approach",
           "fréquence radio perugia approach"],
    "es": ["dime la frecuencia radio perugia approach", "cuál es la frecuencia radio de perugia approach"],
    "de": ["sag mir die frequenz perugia approach", "was ist die funkfrequenz von perugia approach",
           "frequenz perugia approach"],
}
SET_QUESTIONS = {
    "it": ["dimmi la frequenza", "qual è la frequenza radio", "quale frequenza radio è impostata",
           "dimmi la frequenza impostata", "dimmi la frequenza radio attiva"],
    "en": ["what is the radio frequency", "which frequency is set", "tell me the active frequency",
           "what is the set frequency"],
    "fr": ["quel est la fréquence radio", "dis-moi la fréquence radio active"],
    "es": ["cuál es la frecuencia radio", "dime la frecuencia radio activa"],
    "de": ["was ist die funkfrequenz", "welche frequenz ist eingestellt", "welche frequenz ist gesetzt"],
}
# A number, or a verb that may also be something else: nothing is written
UNCLEAR = {
    "it": ["frequenza radio centodiciotto punto cinque", "dimmi la frequenza radio centodiciotto punto cinque",
           "frequenza radio impostata centodiciotto punto cinque", "cancella frequenza radio perugia approach",
           "non impostare la frequenza radio perugia approach", "frequenza radio avviata perugia approach"],
    "en": ["radio frequency one one eight decimal five", "is the radio frequency set to one one eight decimal five",
           "don't set radio frequency perugia approach", "delete radio frequency perugia approach"],
    "fr": ["fréquence radio un un huit point cinq", "ne pas régler fréquence radio perugia approach",
           "supprimer fréquence radio perugia approach"],
    "es": ["frecuencia radio activa uno uno ocho punto cinco", "borra frecuencia radio perugia approach",
           "frecuencia radio uno uno ocho punto cinco"],
    "de": ["frequenz eins eins acht komma fünf", "ist die frequenz eins eins acht komma fünf eingestellt",
           "lösche frequenz perugia approach"],
}
ORDERS = {
    "it": ["imposta frequenza radio", "metti la frequenza radio", "inserisci frequenza radio", "configura frequenza radio",
           "cambia frequenza radio", "seleziona frequenza radio"],
    "en": ["set radio frequency", "set frequency", "tune radio frequency", "put the radio frequency on",
           "change frequency to", "please set the frequency to"],
    "fr": ["régler fréquence radio", "mettre la fréquence radio", "mets la fréquence radio", "règle la fréquence radio"],
    "es": ["fija frecuencia radio", "sintoniza frecuencia radio", "cambia la frecuencia radio"],
    "de": ["setze frequenz", "stelle die frequenz", "stell die funkfrequenz", "ändere die frequenz"],
}
NUMBER = {"it": "uno uno otto punto uno", "en": "one one eight decimal one", "fr": "un un huit point un",
          "es": "uno uno ocho punto uno", "de": "eins eins acht komma eins"}


@pytest.mark.parametrize("lang, spoken", cases(QUESTIONS))
def test_question_reads_the_station(rb, lang, spoken):
    reply, nlu, _ = say(rb, lang, spoken)
    assert written(rb) == []
    assert "125.600" in reply and "Perugia Approach" in reply
    assert nlu["action"]["value"] == "GET"
    assert not nlu["llm_candidate"]


@pytest.mark.parametrize("lang, spoken", cases(SET_QUESTIONS))
def test_question_reads_the_radio(rb, lang, spoken):
    reply, nlu, _ = say(rb, lang, spoken)
    assert written(rb) == []
    assert "130.000" in reply and "119.555" in reply
    assert reply.index("130.000") < reply.index("119.555"), "active first, then standby"


@pytest.mark.parametrize("lang, spoken", cases(UNCLEAR))
def test_unclear_does_not_write(rb, lang, spoken):
    reply, _, config = say(rb, lang, spoken)
    assert written(rb) == []
    assert reply
    assert reply != config["components"]["radio"]["endpoints"]["radio"]["reply_template"].format(
        FrequencyStandby="125.600", LabelStandby="Perugia Approach")


@pytest.mark.parametrize("lang, spoken", cases(ORDERS))
def test_order_writes_the_standby(rb, lang, spoken):
    for value, standby in (("perugia approach", ("125.600", "Perugia Approach")), (NUMBER[lang], ("118.100", None))):
        rb.reset()
        reply, nlu, _ = say(rb, lang, f"{spoken} {value}")
        assert written(rb) == [("POST", "/radio/0")], value
        [radio] = rb.calls("POST", "/radio/0")
        assert radio["FrequencyStandby"] == standby[0] and radio["FrequencyActive"] == "130.000"
        assert standby[1] in (None, radio["LabelStandby"])
        assert standby[0] in reply
        assert nlu["action"]["value"] == "SET" and not nlu["llm_candidate"]


@pytest.mark.xfail(strict=True, reason="known defect: the action matcher takes \"frecuencia\" for \"tendencia\" and "
                                       "removes it, so the airfield is told and the radio not written")
def test_spanish_pon_writes_the_standby(rb):
    say(rb, "es", "pon la frecuencia radio perugia approach")
    assert written(rb) == [("POST", "/radio/0")]


@pytest.mark.parametrize("lang", LANGUAGES)
def test_unknown_station_is_not_the_set_frequency(rb, lang):
    reply, _, config = say(rb, lang, QUESTIONS[lang][0].replace("perugia approach", "zanzibar"))
    assert reply == config["answers"]["radioNotFound"]


@pytest.mark.parametrize("radios", [[], [{**FIXTURE["/radio"][0], "FrequencyActive": ""}]], ids=["none", "empty"])
def test_no_radio_to_read(rb, radios):
    rb.data["/radio"] = radios
    assert say(rb, "it", "dimmi la frequenza")[0] == load_cases("it")["answers"]["notAvailable"]


# V3: an order needs its object in the same sentence

VERBS = [(lang, action, verb) for lang in LANGUAGES for action in ("SET", "DEL")
         for verb in load_cases(lang)["actions"][action]]
VERBS += [("en", "SET", "go"), ("it", "SET", "avvia adesso"), ("it", "DEL", "ferma tutto"), ("it", "DEL", "stop subito"),
          ("en", "SET", "start it now"), ("en", "DEL", "stop it"), ("en", "DEL", "stop now please"),
          ("fr", "SET", "lancer maintenant"), ("fr", "DEL", "arrêter tout"), ("es", "SET", "inicia ahora"),
          ("es", "DEL", "para ya"), ("de", "SET", "starte jetzt"), ("de", "DEL", "stopp sofort")]


@pytest.mark.parametrize("component, parameter", [("autopilot", "destination"), ("timers", "timer"), ("radio", "radio"),
                                                  ("display", "heading"), ("situation", "GPSAltitudeMSL")])
@pytest.mark.parametrize("lang, action, verb", VERBS, ids=[f"{v[0]}: {v[2]}" for v in VERBS])
def test_verb_alone_does_nothing(rb, lang, action, verb, component, parameter):
    reply, nlu, config = say(rb, lang, verb, topic(component, parameter))
    assert written(rb) == []
    assert reply, "the pilot must hear that nothing was done"


def test_verb_alone_after_a_question(rb):
    ctx = assistant.SessionContext()
    say(rb, "it", "dimmi la destinazione", ctx)
    for verb in ("avvia", "stop"):
        reply, nlu, config = say(rb, "it", verb, ctx)
        assert (reply, nlu["route"], nlu["llm_candidate"]) == (config["answers"]["didnotget"], "didnotget", False)
    assert written(rb) == []
    # The topic is kept for the next question
    assert "Perugia" in say(rb, "it", "dimmi", ctx)[0]


@pytest.mark.parametrize("lang, start, stop", [
    ("it", "avvia autopilota", "stop autopilota"), ("en", "engage autopilot", "stop autopilot"),
    ("fr", "lancer destination", "arrêter pilote automatique"), ("es", "inicia destino", "desconecta piloto automático"),
    ("de", "starte autopilot", "stopp autopilot"),
])
def test_verb_with_the_word_still_works(rb, lang, start, stop):
    say(rb, lang, start)
    assert written(rb) == [("PUT", "/autopilot")]
    rb.reset()
    say(rb, lang, stop)
    assert written(rb) == [("DELETE", "/autopilot")]


@pytest.mark.parametrize("lang, start", [("it", "avvia il timer"), ("en", "start the timer"), ("fr", "lancer le timer"),
                                         ("es", "inicia el temporizador"), ("de", "starte den timer")])
def test_timer_order_still_works(rb, lang, start):
    say(rb, lang, start)
    assert written(rb) == [("POST", "/timers")]


def test_question_still_follows_the_topic(rb):
    ctx = assistant.SessionContext()
    say(rb, "it", "dimmi la destinazione", ctx)
    assert "Perugia" in say(rb, "it", "quanto", ctx)[0]


# An OTA package never replaces the case files of a unit: the new code runs with the old ones

def old_config(lang, rb):
    config = config_for(lang, rb)
    del config["answers"]["notAvailable"]
    radio = config["components"]["radio"]
    for key in ("order_words", "state_words"):
        del radio[key]
    for component, parameter in (("radio", "radio"), ("airfields", "find"), ("traffic", "traffic")):
        endpoint = config["components"][component]["endpoints"][parameter]
        for key in [k for k in endpoint if k.startswith("reply_template_")]:
            del endpoint[key]
    return config


@pytest.mark.parametrize("lang", LANGUAGES)
def test_old_case_file(rb, lang):
    config = old_config(lang, rb)
    rb.data["/getSituation"].update(copy.deepcopy(NO_FIX))
    question = QUESTIONS[lang][0]
    reply = say(rb, lang, question, topic("situation", "GPSAltitudeMSL"), config)[0]
    assert "125.600" in reply and written(rb) == []
    reply = say(rb, lang, SET_QUESTIONS[lang][0], config=config)[0]
    assert "130.000" in reply and "119.555" in reply
    ctx = topic("situation", "GPSAltitudeMSL")
    word = {"it": "quanto", "en": "which", "fr": "combien", "es": "dime", "de": "welche"}[lang]
    assert say(rb, lang, word, ctx, config)[0] == load_cases(lang)["answers"]["notAvailable"]
    assert assistant.handle_traffic("", "traffic", "GET", "traffic", "", config, assistant.SessionContext())
    reply = assistant.handle_airfields("", "airfields", "GET", "find", "perugia", config, assistant.SessionContext())
    assert reply.endswith(config["answers"]["autopilotNoGps"])
    say(rb, lang, f"{ORDERS[lang][0]} perugia approach", config=config)
    assert written(rb) == [("POST", "/radio/0")]
