"""
Reads AIPI's USB log (Doomed316 / xiaozhi firmware) and keeps
aipi_state.json up to date, so Miss Minutes knows what AIPI is
really doing instead of guessing.

AIPI prints lines like:
    I (39653) StateMachine: State: listening -> speaking
    I (39643) Application: >> what it heard you say
    I (49333) Application: << a sentence it is about to speak

aipi_state.json then holds:
    connected   - True while the USB port is open
    state       - AIPI's state: idle, listening, speaking, connecting...
    state_since - time.time() of the last state change
    heard / heard_at - the last thing AIPI heard
    said / said_at   - the last sentence AIPI spoke
    updated_at  - refreshed every second, so a stale file means this
                  script isn't running

It also makes Miss Minutes say AIPI's lines: every "<<" sentence is
put in speech_queue.txt, the same queue the MCP server used, so the
MCP tool and ngrok aren't needed. Set AIPI_SPEAK=0 to turn that off
and only track state.

Run it with the system Python (no extra packages needed):
    python3 aipi_serial.py
start_missminutes.sh starts it automatically. Set AIPI_PORT to use a
specific port; otherwise it finds AIPI on its own.
"""

import os
import re
import json
import time
import select
import ast
import glob
import fcntl
import difflib
import termios

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

# AIPI's port can change name (ttyACM0, ttyACM1...) when it's
# replugged. Unless AIPI_PORT is set, find it each time by its
# Espressif USB ID, falling back to any /dev/ttyACM*.
PORT = os.environ.get("AIPI_PORT")


def find_port():

    if PORT:
        return PORT

    matches = sorted(glob.glob("/dev/serial/by-id/*Espressif*"))

    if not matches:
        matches = sorted(glob.glob("/dev/ttyACM*"))

    return matches[0] if matches else None

STATE_FILE = os.path.join(BASE_DIR, "aipi_state.json")

SPEECH_QUEUE_FILE = os.path.join(BASE_DIR, "speech_queue.txt")

# Miss Minutes speaks AIPI's lines (see the top of this file).
SPEAK_FROM_SERIAL = os.environ.get("AIPI_SPEAK", "1") != "0"

# Most sentences she'll say per AIPI reply; the rest are skipped so
# she doesn't ramble. 0 = say everything. AIPI sends its reply in
# pieces split at commas too ("Well," then "that sounds fun."), so a
# piece only counts as a sentence when it ends in . ! or ?.
MAX_SENTENCES_PER_TURN = 2

# Also stop once a reply passes this many characters. 0 = no limit.
MAX_CHARS_PER_TURN = 160

# Echo check: if what AIPI heard mostly matches something she said in
# the last ECHO_SECONDS, AIPI was hearing her - its reply to that is
# not spoken, which breaks the loop. ECHO_THRESHOLD is the share of
# heard words (0-1) that must match; 0 turns this off.
ECHO_SECONDS = 45
ECHO_THRESHOLD = 0.6

def _main_py_setting(name, default):
    """
    Reads a simple setting (like VOICE_SOURCE) out of main.py without
    running it, so both programs agree.
    """

    try:
        tree = ast.parse(open(os.path.join(BASE_DIR, "main.py")).read())
        for node in tree.body:
            if (
                isinstance(node, ast.Assign)
                and getattr(node.targets[0], "id", None) == name
            ):
                return ast.literal_eval(node.value)
    except Exception:
        pass

    return default


# When AIPI is her voice (VOICE_SOURCE = "aipi" in main.py), AIPI says
# every word anyway and can't hear itself, so her mouth follows every
# phrase - no length limit and no echo skipping.
AIPI_IS_VOICE = _main_py_setting("VOICE_SOURCE", "piper") == "aipi"

if AIPI_IS_VOICE:
    MAX_SENTENCES_PER_TURN = 0
    MAX_CHARS_PER_TURN = 0
    ECHO_THRESHOLD = 0

