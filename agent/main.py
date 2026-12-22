import json
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TSURO_BIN = ROOT / "target" / "debug" / "tsuro"


def run_os(*args: str) -> dict:
    out = subprocess.check_output([str(TSURO_BIN), *args], text=True)
    return json.loads(out)
print(run_os())
