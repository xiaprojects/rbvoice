"""
Client of rb-llm (../rb-llm, protocol rb-llm/1): the LLM that answers what the keyword engine is
not sure about. See docs/llm-integration.md.

rbvoice never waits for rb-llm: a health thread polls GET /v1/health, and ask() is used only while
it reports ready or degraded. ask() sends POST /v1/ask with a whitelisted RB-01 snapshot taken at
the time of the question, and returns the text to speak, or None when the answer must not be
spoken (refused, no data, error, timeout, dropped, or a number rb-llm could not find in the facts).
The voice context goes with every question; an rb-llm too old to accept it refuses it once, and
from then on gets questions without it. cancel() frees rb-llm when the pilot moves on.

Only requests and the standard library: no new venv package on the RB.
"""
import json
import math
import os
import queue
import threading
import time
import uuid
from typing import Any, Callable, Dict, List, Optional, Tuple

import requests

from assistant import gps_distance_bearing

PROTOCOL = "rb-llm/1"
HEALTH_POLL_S = 30.0
HEALTH_TIMEOUT_S = 2.0
# Each RB-01 GET for the snapshot; the RB-01 is local, a slow one is left out rather than waited for
SNAPSHOT_TIMEOUT_S = 1.5
# /v1/ask accepts deadline_ms in [200, 30000]
DEADLINE_MIN_MS, DEADLINE_MAX_MS = 200, 30000
# The HTTP timeout is the deadline plus this: rb-llm answers "timeout" itself at the deadline
HTTP_GRACE_S = 0.3
# rb-llm's warning for numbers in the answer that are not in the facts it was shown; the response
# field "ungrounded" says the same, this text is for an rb-llm that predates it
UNGROUNDED_WARNING = "numbers not found in aircraft status"
# Error codes of an ask the client itself dropped (a newer question, /v1/cancel, a closed connection)
DROPPED_CODES = ("superseded", "cancelled")
CANCEL_TIMEOUT_S = 2.0
# Engine rules that are not readings: rbvoice's RuleEvaluator writes -9999999 for "not computed",
# and a zero value is a sensor not connected (a missing battery voltage would read BATTERY RED 0)
RULE_SENTINEL = 9999999
# /v1/ask accepts text up to 500 characters
MAX_TEXT = 500
# Exchanges of the conversation sent as context
HISTORY_TURNS = 6
AIRFIELDS_ENDPOINT = "/settings/db.airfields.json"

# Used when the whitelist file is missing: the fields rb-llm's status.py turns into facts
DEFAULT_WHITELIST: Dict[str, Any] = {
    "version": 1,
    "endpoints": {
        "/getSituation": [
            "GPSFixQuality", "GPSSatellites", "GPSHorizontalAccuracy", "GPSLatitude", "GPSLongitude",
            "GPSAltitudeMSL", "GPSGroundSpeed", "GPSTrueCourse", "GPSVerticalSpeed", "GPSTime",
            "AHRSMagHeading", "AHRSPitch", "AHRSRoll", "AHRSSlipSkid", "AHRSTurnRate",
            "AHRSGLoad", "AHRSGLoadMin", "AHRSGLoadMax",
            "BaroSourceType", "BaroPressureAltitude", "BaroVerticalSpeed", "BaroTemperature"],
        "/getEMS": [
            "enginerpm", "oiltemperature", "oilpressure",
            "cht1", "cht2", "cht3", "cht4", "egt1", "egt2", "egt3", "egt4",
            "fuelremaining", "fuel", "fuel1", "fuel2", "fuelpressure", "manifoldpressure",
            "batteryvoltage", "alternatorout", "amps", "coolanttemperature", "outsidetemperature"],
        "/radio": ["FrequencyActive", "FrequencyStandby", "LabelActive", "LabelStandby"],
        "/getTraffic": ["Tail", "Icao_addr", "Lat", "Lng", "Alt", "Speed", "Track", "OnGround", "Position_valid"],
    },
    "max_radios": 1,
    "max_traffic": 20,
    "airfields": {"max": 5,
                  "fields": ["name", "icao_code", "gps_code", "local_code", "ident", "Lat", "Lon", "Ele", "freq"]},
}


