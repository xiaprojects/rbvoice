"""
Spoken alerts: what the RB-01 raises on its /alerts WebSocket, spoken by rbvoice between utterances.
Plan and contract: docs/tts-integration.md.

The RB-01 (roastbeef main/alerts.go) sends one JSON Alert per new alert on /alerts, and nothing on
connect, so old alerts are never read out:

  {"Id": 19064455, "Type": 14, "Title": "OILAVG yellow 110", "Active": true, "Tts": "...", ...}

Which text is spoken (alert_text):
- "Tts" present and "": the RB-01 switch is off, or the sender asked for silence. Nothing is said.
- "Tts" present and not the alertsMapping.json Text of its Type: a sentence of its own (an external
  POST /alert, or an RB-01 producer). It is spoken as is.
- "Tts" equal to the mapping Text (the RB-01 default), or no "Tts" key at all (an RB-01 from before
  the field): the case file's localized sentence for the alert type, else for the engine rule in the
  Title ("OILAVG yellow 110", written by roastbeef main/ems.go). Without one, nothing is said: the
  mapping text is English only. The HMI shows the balloon without a sound, so every type needs a
  sentence (tests/test_alerts.py).

AlertSpeaker keeps the texts waiting for a quiet moment: red before yellow before the rest, one per
alert Id, at most QUEUE_MAX, none older than max_age_s. The audio loop decides when it is quiet.
"""
import json
import os
import re
import threading
import time
from dataclasses import dataclass, field
from typing import Optional
from urllib.parse import urlparse

import requests

from bridge import MiniWebSocket, RECONNECT_SECONDS

ALERTS_WS_PATH = "/alerts"
MAPPING_NAME = "alertsMapping.json"
# roastbeef main/ems.go: fmt.Sprintf("%s %s %.0f", rule.Name, color, value)
RULE_TITLE = re.compile(r"^([A-Za-z0-9_]+) (yellow|red) (-?\d+)$")
# Lower is spoken first
PRIORITY_RED, PRIORITY_YELLOW, PRIORITY_OTHER = 0, 1, 2
ICON_PRIORITY = {"danger": PRIORITY_RED, "warning": PRIORITY_YELLOW}
COLOR_PRIORITY = {"red": PRIORITY_RED, "yellow": PRIORITY_YELLOW}
DEFAULT_MAX_AGE_S = 30.0
DEFAULT_QUIET_S = 1.5
QUEUE_MAX = 5


def load_mapping(rb_dir: str, base_url: str = "") -> dict:
    """alertsMapping.json as {language: [row, ...]}, the row index being the alert Type.
    On the RB the web /settings folder is rb_dir; the server copy is the fallback. {} if neither."""
    path = os.path.join(rb_dir, MAPPING_NAME)
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            return data
    except (OSError, ValueError) as e:
        print(f"Alerts: {path} not read ({e})")
    if base_url:
        try:
            resp = requests.get(base_url.rstrip("/") + "/settings/" + MAPPING_NAME, timeout=10.0)
            resp.raise_for_status()
            data = resp.json()
            if isinstance(data, dict):
                return data
        except Exception as e:
            print(f"Alerts: {MAPPING_NAME} not served ({e})")
    return {}


def load_rule_names(rules_path: str) -> set:
    try:
        with open(rules_path, "r", encoding="utf-8") as f:
            return {r["name"] for r in json.load(f).get("rules", []) if "name" in r}
    except (OSError, ValueError, KeyError, TypeError) as e:
        print(f"Alerts: rules {rules_path} not read ({e})")
        return set()


def mapping_rows(mapping: dict, alert_type) -> list:
    """The rows of every language for this Type, the default language (en-US) first."""
    if not isinstance(alert_type, int) or alert_type < 0:
        return []
    rows = []
    for lang in sorted(mapping, key=lambda k: k != "en-US"):
        table = mapping[lang]
        if isinstance(table, list) and alert_type < len(table) and isinstance(table[alert_type], dict):
            rows.append(table[alert_type])
    return rows


def is_rb_default(tts: str, mapping: dict, alert_type) -> bool:
    """True when Tts is the mapping Text of its Type, in any language: the RB-01 filled it in."""
    text = tts.strip()
    return any((row.get("Text") or "").strip() == text for row in mapping_rows(mapping, alert_type))


def rule_in_title(title, rule_names: set):
    """(rule, color, value) for an engine rule alert of main/ems.go, else None."""
    m = RULE_TITLE.match((title or "").strip())
    if not m or m.group(1) not in rule_names:
        return None
    return m.group(1), m.group(2), int(m.group(3))


