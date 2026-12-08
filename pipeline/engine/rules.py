"""The engine's fixed rules (rules.json). Projects cannot change them."""
import json
from pathlib import Path

RULES_FILE = Path(__file__).resolve().parent / 'rules.json'


def load(path=RULES_FILE):
    data = json.loads(Path(path).read_text())
    keys = {}
    for name, rule in data.items():
        if name.startswith('_'):
            continue
        for key, value in rule['keys'].items():
            if key in keys:
                raise ValueError('rule key ' + key + ' is set twice')
            keys[key] = value
    return keys


RULES = load()


def get(key):
    return RULES[key]
