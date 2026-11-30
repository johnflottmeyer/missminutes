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

Run it with the system Python (no extra packages needed):
    python3 aipi_serial.py
start_missminutes.sh starts it automatically. Set AIPI_PORT to use a
port other than /dev/ttyACM0.
"""

import os
import re
import json
import time
import select
import termios

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

PORT = os.environ.get("AIPI_PORT", "/dev/ttyACM0")

STATE_FILE = os.path.join(BASE_DIR, "aipi_state.json")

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

    fd = os.open(PORT, os.O_RDONLY | os.O_NOCTTY | os.O_NONBLOCK)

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
        save()
        return

    match = HEARD_LINE.search(line)

    if match:
        state["heard"] = match.group(1).strip()
        state["heard_at"] = now
        print(f"AIPI heard: {state['heard']}", flush=True)
        save()
        return

    match = SAID_LINE.search(line)

    if match:
        state["said"] = match.group(1).strip()
        state["said_at"] = now
        print(f"AIPI said: {state['said']}", flush=True)
        save()


def main():

    print(f"Watching AIPI on {PORT}", flush=True)

    while True:

        try:
            fd = open_port()
        except OSError:
            if state["connected"]:
                print("AIPI disconnected", flush=True)
            state["connected"] = False
            save()
            time.sleep(1)
            continue

        print("AIPI connected", flush=True)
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
