"""The names of this installation's hosts and projects, for texts that must hold one (tests, messages, examples).

Code and tests write a neutral name in braces: T("{mini2}"), T("{app}-thin-1"), T("/Users/{mini2}/x"). The site
file's `names` section (neutral name -> real name, router/site_config.py) gives the real name; a neutral name it
does not list stands for itself, so a public checkout runs with the empty section of config/site.example.json.
A Title-case or UPPER-case neutral name the table does not list is its lowercase name's real name in that case
({Mini2}: first letter upper-case, {MINI2}: all upper-case); the table lists a cased name only when it differs.
The source keeps no real name. Python 3.9, standard library only.
"""
import string

import site_config


def table():
    """{neutral name: real name} of the site file in use."""
    return {key: value for key, value in site_config.load()["names"].items() if not key.startswith("_")}


class _Names(dict):
    def __missing__(self, key):
        real = dict.get(self, key.lower())
        if real is None or not (key.isupper() or key.istitle()):
            return key
        return real.upper() if key.isupper() else real[:1].upper() + real[1:]


def with_cases():
    """The table plus the Title-case and UPPER-case form of each lowercase name, for a page that looks names up."""
    names = _Names(table())
    return dict({form: names[form] for key in table() if key.islower() for form in (key.title(), key.upper())}, **names)


def name(neutral):
    """The real name of one neutral name (itself when the table has none)."""
    return _Names(table())[neutral]


def T(template):
    """A text with {neutral} names replaced by the real names ("{{" and "}}" are literal braces)."""
    return string.Formatter().vformat(template, (), _Names(table()))
