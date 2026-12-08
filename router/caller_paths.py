"""Find literal command paths that depend on the caller's filesystem."""

import os
import re
import shlex


_HOME_PARENTS = ("/home", "/Users")
_SYSTEM_ROOTS = ("/usr", "/bin", "/sbin", "/opt", "/etc", "/dev", "/proc",
                 "/tmp", "/var/tmp", "/System", "/Library", "/Applications", "/private")
_SHELLS = {"sh", "bash", "dash", "zsh", "ksh", "fish"}
_NODE_INLINE = {"-e", "--eval", "-p", "--print"}
_INLINE = {
    "node": _NODE_INLINE, "nodejs": _NODE_INLINE,
    "ruby": {"-e"}, "perl": {"-e", "-E"}, "php": {"-r"},
}
_PYTHON = re.compile(r"python[0-9.]*")
_WORKTREE_CACHES = (".cache/cheap-worktree", "Library/Caches/cheap-worktree")
_ASSIGNMENT = re.compile(r"(?:--?[\w-]+|[A-Za-z_]\w*)=(.*)", re.DOTALL)
_PUNCTUATION = "();<>|&"


_SHELL_WORD = re.compile(r"""(?:[^\s();<>|&$\x60'"\\]+|'[^']*'|"[^"$\x60\\]*"|\\[^\n])+""")
_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")
_SETUP_SHELL = {"sh": "-c", "bash": "-lc"}


def plain_shell_words(command):
    words = []
    rest = command.strip(" \t")
    while rest:
        word = _SHELL_WORD.match(rest)
        if not word or rest.startswith("#"):
            return []
        words.append(word[0])
        rest = rest[word.end():]
        if rest and rest[0] not in " \t":
            return []
        rest = rest.lstrip(" \t")
    return words


def setup_words(argv, shell):
    words = plain_shell_words(argv[0]) if shell and argv else list(argv)
    if shell:
        raw = words
        words = [shlex.split(word)[0] for word in raw]
        while words and _ENV_NAME.match(raw[0]):
            raw, words = raw[1:], words[1:]
    if words and os.path.basename(words[0]) == "env":
        words = words[1:]
        while words and _ENV_NAME.match(words[0]):
            words = words[1:]
    return words


def setup_tool(argv, shell):
    words = setup_words(argv, shell)
    if len(words) == 3 and _SETUP_SHELL.get(os.path.basename(words[0])) == words[1]:
        words = setup_words(words[2:], True)
    if words and os.path.basename(words[0]) == "cheap-worktree":
        return "cheap-worktree sets up this host's files"
    return None


def candidates(argv, shell):
    if shell:
        lexer = shlex.shlex(argv[0], posix=True, punctuation_chars=_PUNCTUATION)
        lexer.whitespace_split = True
        try:
            argv = list(lexer)
        except ValueError:
            return
    interpreter = None
    skip_script = False
    for arg in argv:
        if skip_script:
            skip_script = False
            continue
        if shell and arg and all(char in _PUNCTUATION for char in arg):
            if any(char in "();|&" for char in arg):
                interpreter = None
            continue
        name = os.path.basename(arg)
        if name in _SHELLS or name in _INLINE:
            interpreter = name
        elif _PYTHON.fullmatch(name):
            interpreter = "python"
        option, equal, _ = arg.partition("=")
        if (option in _INLINE.get(interpreter, ()) or (interpreter == "python" and option == "-c")
                or (interpreter in _SHELLS and re.fullmatch(r"-[a-zA-Z]*c[a-zA-Z]*", option))):
            skip_script = not equal
            continue
        match = _ASSIGNMENT.fullmatch(arg)
        yield match[1] if match else arg


def under(path, root):
    return path == root or path.startswith(root.rstrip("/") + "/")


def first_local_path(argv, shell, cwd, root, *, private_roots=()):
    tree_roots = {os.path.normpath(root), os.path.realpath(root)}
    private = {os.path.normpath(path) for path in (os.path.expanduser("~"), *private_roots)
               if os.path.isabs(path) and path != "/"}
    synced = {"/var/lib/cheap-worktree", *(os.path.join(base, cache) for base in private for cache in _WORKTREE_CACHES)}
    synced |= {os.path.realpath(path) for path in synced}
    for token in candidates(argv, shell):
        if not token or token.startswith("-") or "\0" in token:
            continue
        for prefix in ("$HOME/", "${HOME}/"):
            if token.startswith(prefix):
                token = "~/" + token[len(prefix):]
                break
        path = os.path.join(cwd, os.path.expanduser(token))
        display = os.path.normpath(path)
        if (any(under(display, base) or under(base, display) for base in tree_roots)
                or any(under(display, base) for base in synced)):
            continue
        if not any(under(display, base) for base in private):
            if (any(under(display, base) for base in _SYSTEM_ROOTS)
                    or not any(display != base and under(display, base) for base in _HOME_PARENTS)):
                continue
        if os.path.exists(path):
            real = os.path.realpath(path)
            if (not any(under(real, base) or under(base, real) for base in tree_roots)
                    and not any(under(real, base) for base in synced)):
                return path
    return None


def missing_node_modules(cmdstr, cwd, root):
    try:
        named = re.findall(r"""(?:^|[\s'"=])((?:\.{0,2}/)?[\w./@+-]*node_modules/[\w./@+-]+)""", cmdstr)
        if named:
            return next((path for path in named if not os.path.exists(os.path.join(cwd, path))), None)
        if (re.search(r"(^|[\s/;&|(])(npx |pnpm (exec )?|yarn )?(vitest|eslint|tsc|prettier)(\s|$)", cmdstr)
                or re.search(r"\bnpm (test|t|run(-script)?|exec|x)\b|(^|[\s/;&|(])npx \S", cmdstr)):
            if not any(os.path.isdir(os.path.join(d, "node_modules")) for d in {cwd, root}):
                return "node_modules (cwd/root)"
    except Exception:
        pass
    return None
