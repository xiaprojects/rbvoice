"""
rbllm_client.py against the fake rb-llm and the fake RB-01 of conftest.py: the health, the
whitelisted snapshot, the request, and every answer that must not be spoken.
"""
import json
import time

import pytest

import assistant
import rbllm_client
from conftest import FIXTURE, ROOT, RULES

AIRFIELDS = FIXTURE["/settings/db.airfields.json"]
NLU = {"version": 1, "aliases": "computer che tempo fa domani", "skip": "computer tempo fa domani",
       "wake": {"word": "computer", "score": 1.0, "triggered": False},
       "action": {"value": "GET", "phrase": "", "score": 0.0},
       "match": {"component": "autopilot", "parameter": "destination", "score": 1.2, "from_context": False,
                 "leftover": ["fa", "domani"]},
       "route": "internal", "llm_candidate": True}


@pytest.fixture
def client(rb, llm, tmp_path):
    (tmp_path / "db.airfields.json").write_text(json.dumps(AIRFIELDS))
    c = rbllm_client.RbLlmClient(llm.url, "it", rb.url, str(tmp_path), deadline_s=5, rules_path=str(RULES))
    assert c.check_health()
    return c


def ask(client, text="computer che tempo fa domani", history=()):
    return client.ask(text, NLU, {"last_component": "situation", "last_parameter": "GPSAltitudeMSL"}, list(history))


def test_whitelist_file_is_the_default():
    """make install ships the file; without it the same values are sent."""
    assert rbllm_client.load_whitelist(str(ROOT / "rbvoice-llm-whitelist.json")) == rbllm_client.DEFAULT_WHITELIST
    assert rbllm_client.load_whitelist("/nonexistent/whitelist.json") is rbllm_client.DEFAULT_WHITELIST


def test_whitelisted_fields_exist():
    """A misspelt field is silently never sent: every one must be a field the RB-01 answers."""
    for endpoint, fields in rbllm_client.DEFAULT_WHITELIST["endpoints"].items():
        sample = FIXTURE[endpoint][0] if isinstance(FIXTURE[endpoint], list) else FIXTURE[endpoint]
        assert set(fields) <= set(sample), endpoint
    airfield_keys = set().union(*AIRFIELDS) | {"icao_code"}  # icao_code: in the real db, not in the fixture
    assert set(rbllm_client.DEFAULT_WHITELIST["airfields"]["fields"]) <= airfield_keys


def test_filter_snapshot():
    snapshot = rbllm_client.filter_snapshot(FIXTURE, rbllm_client.DEFAULT_WHITELIST)
    assert set(snapshot) == {"/getSituation", "/getEMS", "/radio", "/getTraffic", "/settings/db.airfields.json"}
    assert "AHRSAccX" not in snapshot["/getSituation"] and "GPSLatitude" in snapshot["/getSituation"]
    assert set(snapshot["/radio"][0]) == {"FrequencyActive", "FrequencyStandby", "LabelActive", "LabelStandby"}
    sit = FIXTURE["/getSituation"]
    distances = [assistant.gps_distance_bearing(sit["GPSLatitude"], sit["GPSLongitude"], a["Lat"], a["Lon"])[0]
                 for a in snapshot["/settings/db.airfields.json"]]
    assert len(distances) == 5 and distances == sorted(distances)
    assert set(snapshot["/settings/db.airfields.json"][0]) <= set(rbllm_client.DEFAULT_WHITELIST["airfields"]["fields"])


def test_filter_snapshot_trims():
    whitelist = {"endpoints": {"/getEMS": ["cht1", "cht2"]}, "airfields": {"max": 0}}
    assert rbllm_client.filter_snapshot(FIXTURE, whitelist) == {"/getEMS": {"cht1": FIXTURE["/getEMS"]["cht1"],
                                                                            "cht2": FIXTURE["/getEMS"]["cht2"]}}


def test_no_airfields_without_position():
    raw = dict(FIXTURE, **{"/getSituation": dict(FIXTURE["/getSituation"], GPSLatitude=0, GPSLongitude=0)})
    assert "/settings/db.airfields.json" not in rbllm_client.filter_snapshot(raw, rbllm_client.DEFAULT_WHITELIST)


def test_health(llm, rb):
    c = rbllm_client.RbLlmClient(llm.url, "it", rb.url)
    llm.health = {"status": "loading"}
    assert not c.check_health()
    llm.health = {"status": "degraded"}
    assert c.check_health()
    assert not rbllm_client.RbLlmClient("http://127.0.0.1:9", "it", rb.url).check_health()


def test_ask(client, llm, rb):
    result = ask(client)
    assert result.answer == "Quota 2500 piedi."
    assert result.log["spoken"] and result.log["status"] == "ok" and result.log["context_sent"]
    assert result.log["display"] == "Quota 2500 piedi." and result.log["ungrounded"] == []
    [request] = llm.requests
    assert (request["protocol"], request["lang"], request["text"]) == ("rb-llm/1", "it", "computer che tempo fa domani")
    assert request["options"] == {"deadline_ms": 5000}
    assert request["session_id"] == client.session_id
    assert "AHRSAccX" not in request["aircraft_status"]["/getSituation"]
    assert ("GET", "/getEMS", None) in rb.requests


