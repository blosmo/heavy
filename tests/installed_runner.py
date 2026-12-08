"""The remote runner as heavy installs it: cr_remote.py with the site values embedded (heavy.runner_body)."""
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SOURCE = os.path.join(ROOT, "router", "remote", "cr_remote.py")
sys.path.insert(0, os.path.join(ROOT, "router"))
import heavy  # noqa: E402


def embed(text):
    """Render a fixture with the same helpers and site values as production."""
    with tempfile.NamedTemporaryFile(mode="w", suffix=".py") as source:
        source.write(text)
        source.flush()
        return heavy.runner_body(source.name)


def install(path, source=SOURCE):
    """Write the installed runner to path."""
    with open(source) as stream:
        text = embed(stream.read())
    with open(path, "w") as stream:
        stream.write(text)
