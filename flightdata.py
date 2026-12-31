"""
Which flight values of RB-01 (/getSituation) may be spoken.

RB-01 keeps the last value of a sensor that stopped, or puts a "no data" number in its place. Its
displays show a flag then; the voice must say "not available", never the number. The rules are
those of the displays and of rb-llm (rbllm/status.py): GPS values need a fix, barometer values a
barometer, attitude values a number, and each a stamp that is not old.

The engine values (/getEMS) are not judged here: RB-01 gives no age for them.
"""
import math
import re
from datetime import datetime, timezone

import requests

SITUATION_PATH = "/getSituation"
STATUS_PATH = "/getStatus"

# "No data" numbers of RB-01, either sign. The first one is used by the attitude only: it is also
# an ordinary altitude in feet
ATTITUDE_NO_DATA = 3276.7
NO_DATA = (32767.0, 99999.0, 999999.0, 9999999.0)

# Older than this a value is not spoken: the limit of RB-01 for its GPS fix. It leaves room for the
# two requests, and for the clock of /getStatus, which moves once per second
MAX_AGE_S = 3.0
# RB-01 isGPSClockValid()
MAX_TIME_AGE_S = 15.0
# Below this speed (knots) the track is not updated or not reliable, as in rb-llm
MIN_TRACK_SPEED = 5

FIX_STAMP = "GPSLastFixLocalTime"
TRACK_STAMP = "GPSLastGroundTrackTime"
TIME_STAMP = "GPSLastGPSTimeStratuxTime"
BARO_STAMP = "BaroLastMeasurementTime"
ATTITUDE_STAMP = "AHRSLastAttitudeTime"
STAMPS = (FIX_STAMP, TRACK_STAMP, TIME_STAMP, BARO_STAMP, ATTITUDE_STAMP)

TRACK_FIELDS = ("GPSTrueCourse", "GPSGroundSpeed", "GPSTurnRate")
# The other attitude values can come from another source than the horizon: AHRSLastAttitudeTime
# says nothing about them, RB-01 only marks them with the "no data" number
HORIZON_FIELDS = ("AHRSPitch", "AHRSRoll", "AHRSGyroHeading")

# BaroSourceType: 0 is no barometer, 4 an estimate from the traffic (the displays show NO BARO).
# 3 ($PGRMZ) sends an altitude only: the vertical speed is a leftover of another source
BARO_SOURCES = (1, 2, 3, 5, 6)
BARO_SOURCES_VERTICAL_SPEED = (1, 2, 5, 6)


def parse_stamp(value):
    """A Go time as a datetime; None if it is missing, not readable, or the zero time (never)."""
    match = re.fullmatch(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(\.\d+)?(Z|[+-]\d\d:\d\d)", str(value or ""))
    if not match:
        return None
    text, fraction, zone = match.groups()
    # Go writes up to nine decimals, Python reads six
    text += "." + (fraction or ".0")[1:7].ljust(6, "0")
    try:
        stamp = datetime.fromisoformat(text + ("+00:00" if zone == "Z" else zone))
    except ValueError:
        return None
    return None if stamp == datetime.min.replace(tzinfo=timezone.utc) else stamp


def is_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def is_no_data(value, field):
    markers = NO_DATA + ((ATTITUDE_NO_DATA,) if field.startswith("AHRS") else ())
    return any(abs(abs(value) - marker) < 0.05 for marker in markers)


class FlightData:
    """One /getSituation answer, and what of it can be spoken."""

    def __init__(self, situation, uptime_clock=None):
        self.situation = situation if isinstance(situation, dict) else {}
        # The stamps are on the clock of RB-01, which starts at zero: only its own clock, or the
        # newest stamp when there is none, can tell their age
        clocks = [parse_stamp(uptime_clock)] + [parse_stamp(self.situation.get(s)) for s in STAMPS]
        self.now = max((c for c in clocks if c is not None), default=None)

    def is_fresh(self, stamp_field, max_age_s=MAX_AGE_S):
        if stamp_field not in self.situation:
            return True  # an RB-01 without this stamp: the age is not known
        stamp = parse_stamp(self.situation[stamp_field])
        return stamp is not None and (self.now - stamp).total_seconds() <= max_age_s

    def has_fix(self):
        quality = self.situation.get("GPSFixQuality")
        return is_number(quality) and quality > 0 and self.is_fresh(FIX_STAMP)

    def has_position(self):
        return (self.is_available("GPSLatitude") and self.is_available("GPSLongitude")
                and not (self.situation["GPSLatitude"] == 0 and self.situation["GPSLongitude"] == 0))

    def is_available(self, field):
        """Whether the value of this /getSituation field is there, is a real value, and is not old."""
        value = self.situation.get(field)
        if field == "GPSTime":
            return parse_stamp(value) is not None and self.is_fresh(TIME_STAMP, MAX_TIME_AGE_S)
        if field in STAMPS:
            return parse_stamp(value) is not None
        if not is_number(value) or is_no_data(value, field):
            return False
        if field.startswith("GPS"):
            if field in TRACK_FIELDS and not self.is_fresh(TRACK_STAMP):
                return False
            if field == "GPSTrueCourse" and not self.can_track():
                return False
            return self.has_fix()
        if field.startswith("Baro"):
            sources = BARO_SOURCES_VERTICAL_SPEED if field == "BaroVerticalSpeed" else BARO_SOURCES
            return self.situation.get("BaroSourceType", 1) in sources and self.is_fresh(BARO_STAMP)
        if field in HORIZON_FIELDS:
            return self.is_fresh(ATTITUDE_STAMP)
        if field == "AHRSGLoadMax":
            # RB-01 restarts the extremes with 0 for the maximum and "no data" for the minimum
            return self.is_available("AHRSGLoadMin")
        return True

    def can_track(self):
        speed = self.situation.get("GPSGroundSpeed")
        return is_number(speed) and speed >= MIN_TRACK_SPEED


def read_flight_data(base_url, timeout=60.0):
    """The flight data of RB-01 now. It never raises: without an answer nothing is available."""
    base_url = base_url.rstrip("/")
    try:
        resp = requests.get(base_url + SITUATION_PATH, timeout=timeout)
        resp.raise_for_status()
        situation = resp.json()
    except Exception as e:
        print(f"Flight data not available: {e}")
        return FlightData({})
    # After the situation: a slow answer then makes the values look older, never newer
    try:
        resp = requests.get(base_url + STATUS_PATH, timeout=timeout)
        resp.raise_for_status()
        clock = resp.json().get("UptimeClock")
    except Exception as e:
        print(f"RB-01 clock not available: {e}")
        clock = None
    return FlightData(situation, clock)