def test_old_rb_llm_refuses_context(client, llm):
    """An rb-llm from before the ask context answers 400: ask again without it, and stop sending it."""
    llm.accepts_context = False
    result = ask(client)
    assert result.answer == "Quota 2500 piedi." and not result.log["context_sent"]
    assert ["context" in r for r in llm.requests] == [True, False]
    ask(client)
    assert "context" not in llm.requests[-1] and len(llm.requests) == 3


def test_ask_with_context(client, llm):
    history = [{"role": "user", "content": "computer dimmi la quota", "timestamp": "1"},
               {"role": "assistant", "content": "quota 2500 piedi", "timestamp": "2"},
               {"role": "user", "content": "computer che tempo fa domani", "timestamp": "3"}]
    ask(client, history=history)
    context = llm.requests[0]["context"]
    assert context["history"] == [{"role": "user", "text": "computer dimmi la quota"},
                                  {"role": "assistant", "text": "quota 2500 piedi"}]
    assert context["keyword_guess"]["leftover"] == ["fa", "domani"]
    assert context["session"] == {"last_component": "situation", "last_parameter": "GPSAltitudeMSL"}
    assert context["wake_word"] == "computer"
    rules = context["known"]["engine_rules"]
    assert rules and all(r["color"] != "OFF" and r["value"] not in (0, -9999999) for r in rules)


def test_engine_rules_drop_non_readings():
    """OFF and sentinel rules have nothing to say; a zero is a sensor not connected (BATTERY RED 0)."""
    rules = rbllm_client.engine_rules(str(RULES), {"cht1": 150, "cht2": 160, "cht4": 200})
    names = {r["rule"] for r in rules}
    assert "CHTMAX" in names and "BATTERY" not in names and "RPMMAX" not in names
    assert next(r for r in rules if r["rule"] == "CHTAVG")["probe"] is None


@pytest.mark.parametrize("answer, reason", [
    (lambda r: dict(FakeOk(r), status="refused"), "status refused"),
    (lambda r: dict(FakeOk(r), status="no_data"), "status no_data"),
    (lambda r: dict(FakeOk(r), status="error", answer=None), "status error"),
    (lambda r: dict(FakeOk(r), answer={"speak": "  ", "lang": "it"}), "status ok"),
    (lambda r: FakeOk(r, ungrounded=[34.6]), "ungrounded numbers"),
    (lambda r: FakeOk(r, warnings=["numbers not found in aircraft status: 34.6"]), "ungrounded numbers"),
    (lambda r: dict(FakeOk(r), request_id="another"), "answer for another request"),
], ids=["refused", "no_data", "error", "empty", "ungrounded", "ungrounded warning", "other request"])
def test_answers_not_spoken(client, llm, answer, reason):
    llm.answer = answer
    result = ask(client)
    assert result.answer is None and not result.log["spoken"]
    assert result.log["reason"] == reason


def test_refusal_retry_warning_is_spoken(client, llm):
    llm.answer = lambda r: FakeOk(r, warnings=["first answer was a refusal; retried once"])
    assert ask(client).answer == "Quota 2500 piedi."


def test_timeout(client, llm):
    client.deadline_ms = rbllm_client.DEADLINE_MIN_MS
    llm.delay = 2.0
    t0 = time.monotonic()
    result = ask(client)
    assert result.answer is None and result.log["status"] == "timeout"
    assert time.monotonic() - t0 < 1.5


def test_unreachable(rb):
    c = rbllm_client.RbLlmClient("http://127.0.0.1:9", "it", rb.url)
    result = ask(c)
    assert result.answer is None and result.log["status"] == "unreachable"


def test_snapshot_without_rb01(llm):
    """An RB-01 that does not answer leaves the snapshot empty; rb-llm answers no_data itself."""
    c = rbllm_client.RbLlmClient(llm.url, "it", "http://127.0.0.1:9")
    ask(c)
    assert llm.requests[0]["aircraft_status"] == {}


def test_deadline_clamped(rb):
    assert rbllm_client.RbLlmClient("http://x", "it", rb.url, deadline_s=90).deadline_ms == 30000
    assert rbllm_client.RbLlmClient("http://x", "it", rb.url, deadline_s=0).deadline_ms == 200


def FakeOk(request, **kwargs):
    from conftest import FakeLLM
    return FakeLLM.ok(request, **kwargs)


def test_cancel(client, llm):
    import threading
    llm.delay = 3.0
    results = []
    thread = threading.Thread(target=lambda: results.append(ask(client)))
    thread.start()
    while not llm.running:
        time.sleep(0.01)
    [rid] = list(llm.running)
    assert client.cancel(rid)
    thread.join(timeout=2)
    [result] = results
    assert result.answer is None and result.log["status"] == "cancelled"
    assert result.log["reason"] == "dropped by the client"
    assert not client.cancel("unknown-request")
    assert not rbllm_client.RbLlmClient("http://127.0.0.1:9", "it", "").cancel("x")


