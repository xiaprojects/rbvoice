#!/usr/bin/env python3
"""Replay conversation logs through the NLU and report what would reach rb-llm.

    python3 nlu_report.py rbvoice-cases.it.json /opt/stratux/www/playback/vr_*.json
    python3 nlu_report.py rbvoice-cases.it.json vr_*.json --list candidate --json out.json

Each pilot utterance in the vr_<ts>.json files is routed again with the current case file and
thresholds, one SessionContext per file (so follow-ups see the previous turn, as on the device).
The NLU runs against a closed port, as in voicetest.py, so nothing reaches an RB-01.

It prints how the utterances split into silent / internal / LLM candidate, and the candidates
grouped by reason. A log written with --llm-mode ask also carries "llm" objects: their status,
latency and why an answer was not spoken are summarized too. Use it to tune LLM_CONFIDENT,
LLM_LEFTOVER_MAX and the snapshot whitelist from field logs (docs/llm-integration.md, Phase 7).
"""
import argparse
import collections
import contextlib
import io
import json
import statistics
import sys

import assistant

CLOSED_PORT_URL = "http://127.0.0.1:9"


def candidate_reason(nlu):
    """Why an utterance is an LLM candidate, in the order llm_candidate() tests it."""
    match = nlu["match"]
    if not match["parameter"]:
        return "no match"
    if match["from_context"]:
        return "follow-up"
    if match["score"] < assistant.LLM_CONFIDENT:
        return "low score"
    return "leftover words"


def classify(nlu):
    if nlu["route"] == "silent":
        return "silent"
    if nlu["llm_candidate"]:
        return "candidate"
    if nlu["action"]["value"] in assistant.LLM_FORBIDDEN_ACTIONS and not nlu["match"]["parameter"]:
        return "set/del unmatched"
    return "internal"


def replay(config, paths):
    """Yield (path, logged user entry, fresh nlu) for every pilot utterance in the logs."""
    seen = set()
    for path in paths:
        # Each playback folder holds the whole history: the same log under another folder
        name = path.replace("\\", "/").rsplit("/", 1)[-1]
        if name in seen:
            continue
        seen.add(name)
        try:
            with open(path, encoding="utf-8") as f:
                history = json.load(f)
        except (OSError, ValueError) as e:
            print(f"skipped {path}: {e}", file=sys.stderr)
            continue
        ctx = assistant.SessionContext()
        for entry in history:
            if entry.get("role") != "user" or not entry.get("content"):
                continue
            triggered = bool(entry.get("nlu", {}).get("wake", {}).get("triggered"))
            with contextlib.redirect_stdout(io.StringIO()):
                _, nlu = assistant.route_utterance(entry["content"], ctx, config,
                                                   require_wake_word=not triggered)
            yield path, entry, nlu


def llm_summary(entries):
    """Status, spoken share and latency of the rb-llm questions logged on the device."""
    logs = [e["llm"] for e in entries if isinstance(e.get("llm"), dict)]
    if not logs:
        return []
    lines = [f"rb-llm questions logged: {len(logs)}"]
    spoken = sum(1 for log in logs if log.get("spoken"))
    lines.append(f"  spoken: {spoken}  not spoken: {len(logs) - spoken}")
    reasons = collections.Counter(log.get("reason") or log.get("status") or "?" for log in logs
                                  if not log.get("spoken"))
    for reason, n in reasons.most_common():
        lines.append(f"    {reason}: {n}")
    latency = sorted(log["latency_ms"] for log in logs if isinstance(log.get("latency_ms"), (int, float)))
    if latency:
        p90 = latency[min(len(latency) - 1, int(len(latency) * 0.9))]
        lines.append(f"  latency ms: median {statistics.median(latency):.0f}  p90 {p90:.0f}  max {latency[-1]:.0f}")
    return lines


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("cases", help="case file")
    parser.add_argument("logs", nargs="+", help="vr_<ts>.json conversation logs")
    parser.add_argument("--list", choices=["candidate", "internal", "silent", "all", "none"], default="candidate",
                        help="which utterances to print one per line (default: candidate)")
    parser.add_argument("--json", help="write each replayed utterance with its fresh \"nlu\" to this file")
    args = parser.parse_args()

    with open(args.cases, encoding="utf-8") as f:
        config = json.load(f)
    config["base_url"] = CLOSED_PORT_URL

    counts = collections.Counter()
    reasons = collections.defaultdict(list)
    changed = 0
    entries, records, logs = [], [], set()
    for path, entry, nlu in replay(config, args.logs):
        entries.append(entry)
        logs.add(path)
        kind = classify(nlu)
        counts[kind] += 1
        logged = entry.get("nlu")
        if logged and logged.get("llm_candidate") != nlu["llm_candidate"]:
            changed += 1
        if kind == "candidate":
            reasons[candidate_reason(nlu)].append((entry, nlu))
        if args.list in (kind, "all"):
            match = nlu["match"]
            print(f"{kind:9} {match['score']:.2f} {match['component'] or '-'}/{match['parameter'] or '-'}"
                  f" {entry['content']!r} leftover={match['leftover']}")
        if args.json:
            records.append({"role": "user", "content": entry["content"], "timestamp": entry.get("timestamp", ""),
                            "nlu": nlu, "log": path})

    total = sum(counts.values())
    print(f"\n{total} utterances in {len(logs)} logs with speech")
    for kind in ("silent", "internal", "candidate", "set/del unmatched"):
        if counts[kind]:
            print(f"  {kind}: {counts[kind]} ({100 * counts[kind] / total:.1f}%)")
    addressed = total - counts["silent"]
    if addressed:
        print(f"  share of addressed utterances that would go to rb-llm: "
              f"{100 * counts['candidate'] / addressed:.1f}%")
    for reason, items in sorted(reasons.items(), key=lambda kv: -len(kv[1])):
        print(f"  candidate, {reason}: {len(items)}")
    if changed:
        print(f"  decision differs from the logged nlu: {changed}")
    for line in llm_summary(entries):
        print(line)

    if args.json:
        with open(args.json, "w", encoding="utf-8") as f:
            json.dump(records, f, ensure_ascii=False, indent=1)


if __name__ == "__main__":
    main()