def load_whitelist(path: str) -> Dict[str, Any]:
    """The whitelist file, or DEFAULT_WHITELIST when it does not exist. A broken file raises:
    a builder who wrote one wants to know, rather than send values they meant to keep out."""
    if not path or not os.path.isfile(path):
        return DEFAULT_WHITELIST
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def keep_fields(value: Any, fields: List[str]) -> Any:
    """A dict reduced to fields; a list of dicts reduced item by item."""
    if isinstance(value, dict):
        return {k: value[k] for k in fields if k in value}
    if isinstance(value, list):
        return [keep_fields(item, fields) for item in value if isinstance(item, dict)]
    return None


def _number(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def nearest_airfields(airfields: List[dict], lat: float, lon: float, count: int) -> List[dict]:
    """The count airfields nearest to (lat, lon), nearest first."""
    located = [a for a in airfields if isinstance(a, dict) and _number(a.get("Lat")) and _number(a.get("Lon"))]
    located.sort(key=lambda a: gps_distance_bearing(lat, lon, a["Lat"], a["Lon"])[0])
    return located[:count]


def filter_snapshot(raw: Dict[str, Any], whitelist: Dict[str, Any]) -> Dict[str, Any]:
    """The snapshot rb-llm gets: whitelisted endpoints and fields only, lists capped, and the
    nearest airfields to the GPS position (none without a position)."""
    snapshot: Dict[str, Any] = {}
    for endpoint, fields in whitelist.get("endpoints", {}).items():
        if raw.get(endpoint) is not None:
            snapshot[endpoint] = keep_fields(raw[endpoint], fields)
    if "/radio" in snapshot:
        snapshot["/radio"] = snapshot["/radio"][:whitelist.get("max_radios", 1)]
    if "/getTraffic" in snapshot:
        snapshot["/getTraffic"] = snapshot["/getTraffic"][:whitelist.get("max_traffic", 20)]
    airfields = whitelist.get("airfields") or {}
    situation = raw.get("/getSituation") or {}
    lat, lon = situation.get("GPSLatitude"), situation.get("GPSLongitude")
    if airfields.get("max") and raw.get(AIRFIELDS_ENDPOINT) and _number(lat) and _number(lon) and (lat, lon) != (0, 0):
        nearest = nearest_airfields(raw[AIRFIELDS_ENDPOINT], lat, lon, airfields["max"])
        snapshot[AIRFIELDS_ENDPOINT] = keep_fields(nearest, airfields.get("fields", []))
    return snapshot


def engine_rules(rules_path: str, ems: Dict[str, Any]) -> List[dict]:
    """The colour-arc rules over the EMS values, as the EMS helper evaluates them, without the ones
    that are not readings (OFF, sentinel, zero); [] on any problem."""
    try:
        from RuleEvaluator import RuleEvaluator
        return [{"rule": r.rule_name, "probe": r.probe_name or None, "color": r.color.value, "value": r.result_value}
                for r in RuleEvaluator.from_file(rules_path).evaluate_rules(ems)
                if r.color.value != "OFF" and _number(r.result_value) and r.result_value != 0
                and abs(r.result_value) != RULE_SENTINEL]
    except Exception as e:  # the context is optional: never lose the question over it
        print(f"rb-llm: engine rules not evaluated: {e}")
        return []


class AskResult:
    """What ask() got. answer is the text to speak, or None; log is stored in vr_<ts>.json."""

    def __init__(self, answer: Optional[str], log: Dict[str, Any]):
        self.answer = answer
        self.log = log


class RbLlmClient:
    def __init__(self, url: str, lang: str, rb_url: str, rb_dir: str = "/boot/firmware/rb",
                 deadline_s: float = 30.0, whitelist: Optional[Dict[str, Any]] = None,
                 rules_path: str = "", session_id: Optional[str] = None,
                 http: Optional[requests.Session] = None):
        self.url = url.rstrip("/")
        self.lang = lang
        self.rb_url = rb_url.rstrip("/")
        self.rb_dir = rb_dir
        self.deadline_ms = max(DEADLINE_MIN_MS, min(DEADLINE_MAX_MS, int(deadline_s * 1000)))
        self.whitelist = whitelist if whitelist is not None else DEFAULT_WHITELIST
        self.rules_path = rules_path
        self.session_id = session_id or "rb08-" + time.strftime("%Y%m%d-%H%M%S")
        self.http = http or requests.Session()
        self.health: Dict[str, Any] = {}
        # An rb-llm from before the ask context refuses it (400): then it is no longer sent
        self.supports_context = True
        self._airfields: Optional[List[dict]] = None
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    # --- health ---------------------------------------------------------------------------

    @property
    def available(self) -> bool:
        return self.health.get("status") in ("ready", "degraded")

    def check_health(self) -> bool:
        """One poll of /v1/health. Never raises."""
        was = self.available
        try:
            r = self.http.get(self.url + "/v1/health", timeout=HEALTH_TIMEOUT_S)
            self.health = r.json() if r.ok else {"status": f"http {r.status_code}"}
        except (requests.RequestException, ValueError) as e:
            self.health = {"status": "unreachable", "error": str(e)}
        if self.available != was:
            print(f"rb-llm {self.url}: {self.health.get('status')}")
        return self.available

    def cancel(self, request_id: str) -> bool:
        """POST /v1/cancel: rb-llm stops generating at once. True when it cancelled; never raises."""
        try:
            r = self.http.post(self.url + "/v1/cancel", json={"protocol": PROTOCOL, "request_id": request_id},
                               timeout=CANCEL_TIMEOUT_S)
            return bool(r.ok and r.json().get("cancelled"))
        except (requests.RequestException, ValueError, AttributeError) as e:
            print(f"rb-llm: cancel {request_id}: {e}")
            return False

    def start(self) -> None:
        """Poll the health in the background, from now on."""
        def loop():
            while not self._stop.is_set():
                self.check_health()
                self._stop.wait(HEALTH_POLL_S)
        self._thread = threading.Thread(target=loop, name="rbllm-health", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    # --- request --------------------------------------------------------------------------

    def airfield_db(self) -> List[dict]:
        if self._airfields is None:
            try:
                with open(os.path.join(self.rb_dir, "db.airfields.json"), encoding="utf-8") as f:
                    self._airfields = json.load(f)
            except (OSError, ValueError) as e:
                print(f"rb-llm: no airfields for the snapshot: {e}")
                self._airfields = []
        return self._airfields

    def raw_snapshot(self) -> Dict[str, Any]:
        """The whitelisted RB-01 endpoints as they answer now; one that fails is left out."""
        raw: Dict[str, Any] = {}
        for endpoint in self.whitelist.get("endpoints", {}):
            try:
                r = self.http.get(self.rb_url + endpoint, timeout=SNAPSHOT_TIMEOUT_S)
                r.raise_for_status()
                raw[endpoint] = r.json()
            except (requests.RequestException, ValueError) as e:
                print(f"rb-llm: snapshot without {endpoint}: {e}")
        if (self.whitelist.get("airfields") or {}).get("max"):
            raw[AIRFIELDS_ENDPOINT] = self.airfield_db()
        return raw

    def build_context(self, text: str, nlu: Dict[str, Any], session: Dict[str, str], history: List[dict],
                      raw: Dict[str, Any]) -> Dict[str, Any]:
        """What the voice engine knows about this question (rb-llm/1.1 "context")."""
        match = nlu.get("match") or {}
        turns = [{"role": h["role"], "text": h["content"]} for h in history
                 if h.get("role") in ("user", "assistant") and h.get("content")]
        # rbvoice.py logs the question before asking: it travels as "text", not as history
        if turns and turns[-1] == {"role": "user", "text": text}:
            turns = turns[:-1]
        context: Dict[str, Any] = {
            "wake_word": (nlu.get("wake") or {}).get("word"),
            "triggered": (nlu.get("wake") or {}).get("triggered", False),
            "session": {"last_component": session.get("last_component") or None,
                        "last_parameter": session.get("last_parameter") or None},
            "keyword_guess": {"action": (nlu.get("action") or {}).get("value"),
                              "component": match.get("component"), "parameter": match.get("parameter"),
                              "score": match.get("score"), "from_context": match.get("from_context"),
                              "leftover": match.get("leftover", [])},
            "history": turns[-HISTORY_TURNS:],
        }
        if self.rules_path and isinstance(raw.get("/getEMS"), dict):
            context["known"] = {"engine_rules": engine_rules(self.rules_path, raw["/getEMS"])}
        return context

    def build_request(self, text: str, snapshot: Dict[str, Any], context: Dict[str, Any]) -> Dict[str, Any]:
        request = {
            "protocol": PROTOCOL,
            "request_id": str(uuid.uuid4()),
            "session_id": self.session_id,
            "lang": self.lang,
            "text": text.strip()[:MAX_TEXT],
            "aircraft_status": snapshot,
            "options": {"deadline_ms": self.deadline_ms},
        }
        if self.supports_context:
            request["context"] = context
        return request

    def ask(self, text: str, nlu: Dict[str, Any], session: Dict[str, str], history: List[dict],
            on_request: Optional[Callable[[Dict[str, Any]], None]] = None) -> AskResult:
        """Ask rb-llm. Never raises: every failure is an AskResult with answer None.
        on_request sees the request just before it is sent; returning False drops it unsent."""
        t0 = time.monotonic()
        log: Dict[str, Any] = {"request_id": None, "status": None, "spoken": False, "reason": None}
        try:
            raw = self.raw_snapshot()
            snapshot = filter_snapshot(raw, self.whitelist)
            context = self.build_context(text, nlu, session, history, raw)
            request = self.build_request(text, snapshot, context)
            log.update(request_id=request["request_id"],
                       snapshot_ms=round((time.monotonic() - t0) * 1000),
                       snapshot_bytes=len(json.dumps(snapshot)), context=context)
            if on_request and on_request(request) is False:
                log.update(status="cancelled", reason="dropped before sending")
                return self._done(None, log, t0)
            r = self.post_ask(request)
            if r.status_code == 400 and "context" in request and "context" in r.text:
                # An rb-llm from before the ask context: ask again without it, and stop sending it
                print("rb-llm refuses the ask context: sending questions without it")
                self.supports_context = False
                del request["context"]
                r = self.post_ask(request)
            log.update(http=r.status_code, context_sent="context" in request)
            body = r.json()
        except requests.Timeout:
            log.update(status="timeout", reason="no answer within the deadline")
            return self._done(None, log, t0)
        except (requests.RequestException, ValueError) as e:
            log.update(status="unreachable", reason=str(e))
            return self._done(None, log, t0)
        except Exception as e:  # a bug here must not cost the pilot the fallback reply
            log.update(status="client_error", reason=repr(e))
            return self._done(None, log, t0)

        answer_obj = body.get("answer") if isinstance(body.get("answer"), dict) else {}
        answer = answer_obj.get("speak")
        warnings = body.get("warnings") or []
        error = body.get("error") if isinstance(body.get("error"), dict) else {}
        log.update(status=body.get("status"), answer=answer, display=answer_obj.get("display"), warnings=warnings,
                   ungrounded=body.get("ungrounded"), facts_used=body.get("facts_used", []),
                   engine=body.get("engine"), error=error or None)
        if body.get("request_id") not in (None, log["request_id"]):
            log["reason"] = "answer for another request"
            return self._done(None, log, t0)
        if error.get("code") in DROPPED_CODES:
            log.update(status=error["code"], reason="dropped by the client")
            return self._done(None, log, t0)
        if body.get("status") != "ok" or not answer or not answer.strip():
            log["reason"] = f"status {body.get('status')}"
            return self._done(None, log, t0)
        if body.get("ungrounded") or any(str(w).startswith(UNGROUNDED_WARNING) for w in warnings):
            log["reason"] = "ungrounded numbers"
            return self._done(None, log, t0)
        log["spoken"] = True
        return self._done(answer.strip(), log, t0)

    def post_ask(self, request: Dict[str, Any]) -> requests.Response:
        return self.http.post(self.url + "/v1/ask", json=request, timeout=self.deadline_ms / 1000 + HTTP_GRACE_S)

    @staticmethod
    def _done(answer: Optional[str], log: Dict[str, Any], t0: float) -> AskResult:
        log["latency_ms"] = round((time.monotonic() - t0) * 1000)
        print(f"rb-llm {log.get('status')} in {log['latency_ms']} ms"
              + (f": {log['reason']}" if log.get("reason") else f": {answer!r}"))
        return AskResult(answer, log)


# --- routing and the background worker (used by rbvoice.py, testable without audio) ----------

def should_ask(nlu: Dict[str, Any], client: Optional[RbLlmClient]) -> bool:
    """Whether this utterance goes to rb-llm: a candidate (assistant.llm_candidate) and rb-llm ready."""
    return client is not None and client.available and bool(nlu.get("llm_candidate"))


def fallback_reply(nlu: Dict[str, Any], reply: str, config: Dict[str, Any]) -> str:
    """What the pilot hears when rb-llm gives no answer: today's reply when the keyword engine had one
    (rb-llm can only make RB-08 better), else "didnotget" (after a beep, never silence)."""
    if nlu.get("route") == "internal" and reply:
        return reply
    return config["answers"]["didnotget"]


class LlmJob:
    """One question handed to rb-llm. entry is the vr_<ts>.json user object it belongs to."""

    def __init__(self, seq: int, text: str, fallback: str, entry: Optional[dict] = None):
        self.seq = seq
        self.text = text
        self.fallback = fallback
        self.entry = entry
        self.request_id: Optional[str] = None
        self.cancelled = False
        self.result: Optional[AskResult] = None

    @property
    def reply(self) -> str:
        """The text to speak for a job that was not cancelled."""
        return (self.result.answer if self.result else None) or self.fallback


class LlmWorker:
    """Asks rb-llm in the background while rbvoice keeps listening. One question at a time: a new
    one, or cancel() (the pilot spoke again, push to talk), drops the pending one and tells rb-llm.
    finished() hands back every job that ended; only those not cancelled are to be spoken."""

    def __init__(self, client: RbLlmClient):
        self.client = client
        self._lock = threading.Lock()
        self._job: Optional[LlmJob] = None
        self._seq = 0
        self._finished: "queue.Queue[LlmJob]" = queue.Queue()

    @property
    def pending(self) -> bool:
        return self._job is not None

    def submit(self, text: str, nlu: Dict[str, Any], session: Dict[str, str], history: List[dict],
               fallback: str, entry: Optional[dict] = None) -> LlmJob:
        self.cancel()
        with self._lock:
            self._seq += 1
            job = LlmJob(self._seq, text, fallback, entry)
            self._job = job
        # Copies: the audio loop keeps appending to history and changing the session meanwhile
        args = (job, json.loads(json.dumps(nlu)), dict(session), [dict(h) for h in history])
        threading.Thread(target=self._run, args=args, name=f"rbllm-ask-{job.seq}", daemon=True).start()
        return job

    def _run(self, job: LlmJob, nlu: Dict[str, Any], session: Dict[str, str], history: List[dict]) -> None:
        def on_request(request: Dict[str, Any]) -> bool:
            job.request_id = request["request_id"]
            return not job.cancelled  # cancelled while the snapshot was taken: do not send
        job.result = self.client.ask(job.text, nlu, session, history, on_request=on_request)
        with self._lock:
            if self._job is job:
                self._job = None
        job.result.log["cancelled"] = job.cancelled
        self._finished.put(job)

    def cancel(self) -> Optional[LlmJob]:
        """Drop the pending question, if any; rb-llm is told in the background."""
        with self._lock:
            job, self._job = self._job, None
        if job is None:
            return None
        job.cancelled = True
        if job.request_id:
            threading.Thread(target=self.client.cancel, args=(job.request_id,), daemon=True).start()
        return job

    def finished(self) -> List[LlmJob]:
        jobs = []
        while True:
            try:
                jobs.append(self._finished.get_nowait())
            except queue.Empty:
                return jobs


def beep_pcm(rate: int, freq: float = 880.0, seconds: float = 0.15, volume: float = 0.3) -> bytes:
    """A short tone, S16LE mono at rate, with 10 ms fades so it does not click."""
    from array import array
    n = int(rate * seconds)
    fade = max(1, int(rate * 0.01))
    samples = array("h", (int(32767 * volume * min(1.0, i / fade, (n - i) / fade) * math.sin(2 * math.pi * freq * i / rate))
                          for i in range(n)))
    return samples.tobytes()
