"""
Try spellings (or voices) out loud without starting Miss Minutes.

    python3 tts_test.py peachy peetchee "peach-ee"
    python3 tts_test.py --voice en_US-hfc_female-medium "Well, aren't you just peachy!"
    python3 tts_test.py --pitch 200 "Howdy, sugar!"
    python3 tts_test.py --tone 0.85 --rhythm 1.1 "Well, I'll be!"

Each argument is spoken in turn, with the time Piper took, so you can
hear which spelling comes out right and add it to PRONUNCIATIONS in
main.py. --voice takes a file name in ~/piper/voices (no .onnx).
--pitch raises (or with a minus, lowers) her pitch in cents, through
sox, the same as ["pitch", "200"] in PIPER_SOX_EFFECTS. 100 = one
semitone. --tone and --rhythm try PIPER_NOISE_SCALE and PIPER_NOISE_W
(how sing-song she sounds) and --speed tries PIPER_LENGTH_SCALE.
"""

import os
import re
import ast
import sys
import time
import tempfile
import subprocess

PIPER_DIR = os.path.expanduser("~/piper")
VOICE = "en_US-amy-low"

PITCH = None
EXTRA = []
FLAGS = {"--tone": "--noise_scale", "--rhythm": "--noise_w",
         "--speed": "--length_scale"}


def load_pronunciations():
    """
    Reads the PRONUNCIATIONS dict out of main.py (without running
    main.py), so this preview says words the way she will.
    """

    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "main.py")

    try:
        tree = ast.parse(open(path).read())
    except Exception:
        return {}

    for node in tree.body:
        if (
            isinstance(node, ast.Assign)
            and getattr(node.targets[0], "id", None) == "PRONUNCIATIONS"
        ):
            return ast.literal_eval(node.value)

    return {}


PRONUNCIATIONS = load_pronunciations()


def apply_pronunciations(text):

    if not PRONUNCIATIONS:
        return text

    pattern = re.compile(
        r"\b(" + "|".join(re.escape(w) for w in PRONUNCIATIONS) + r")\b",
        re.IGNORECASE
    )

    return pattern.sub(lambda m: PRONUNCIATIONS[m.group(0).lower()], text)


args = sys.argv[1:]

while len(args) >= 2 and args[0] in ("--voice", "--pitch", *FLAGS):

    if args[0] == "--voice":
        VOICE = args[1]
    elif args[0] == "--pitch":
        PITCH = args[1]
    else:
        EXTRA += [FLAGS[args[0]], args[1]]

    args = args[2:]

if not args:
    print(__doc__)
    sys.exit(1)

model = os.path.join(PIPER_DIR, "voices", VOICE + ".onnx")

env = dict(os.environ)
env["LD_LIBRARY_PATH"] = PIPER_DIR + ":" + env.get("LD_LIBRARY_PATH", "")

for text in args:

    spoken = apply_pronunciations(text)

    out = os.path.join(tempfile.gettempdir(), "tts_test.wav")

    start = time.monotonic()

    subprocess.run(
        [os.path.join(PIPER_DIR, "piper"), "--model", model,
         "--output_file", out, *EXTRA],
        input=spoken.encode(),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        cwd=PIPER_DIR,
        env=env,
        check=True
    )

    took = time.monotonic() - start

    print(
        f"{VOICE}{' pitch ' + PITCH if PITCH else ''}: {text!r} "
        f"{'(as ' + repr(spoken) + ') ' if spoken != text else ''}"
        f"({took:.2f}s incl. model load)",
        flush=True
    )

    if PITCH:
        pitched = out.replace(".wav", "_pitch.wav")
        subprocess.run(["sox", out, pitched, "pitch", PITCH], check=True)
        out = pitched

    subprocess.run(["aplay", "-q", out])
    time.sleep(0.4)
