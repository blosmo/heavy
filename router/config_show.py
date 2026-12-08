"""`heavy config show [KEY]`: the routing config that heavy uses, one leaf per line as `path = JSON`.
The values come from heavy.load_cfg itself. `heavy config sources [KEY]` ends each line with `  [layer]`, the last
load_cfg step that set or changed the leaf (the site's routing file, its callers overlay, the platform, the project
stages). KEY keeps the leaves at or under one path."""
import json
import sys

MISSING = object()


def leaves(value, path=""):
    """{path: value} of every leaf; an empty object or list is a leaf too."""
    if isinstance(value, dict) and value:
        out = {}
        for key, child in value.items():
            out.update(leaves(child, "%s.%s" % (path, key) if path else str(key)))
        return out
    if isinstance(value, list) and value:
        out = {}
        for index, child in enumerate(value):
            out.update(leaves(child, "%s[%d]" % (path, index)))
        return out
    return {path: value}


def sources(trace):
    """[(path, value, source)] of the last layer of trace, each leaf with the last layer that set or changed it."""
    layers = [(source, leaves(cfg)) for source, cfg in trace]
    rows = []
    for path, value in layers[-1][1].items():
        origin = layers[0][0]
        for (_, before), (source, after) in zip(layers, layers[1:]):
            if before.get(path, MISSING) != after.get(path, MISSING):
                origin = source
        rows.append((path, value, origin))
    return rows


def under(path, key):
    return not key or path == key or path.startswith(key + ".") or path.startswith(key + "[")


def main(heavy, args):
    """args: show|sources [KEY]."""
    if len(args) not in (1, 2) or args[0] not in ("show", "sources") or any(arg.startswith("-") for arg in args):
        print("usage: heavy config show|sources [KEY]", file=sys.stderr)
        return 2
    show_source = args[0] == "sources"
    key = args[1] if len(args) == 2 else ""
    trace = []
    heavy.load_cfg(trace)
    rows = [row for row in sources(trace) if under(row[0], key)]
    for path, value, origin in rows:
        line = "%s = %s" % (path, json.dumps(value, sort_keys=True))
        print("%s  [%s]" % (line, origin) if show_source else line)
    return 0 if rows else 1
