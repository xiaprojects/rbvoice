"""nlu_report.py: replaying field logs through the NLU."""
import json
import os
import subprocess
import sys

import pytest

import nlu_report

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CASES = os.path.join(ROOT, "rbvoice-cases.it.json")


@pytest.fixture
def config():
    with open(CASES, encoding="utf-8") as f:
        config = json.load(f)
    config["base_url"] = nlu_report.CLOSED_PORT_URL
    return config


def write_log(folder, name, texts, llm=None):
    os.makedirs(folder, exist_ok=True)
    history = []
    for text in texts:
        history.append({"role": "user", "content": text, "timestamp": "20261025104305"})
        history.append({"role": "assistant", "content": "ok", "timestamp": "20261025104305"})
    if llm:
        history[0]["llm"] = llm
    path = os.path.join(folder, name)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(history, f)
    return path


def test_replay_classifies(tmp_path, config):
    path = write_log(tmp_path, "vr_1.json", [
        "copiate tutto",                    # radio traffic: no wake word
        "computer",                         # nothing to match, no previous turn
        "computer che ore sono",            # internal
        "computer e adesso",                # follow-up from the previous turn
        "computer imposta zzz",             # SET never goes to rb-llm
    ])
    kinds = [nlu_report.classify(nlu) for _, _, nlu in nlu_report.replay(config, [path])]
    assert kinds[:4] == ["silent", "candidate", "internal", "candidate"]
    assert kinds[4] != "candidate"
    reasons = [nlu_report.candidate_reason(nlu) for _, _, nlu in nlu_report.replay(config, [path])
               if nlu["llm_candidate"]]
    assert reasons == ["no match", "follow-up"]


def test_same_log_in_two_folders_counts_once(tmp_path, config):
    first = write_log(tmp_path / "playback-a", "vr_1.json", ["computer che ore sono"])
    second = write_log(tmp_path / "playback-b", "vr_1.json", ["computer che ore sono"])
    assert len(list(nlu_report.replay(config, [first, second]))) == 1


def test_llm_summary():
    entries = [
        {"llm": {"spoken": True, "latency_ms": 4000}},
        {"llm": {"spoken": True, "latency_ms": 9000}},
        {"llm": {"spoken": False, "reason": "timeout", "latency_ms": 30000}},
        {"content": "no llm here"},
    ]
    text = "\n".join(nlu_report.llm_summary(entries))
    assert "rb-llm questions logged: 3" in text
    assert "spoken: 2  not spoken: 1" in text
    assert "timeout: 1" in text
    assert "median 9000" in text and "max 30000" in text
    assert nlu_report.llm_summary([{"content": "x"}]) == []


def test_command_line(tmp_path):
    path = write_log(tmp_path, "vr_1.json", ["computer", "computer che ore sono", "passo"])
    out = tmp_path / "out.json"
    result = subprocess.run([sys.executable, os.path.join(ROOT, "nlu_report.py"), CASES, path, "--json", str(out)],
                            capture_output=True, text=True, cwd=ROOT, check=True)
    assert "3 utterances in 1 logs" in result.stdout
    assert "candidate: 1" in result.stdout
    records = json.loads(out.read_text(encoding="utf-8"))
    assert [r["content"] for r in records] == ["computer", "computer che ore sono", "passo"]
    assert all("nlu" in r for r in records)
