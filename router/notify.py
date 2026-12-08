"""Alerts through one interface: send(channel, text, target, settings) -> Receipt.

channel  "event": a logged event; an adapter may skip a text that it already delivered to the target.
         "direct": a direct message to the owner (for example the watcher's stall alert).
target   where the alert goes: a string that the adapter reads (a room, a channel name, an address). Its form is
         the adapter's; check_target() tests it against the site setting notify.target_pattern and the adapter.

The adapter is settings["adapter"], else the site setting notify.adapter (config/site.json):
  stdout   one JSON line {"channel", "target", "text"} on standard output; always delivered.
  webhook  POST of the same JSON object to settings["url"] (settings["headers"], settings["timeout_s"] = 20);
           delivered on an HTTP 2xx answer.
  argv     settings["argv"]: a command; "{channel}", "{target}" and "{text}" in each argument are replaced. Delivered
           on exit 0 (put "--" before a bare "{text}" when the command takes options); with settings["reply"] == "json-ok" its standard output must also be a JSON object with
           "ok": true. settings["cwd"], settings["timeout_s"] = 20.
  <name>   any other name is a Python module beside this one (or on sys.path) with
           send(channel, text, target, settings) -> Receipt and, optionally, check_target(target, settings) -> an
           error message or None. A site keeps its own delivery in such a module.

settings["data"], when set, is a JSON value that travels with the text: the stdout line and the webhook body get it
as "data", and the argv adapter replaces "{json}" with it. settings["env"] adds environment variables to the argv
command.

A failure to deliver (also a missing adapter, a redirect or a broken HTTP answer) is a Receipt with delivered False; the caller keeps the alert and tries
again. Only a wrong channel name (a code error) raises ValueError.
"""
import http.client
import importlib
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.request

import site_config

CHANNELS = ("event", "direct")
BUILTIN = ("stdout", "webhook", "argv")
TIMEOUT_S = 20


class Receipt(object):
    """The result of one send: delivered (bool), the adapter and channel, and a short detail."""
    __slots__ = ("delivered", "adapter", "channel", "detail")

    def __init__(self, delivered, adapter, channel, detail=""):
        self.delivered, self.adapter, self.channel, self.detail = bool(delivered), adapter, channel, detail

    def __bool__(self):
        return self.delivered

    def __repr__(self):
        return "Receipt(delivered=%r, adapter=%r, channel=%r, detail=%r)" % (
            self.delivered, self.adapter, self.channel, self.detail)


def adapter_name(settings=None):
    """settings["adapter"], else the site setting notify.adapter, else None (no adapter: nothing is delivered)."""
    name = (settings or {}).get("adapter")
    return name or site_config.get("notify.adapter", None) or None


def target_pattern():
    """The site's form of a target (a regular expression the whole target must match), or None."""
    return site_config.get("notify.target_pattern", None) or None


def _module(name):
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)*", name):
        raise ImportError("notify adapter %r is not a module name" % name)
    return importlib.import_module(name)


def check_target(target, settings=None):
    """None when the adapter can send to target, else the reason."""
    if not isinstance(target, str) or not target.strip():
        return "the target must be a non-empty string"
    if "\n" in target or "\r" in target:
        return "the target must be one line"
    pattern = target_pattern()
    if pattern and not re.fullmatch(pattern, target):
        return "the target %r does not have the site's form %s" % (target, pattern)
    name = adapter_name(settings)
    if name is None:
        return "no notify adapter: set the site setting notify.adapter"
    if name in BUILTIN:
        return None
    try:
        module = _module(name)
    except ImportError as error:
        return "notify adapter %s cannot be loaded: %s" % (name, error)
    check = getattr(module, "check_target", None)
    return check(target, settings or {}) if check else None


def send(channel, text, target, settings=None):
    """Deliver text on channel to target with the adapter of settings (see the module text) -> Receipt."""
    if channel not in CHANNELS:
        raise ValueError("unknown notify channel %r (one of %s)" % (channel, ", ".join(CHANNELS)))
    settings = settings or {}
    try:
        name = adapter_name(settings)
        problem = check_target(target, settings)
    except (OSError, ValueError) as error:          # no readable site file
        return Receipt(False, None, channel, "site settings: " + failure(error))
    if problem:
        return Receipt(False, name, channel, problem)
    try:
        if name == "stdout":
            return _stdout(channel, text, target, settings.get("data"))
        if name == "webhook":
            return _webhook(channel, text, target, settings)
        if name == "argv":
            return _argv(channel, text, target, settings)
        receipt = _module(name).send(channel, text, target, settings)
    except (ImportError, OSError, ValueError, subprocess.SubprocessError, http.client.HTTPException) as error:
        return Receipt(False, name, channel, failure(error))
    if not isinstance(receipt, Receipt):
        receipt = Receipt(bool(receipt), name, channel)
    return receipt


def failure(error):
    """The detail of a caught error without its text: errors quote the URL, the headers and the argv of the
    settings, which hold the site's tokens, and callers print the detail."""
    if isinstance(error, urllib.error.HTTPError):
        return "HTTPError: HTTP %d" % error.code
    return "%s: not delivered" % type(error).__name__


def payload(channel, text, target, data=None):
    out = {"channel": channel, "target": target, "text": text}
    if data is not None:
        out["data"] = data
    return out


def _stdout(channel, text, target, data=None):
    sys.stdout.write(json.dumps(payload(channel, text, target, data), sort_keys=True) + "\n")
    sys.stdout.flush()
    return Receipt(True, "stdout", channel)


class _Refuse(urllib.request.HTTPRedirectHandler):
    """A redirect would resend the POST as a GET without the body: answer it as an error instead."""

    def redirect_request(self, *args, **kwargs):
        return None


_NO_REDIRECT = urllib.request.build_opener(_Refuse)


def _webhook(channel, text, target, settings):
    url = settings.get("url")
    if not isinstance(url, str) or not re.match(r"https?://", url):
        return Receipt(False, "webhook", channel, "settings.url must be an http(s) URL")
    headers = {"Content-Type": "application/json"}
    headers.update(settings.get("headers") or {})
    request = urllib.request.Request(url, data=json.dumps(payload(channel, text, target, settings.get("data"))).encode(),
                                     headers=headers, method="POST")
    with _NO_REDIRECT.open(request, timeout=float(settings.get("timeout_s", TIMEOUT_S))) as answer:
        status = answer.status
    ok = 200 <= status < 300
    return Receipt(ok, "webhook", channel, "HTTP %d" % status)


def _argv(channel, text, target, settings):
    template = settings.get("argv")
    if not isinstance(template, list) or not template or not all(isinstance(part, str) for part in template):
        return Receipt(False, "argv", channel, "settings.argv must be a list of strings")
    values = {"{channel}": channel, "{target}": target, "{text}": text, "{json}": json.dumps(settings.get("data"))}
    command = [re.sub(r"\{channel\}|\{target\}|\{text\}|\{json\}", lambda m: values[m.group(0)], part)
               for part in template]
    env = dict(os.environ, **settings["env"]) if settings.get("env") else None
    result = subprocess.run(command, cwd=settings.get("cwd"), env=env, capture_output=True, text=True,
                            timeout=float(settings.get("timeout_s", TIMEOUT_S)), stdin=subprocess.DEVNULL)
    if result.returncode != 0:
        return Receipt(False, "argv", channel, "exit %d" % result.returncode)
    if settings.get("reply") == "json-ok":
        reply = json.loads(result.stdout)
        if not isinstance(reply, dict) or reply.get("ok") is not True:
            return Receipt(False, "argv", channel, "reply without ok: true")
    return Receipt(True, "argv", channel)
