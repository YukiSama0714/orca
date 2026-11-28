"""Validate the original strict-pair configuration bytes locally."""
import base64
import json
from pathlib import Path
import sys

BUNDLE = Path(__file__).resolve().parent
sys.path[:0] = [str(BUNDLE / "control"), str(BUNDLE / "tooling")]
sys.dont_write_bytecode = True
from strict_pair import validate


def inspect(raw_bytes):
    try:
        config = json.loads(raw_bytes)
    except (ValueError, RecursionError):
        return {"status": "invalid", "reasonCode": "invalid_json"}
    try:
        validate(config)
    except ValueError:
        return {"status": "invalid", "reasonCode": "invalid_schema"}
    return {"status": "ready"}


if __name__ == "__main__":
    if sys.argv[1:] != ["validate"]:
        sys.exit("Unknown strict input operation")
    try:
        raw_b64 = json.load(sys.stdin)["rawBase64"]
        raw_bytes = base64.b64decode(raw_b64, validate=True)
    except (ValueError, KeyError, TypeError, RecursionError):
        sys.exit("Invalid strict input request")
    print(json.dumps(inspect(raw_bytes)))
