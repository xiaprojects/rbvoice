"""The three voice functions, each on its own switch: rb-platform RBP-001, docs/modular-voice.md.

- TTS: speaks the RB-01 alerts, and the replies to voice commands.
- VR: voice recognition. Needs the microphone and Vosk.
- RECORDER: keeps cockpit audio and the conversation in files. Needs the microphone.

A switch comes from the command line (--tts, --vr, --recorder), else from rbvoice.conf in the RB
folder, else it is on: everything is on by default (owner, 2026-12-24), as before the switches
existed. `make install` writes the file, all on, and never overwrites it.

The folder is a FAT partition that builders edit on any computer: CRLF, quotes, spaces and a byte
order mark are accepted. A value that is neither on nor off is reported and takes the default, except
that the recorder stays off: who edits that line most likely wants no recording.
"""
from collections import namedtuple

CONF_NAME = "rbvoice.conf"
# rbvoice.sh exits with this when everything is off: rbvoice.service then does not restart it
EXIT_ALL_OFF = 3

Switches = namedtuple("Switches", "tts vr recorder")
DEFAULT = Switches(tts=True, vr=True, recorder=True)
# For a value or a file that cannot be read
UNREADABLE = DEFAULT._replace(recorder=False)
VALUES = {"on": True, "1": True, "true": True, "yes": True,
          "off": False, "0": False, "false": False, "no": False}


def read_conf(path) -> dict:
    """The switches written in the file, {} without a file. Never raises."""
    try:
        with open(path, "rb") as f:
            text = f.read().decode("utf-8-sig", errors="replace")
    except FileNotFoundError:
        return {}
    except OSError as e:
        print(f"Switches: {path} not read ({e}), recorder off")
        return UNREADABLE._asdict()
    found = {}
    for line in text.splitlines():
        key, equals, value = line.split("#", 1)[0].partition("=")
        key = key.strip().lower()
        if not equals or key not in Switches._fields:
            continue
        word = value.strip().strip("\"'").strip().lower()
        if word not in VALUES:
            found[key] = getattr(UNREADABLE, key)
            print(f"Switches: {key.upper()}={word!r} is neither on nor off, "
                  f"using {'on' if found[key] else 'off'}")
        else:
            found[key] = VALUES[word]
    return found


def read_switches(path, **arguments) -> Switches:
    """arguments: tts, vr and recorder of the command line, "on", "off" or None."""
    conf = read_conf(path)
    return Switches(*(VALUES[arguments[key]] if arguments.get(key) else conf.get(key, getattr(DEFAULT, key))
                      for key in Switches._fields))