# --- routing and the worker ----------------------------------------------------------------

CONFIG = {"answers": {"didnotget": "non ho capito"}}


def test_should_ask(client, llm):
    assert rbllm_client.should_ask(NLU, client)
    assert not rbllm_client.should_ask(dict(NLU, llm_candidate=False), client)
    assert not rbllm_client.should_ask(NLU, None)
    llm.health = {"status": "loading"}
    client.check_health()
    assert not rbllm_client.should_ask(NLU, client), "no beep while rb-llm is not ready"


def test_fallback_reply():
    """Without an rb-llm answer the pilot hears today's reply, or "didnotget": never silence after a beep."""
    assert rbllm_client.fallback_reply({"route": "internal"}, "quota 2500 piedi", CONFIG) == "quota 2500 piedi"
    assert rbllm_client.fallback_reply({"route": "didnotget"}, "non ho capito", CONFIG) == "non ho capito"
    assert rbllm_client.fallback_reply({"route": "error"}, "", CONFIG) == "non ho capito"


def wait_finished(worker, count=1, timeout=3.0):
    jobs, end = [], time.monotonic() + timeout
    while len(jobs) < count and time.monotonic() < end:
        jobs += worker.finished()
        time.sleep(0.01)
    return jobs


def test_worker_answers(client, llm):
    worker = rbllm_client.LlmWorker(client)
    entry = {"role": "user", "content": "computer che tempo fa domani"}
    job = worker.submit(entry["content"], NLU, {}, [entry], "non ho capito", entry)
    assert worker.pending
    [done] = wait_finished(worker)
    assert done is job and not job.cancelled and not worker.pending
    assert job.reply == "Quota 2500 piedi." and job.result.log["cancelled"] is False


def test_worker_falls_back(client, llm):
    llm.answer = lambda r: dict(FakeOk(r), status="refused")
    worker = rbllm_client.LlmWorker(client)
    worker.submit("computer che tempo fa domani", NLU, {}, [], "non ho capito")
    [job] = wait_finished(worker)
    assert job.result.answer is None and job.reply == "non ho capito"


def test_worker_cancel_tells_rb_llm(client, llm):
    """The pilot spoke again: the pending answer is dropped and rb-llm stops generating."""
    llm.delay = 3.0
    worker = rbllm_client.LlmWorker(client)
    t0 = time.monotonic()
    job = worker.submit("computer che tempo fa domani", NLU, {}, [], "non ho capito")
    while job.request_id is None or job.request_id not in llm.running:
        time.sleep(0.01)
    assert worker.cancel() is job and not worker.pending
    [done] = wait_finished(worker)
    assert done.cancelled and done.result.log["cancelled"] is True
    assert llm.cancels == [job.request_id]
    assert time.monotonic() - t0 < 2.0, "rb-llm freed at once, not at its deadline"
    assert worker.cancel() is None


def test_worker_newer_question_supersedes(client, llm):
    llm.delay = 1.0
    worker = rbllm_client.LlmWorker(client)
    first = worker.submit("computer che tempo fa domani", NLU, {}, [], "non ho capito")
    while first.request_id is None or first.request_id not in llm.running:
        time.sleep(0.01)
    second = worker.submit("computer abbiamo abbastanza carburante", NLU, {}, [], "non ho capito")
    jobs = wait_finished(worker, 2)
    assert {j.seq for j in jobs} == {first.seq, second.seq}
    assert first.cancelled and not second.cancelled
    assert second.reply == "Quota 2500 piedi."
    assert first.result.log["status"] in ("cancelled", "superseded")


def test_worker_cancel_before_sending(client, llm, monkeypatch):
    """Cancelled while the snapshot is taken: the question is never sent."""
    worker = rbllm_client.LlmWorker(client)
    original = client.raw_snapshot

    def slow_snapshot():
        worker.cancel()
        return original()
    monkeypatch.setattr(client, "raw_snapshot", slow_snapshot)
    worker.submit("computer che tempo fa domani", NLU, {}, [], "non ho capito")
    [job] = wait_finished(worker)
    assert job.cancelled and job.result.log["reason"] == "dropped before sending"
    assert llm.requests == []


def test_worker_copies_its_inputs(client, llm):
    """The audio loop keeps changing the session and the history while rb-llm works."""
    llm.delay = 0.3
    worker = rbllm_client.LlmWorker(client)
    session = {"last_component": "ems", "last_parameter": "cht"}
    history = [{"role": "user", "content": "computer dimmi la quota"}]
    worker.submit("computer e il quarto", NLU, session, history, "non ho capito")
    session["last_component"] = "radio"
    history.append({"role": "assistant", "content": "later"})
    wait_finished(worker)
    context = llm.requests[0]["context"]
    assert context["session"]["last_component"] == "ems"
    assert context["history"] == [{"role": "user", "text": "computer dimmi la quota"}]


def test_beep():
    pcm = rbllm_client.beep_pcm(22500)
    assert len(pcm) == 2 * int(22500 * 0.15)
    import array
    samples = array.array("h", pcm)
    assert samples[0] == 0 and max(samples) > 9000