# Words that pick her expression, checked in order; else neutral.
EMOTION_WORDS = [
    ("angry", ("hold on", "absolutely not", "don't you dare", "enough",
               "how dare", "ugh")),
    ("sad", ("sorry", "sad", "unfortunately", "afraid", "miss you",
             "oh no", "shame")),
    ("happy", ("!", "great", "love", "yay", "wonderful", "howdy",
               "sugar", "glad", "fun", "peachy", "darlin")),
]

# Color codes ESP-IDF can wrap log lines in.
ANSI = re.compile(r"\x1b\[[0-9;]*m")

STATE_LINE = re.compile(r"StateMachine: State: (\S+) -> (\S+)")
HEARD_LINE = re.compile(r"Application: >> (.*)")
SAID_LINE = re.compile(r"Application: << (.*)")


state = {
    "connected": False,
    "state": None,
    "state_since": None,
    "heard": None,
    "heard_at": None,
    "said": None,
    "said_at": None,
    "updated_at": None,
}


# (time, text) of everything she was sent to say recently.
spoken_history = []

# Per-reply bookkeeping, reset when AIPI goes back to listening.
turn = {"sentences": 0, "chars": 0, "emotion": None, "echo": False}

SENTENCE_END = re.compile(r"[.!?…][\"')\]]*$")


def pick_emotion(text):

    lower = text.lower()

    for emotion, words in EMOTION_WORDS:
        if any(word in lower for word in words):
            return emotion

    return "neutral"


def words_of(text):

    return re.findall(r"[a-z0-9']+", (text or "").lower())


def is_echo(heard):

    if ECHO_THRESHOLD <= 0:
        return False

    heard_words = words_of(heard)

    # Too short to judge ("yes", "okay") - let it through.
    if len(heard_words) < 3:
        return False

    cutoff = time.time() - ECHO_SECONDS

    for when, line in spoken_history:

        if when < cutoff:
            continue

        line_words = words_of(line)

        if not line_words:
            continue

        line_set = set(line_words)

        overlap = sum(1 for w in heard_words if w in line_set) / len(heard_words)

        order = difflib.SequenceMatcher(None, heard_words, line_words).ratio()

        if max(overlap, order) >= ECHO_THRESHOLD:
            return True

    return False


def queue_for_miss_minutes(text):

    # One expression per reply: a plain piece like "Well," keeps the
    # reply's mood instead of flipping her back to neutral.
    emotion = pick_emotion(text)

    if emotion == "neutral" and turn["emotion"]:
        emotion = turn["emotion"]
    elif emotion != "neutral":
        turn["emotion"] = emotion

    entry = {
        "text": text,
        "emotion": emotion,
        "sent_at": time.time(),
        "reply_id": None
    }

    try:
        with open(SPEECH_QUEUE_FILE, "a") as file:
            fcntl.flock(file, fcntl.LOCK_EX)
            try:
                file.write(json.dumps(entry) + "\n")
                file.flush()
            finally:
                fcntl.flock(file, fcntl.LOCK_UN)
    except Exception as error:
        print(f"Speech queue write failed: {error}", flush=True)
        return

    now = time.time()

    spoken_history.append((now, text))

    while spoken_history and spoken_history[0][0] < now - ECHO_SECONDS:
        spoken_history.pop(0)

    print(f"Queued for Miss Minutes [{entry['emotion']}]: {text}", flush=True)


def save():

    state["updated_at"] = time.time()

    temp = STATE_FILE + ".tmp"

    with open(temp, "w") as file:
        json.dump(state, file)

    os.replace(temp, STATE_FILE)


