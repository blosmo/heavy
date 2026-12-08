"""Path globs of the project config.

`*` matches inside one path part, `**` matches any number of parts, `?` one character, `{a,b}` either
form. A glob that ends with `/` names a folder and matches everything below it. A rule glob may end
with `#key,key` (a JSON or TOML file and the entries inside it); `split_rule` separates the two.
"""
import re


class GlobError(ValueError):
    pass


def _braces(text, index):
    """(alternatives, index after the closing brace) for a brace group starting at text[index] == '{'."""
    depth, start, parts = 0, index + 1, []
    for pos in range(index, len(text)):
        char = text[pos]
        if char == '{':
            depth += 1
        elif char == '}':
            depth -= 1
            if depth == 0:
                parts.append(text[start:pos])
                return parts, pos + 1
        elif char == ',' and depth == 1:
            parts.append(text[start:pos])
            start = pos + 1
    raise GlobError('unclosed { in ' + text)


def _regex(glob):
    out, index = [], 0
    while index < len(glob):
        char = glob[index]
        if glob.startswith('**/', index):
            out.append('(?:[^/]+/)*')
            index += 3
        elif glob.startswith('**', index):
            out.append('.*')
            index += 2
        elif char == '*':
            out.append('[^/]*')
            index += 1
        elif char == '?':
            out.append('[^/]')
            index += 1
        elif char == '{':
            parts, index = _braces(glob, index)
            out.append('(?:' + '|'.join(_regex(part) for part in parts) + ')')
        elif char == '}':
            raise GlobError('unmatched } in ' + glob)
        elif char == '[':
            end = glob.find(']', index + 1)
            if end < 0:
                raise GlobError('unclosed [ in ' + glob)
            body = glob[index + 1:end]
            if body.startswith('!'):
                body = '^' + body[1:]
            out.append('[' + body.replace('\\', '\\\\') + ']')
            index = end + 1
        else:
            out.append(re.escape(char))
            index += 1
    return ''.join(out)


def compile_glob(glob):
    if not glob or glob.startswith('/'):
        raise GlobError('a glob is relative to the repo root: ' + repr(glob))
    body = _regex(glob)
    if glob.endswith('/'):
        body += '.*'
    try:
        return re.compile(body + r'\Z')
    except re.error as error:
        raise GlobError('bad glob ' + glob + ': ' + str(error))


def split_rule(glob):
    path, _, keys = glob.partition('#')
    return path, [key for key in keys.split(',') if key] if keys else []


def matcher(globs):
    compiled = [compile_glob(glob) for glob in globs]
    return lambda path: any(regex.match(path) for regex in compiled)


def matches(globs, path):
    return matcher(globs)(path)
