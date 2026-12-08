from pathlib import Path

ASSETS = Path(__file__).resolve().parents[1]
FAVICONS = {"/favicon.png": "image/png", "/favicon.svg": "image/svg+xml"}


def response(path):
    content_type = FAVICONS.get(path)
    if content_type is None:
        return 404, b"not found\n", "text/plain"
    return 200, (ASSETS / path[1:]).read_bytes(), content_type