def open_port():
    """
    Opens the port raw at 115200 without hang-up-on-close, the same
    as `stty -hupcl`, so opening or closing it doesn't reset AIPI.
    """

    port = find_port()

    if not port:
        raise OSError("AIPI not found")

    fd = os.open(port, os.O_RDONLY | os.O_NOCTTY | os.O_NONBLOCK)

    attrs = termios.tcgetattr(fd)

    attrs[0] = 0                                   # iflag
    attrs[1] = 0                                   # oflag
    attrs[2] = (attrs[2] | termios.CS8 | termios.CREAD | termios.CLOCAL) \
        & ~termios.HUPCL                           # cflag
    attrs[3] = 0                                   # lflag
    attrs[4] = termios.B115200
    attrs[5] = termios.B115200

    termios.tcsetattr(fd, termios.TCSANOW, attrs)

    return fd


def handle(line):

    line = ANSI.sub("", line).strip()

    if not line:
        return

    now = time.time()

    match = STATE_LINE.search(line)

    if match:
        state["state"] = match.group(2)
        state["state_since"] = now
        print(f"AIPI state: {match.group(1)} -> {match.group(2)}", flush=True)
        if match.group(2) in ("listening", "idle"):
            turn["sentences"] = 0
            turn["chars"] = 0
            turn["emotion"] = None
            turn["echo"] = False
        save()
        return

    match = HEARD_LINE.search(line)

    if match:
        state["heard"] = match.group(1).strip()
        state["heard_at"] = now
        print(f"AIPI heard: {state['heard']}", flush=True)
        if SPEAK_FROM_SERIAL and is_echo(state["heard"]):
            turn["echo"] = True
            print("  ^ that was Miss Minutes' own voice - "
                  "AIPI's reply won't be spoken", flush=True)
        save()
        return

    match = SAID_LINE.search(line)

    if match:
        state["said"] = match.group(1).strip()
        state["said_at"] = now
        print(f"AIPI said: {state['said']}", flush=True)
        save()

        if not SPEAK_FROM_SERIAL or not state["said"]:
            return

        if turn["echo"]:
            print("  (skipped - reply to an echo)", flush=True)
            return

        if (
            (MAX_SENTENCES_PER_TURN and turn["sentences"] >= MAX_SENTENCES_PER_TURN)
            or (MAX_CHARS_PER_TURN and turn["chars"] >= MAX_CHARS_PER_TURN)
        ):
            print("  (skipped - she's said enough this turn)", flush=True)
            return

        if SENTENCE_END.search(state["said"]):
            turn["sentences"] += 1

        turn["chars"] += len(state["said"])

        queue_for_miss_minutes(state["said"])


def main():

    print(f"Watching for AIPI on {PORT or 'any Espressif USB port'}", flush=True)
    print(
        "Voice: AIPI (her mouth follows AIPI)" if AIPI_IS_VOICE
        else "Voice: Piper on the Pi",
        flush=True
    )

    last_error = None

    while True:

        try:
            fd = open_port()
        except (OSError, termios.error) as error:
            # Say why, once, instead of failing silently.
            if str(error) != last_error:
                last_error = str(error)
                print(f"Can't open AIPI yet: {error}", flush=True)
            if state["connected"]:
                print("AIPI disconnected", flush=True)
            state["connected"] = False
            save()
            time.sleep(1)
            continue

        last_error = None
        print(f"AIPI connected on {find_port()}", flush=True)
        state["connected"] = True
        save()

        buffer = b""
        last_save = time.time()

        try:
            while True:

                ready, _, _ = select.select([fd], [], [], 1.0)

                if ready:

                    data = os.read(fd, 4096)

                    # select said readable but nothing came back:
                    # the device went away.
                    if not data:
                        raise OSError("port closed")

                    buffer += data

                    while b"\n" in buffer:
                        raw, buffer = buffer.split(b"\n", 1)
                        handle(raw.decode("utf-8", "replace"))

                    # Don't let a line with no newline grow forever.
                    buffer = buffer[-4096:]

                if time.time() - last_save >= 1.0:
                    save()
                    last_save = time.time()

        except OSError:
            pass

        finally:
            try:
                os.close(fd)
            except OSError:
                pass

        print("AIPI disconnected", flush=True)
        state["connected"] = False
        save()
        time.sleep(1)


if __name__ == "__main__":
    main()
