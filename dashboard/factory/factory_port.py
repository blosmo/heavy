import os
from pathlib import Path


UNIT = Path(__file__).resolve().parents[2] / "systemd" / "ci-factory-dashboard.service"


def unit_port(unit=UNIT):
    for line in unit.read_text(encoding="utf-8").splitlines():
        if line.startswith("Environment=PORT="):
            return int(line.removeprefix("Environment=PORT="))
    raise ValueError(f"PORT is missing from {unit}")


def listen_port(configured=None):
    port = os.environ.get("PORT", configured)
    return unit_port() if port is None else int(port)