def localized_text(alert: dict, speech: dict, rule_names: set, mapping: dict) -> Optional[str]:
    """The case file sentence for the alert type, else for its engine rule; None without one."""
    rows = mapping_rows(mapping, alert.get("Type"))
    ident = rows[0].get("Id") if rows else None
    sentence = (speech.get("types") or {}).get(ident) if ident else None
    if sentence:
        return sentence
    rule = rule_in_title(alert.get("Title"), rule_names)
    if rule:
        name, color, value = rule
        templates = speech.get("rule_templates") or {}
        template = templates.get(f"{name}_{color}") or templates.get(color)
        if template:
            label = (speech.get("rule_labels") or {}).get(name, name)
            try:
                return template.format(label=label, value=value)
            except (KeyError, IndexError, ValueError) as e:
                print(f"Alerts: bad template {template!r} ({e})")
    return None


def alert_text(alert: dict, speech: dict, rule_names: set, mapping: dict) -> Optional[str]:
    """What to say for one alert of /alerts, None for silence (see the module doc)."""
    if not isinstance(alert, dict):
        return None
    if "Tts" in alert:
        tts = alert["Tts"]
        if not isinstance(tts, str) or not tts.strip():
            return None
        if not is_rb_default(tts, mapping, alert.get("Type")):
            return tts.strip()
    return localized_text(alert, speech, rule_names, mapping)


def alert_priority(alert: dict, rule_names: set, mapping: dict) -> int:
    rule = rule_in_title(alert.get("Title"), rule_names)
    if rule:
        return COLOR_PRIORITY[rule[1]]
    rows = mapping_rows(mapping, alert.get("Type"))
    return ICON_PRIORITY.get(rows[0].get("Icon"), PRIORITY_OTHER) if rows else PRIORITY_OTHER


@dataclass(order=True)
class SpokenAlert:
    priority: int
    received: float
    text: str = field(compare=False)
    alert: dict = field(compare=False)


class AlertSpeaker:
    """Follows /alerts and queues what is to be spoken; the audio loop takes it with next()."""

    def __init__(self, base_url: str, speech: dict, rule_names: set, mapping: dict, clock=time.monotonic):
        self.base_url = base_url.rstrip("/")
        self.speech = speech or {}
        self.rule_names = rule_names
        self.mapping = mapping
        self.clock = clock
        self.max_age_s = float(self.speech.get("max_age_s", DEFAULT_MAX_AGE_S))
        # Seconds without voice on the microphone before an alert may be spoken (radio calls)
        self.quiet_s = float(self.speech.get("quiet_s", DEFAULT_QUIET_S))
        self.connected = False
        self._items = []
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._ws = None

    def ws_url(self) -> str:
        u = urlparse(self.base_url)
        scheme = "wss" if u.scheme == "https" else "ws"
        return f"{scheme}://{u.netloc}{ALERTS_WS_PATH}"

    def offer(self, alert: dict) -> bool:
        """Queue one alert of /alerts if it is to be spoken. True when queued."""
        text = alert_text(alert, self.speech, self.rule_names, self.mapping)
        if not text:
            if isinstance(alert, dict):
                print(f"Alerts: silent {alert.get('Type')} {alert.get('Title')!r}")
            return False
        item = SpokenAlert(alert_priority(alert, self.rule_names, self.mapping), self.clock(), text, alert)
        with self._lock:
            if "Id" in alert and any(i.alert.get("Id") == alert["Id"] for i in self._items):
                return False
            self._items.append(item)
            self._items.sort()
            while len(self._items) > QUEUE_MAX:
                # The lowest priority goes, the oldest of it first
                worst = max(i.priority for i in self._items)
                dropped = next(i for i in self._items if i.priority == worst)
                self._items.remove(dropped)
                print(f"Alerts: queue full, dropped {dropped.text!r}")
        print(f"Alerts: queued {text!r}")
        return True

    def next(self) -> Optional[SpokenAlert]:
        """The alert to speak now, or None. Alerts older than max_age_s are dropped."""
        now = self.clock()
        with self._lock:
            for item in [i for i in self._items if now - i.received > self.max_age_s]:
                print(f"Alerts: too old, dropped {item.text!r}")
                self._items.remove(item)
            return self._items.pop(0) if self._items else None

    @property
    def pending(self) -> int:
        with self._lock:
            return len(self._items)

    def start(self):
        threading.Thread(target=self._ws_worker, daemon=True, name="alerts-ws").start()

    def stop(self):
        self._stop.set()
        if self._ws:
            self._ws.close()

    def _ws_worker(self):
        while not self._stop.is_set():
            try:
                self._ws = MiniWebSocket(self.ws_url())
                self.connected = True
                print(f"Alerts: connected to {self.ws_url()}")
                while not self._stop.is_set():
                    message = self._ws.recv()
                    try:
                        self.offer(json.loads(message))
                    except ValueError:
                        print(f"Alerts: not JSON: {message[:80]}")
            except Exception as e:
                if not self._stop.is_set():
                    print(f"Alerts: {self.ws_url()} unavailable ({e}), retrying in {RECONNECT_SECONDS:.0f} s")
            finally:
                self.connected = False
                if self._ws:
                    self._ws.close()
                    self._ws = None
            self._stop.wait(RECONNECT_SECONDS)
