#!/bin/sh
set -eu

cd "$(dirname "$0")/../.."
root=$(pwd -P)
demo="$root/examples/demo"
export COMPUTE_SITE_CONFIG="$root/config/site.example.json"

python3 pipeline/cli.py validate --tree "$demo" --project demo
python3 pipeline/cli.py plan gate --tree "$demo"
python3 pipeline/cli.py plan batch --tree "$demo"

cd "$demo"
python3 - <<'PY'
import json
import subprocess

with open(".ci/factory.json", encoding="utf-8") as stream:
    config = json.load(stream)
for command in config["gate"]["checks"] + config["batch"]["suites"]:
    subprocess.run(command["run"], check=True)
PY
