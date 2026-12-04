# heredoc_utils.py

from __future__ import annotations

import re

_HERE_OPEN_RE = re.compile(
    r"(?<!<)<<(?P<dash>-)?\s*(?P<q>['\"]?)(?P<delim>[A-Za-z0-9_]+)(?P=q)(?=\s|$)"
)


def has_heredoc(cmd: str) -> bool:
    s = cmd.replace("\r\n", "\n")
    return _HERE_OPEN_RE.search(s) is not None


def validate_heredoc(cmd: str) -> bool:
    s = cmd.replace("\r\n", "\n")
    opens: list[tuple[int, str, bool]] = []
    for m in _HERE_OPEN_RE.finditer(s):
        line_idx = s.count("\n", 0, m.start())
        delim = m.group("delim")
        allow_tabs = bool(m.group("dash"))
        opens.append((line_idx, delim, allow_tabs))
    if not opens:
        return True

    lines = s.splitlines(keepends=True)
    pending: list[tuple[int, str, bool]] = []
    i_open = 0

    for idx, line in enumerate(lines):
        # queue openings seen before this line (FIFO)
        while i_open < len(opens) and opens[i_open][0] < idx:
            pending.append(opens[i_open])
            i_open += 1

        if not pending:
            continue

        open_line, delim, allow_tabs = pending[0]
        stripped_line = (
            line[:-1] if line.endswith("\n") else line
        )  # strip trailing NL only

        if allow_tabs:
            # <<- allows leading TABS only
            if re.fullmatch(r"\t*" + re.escape(delim), stripped_line):
                pending.pop(0)
        else:
            # exact delimiter, no spaces/tabs/comments
            if stripped_line == delim:
                pending.pop(0)

    # add any openings that occur after the last processed line -> unclosed
    while i_open < len(opens):
        pending.append(opens[i_open])
        i_open += 1

    return len(pending) == 0


# =============================================================
#        Hiding hidden folders / files from find & grep
# =============================================================
# DevNote:
# The BashTool rewrites `find` and `grep` commands so they do not descend into hidden folders such as `.git` or `.venv`.
# A previous version did this by naive string concatenation, which broke the most common invocations:
#   - `find . -name "*.c"` returned only `.`, because the start point `.` itself matches `-name ".*"` and was pruned.
#   - `find ./src -name "*.h"` became `find . ... -o /src -name "*.h"`, which is a syntax error.
#   - `grep -rn foo .` returned nothing, because GNU grep applies `--exclude-dir` to command-line directories as well.
#   - the prepended `--exclude` also silently disabled any `--include='*.c'` given by the agent.
# Agents then concluded the project was empty and started to search the whole file-system.
# The helpers below tokenize the leading simple command and only rewrite it if that can be done safely.

# Globs for hidden entries that match neither `.` / `..` nor relative paths like `./src` (as `*` also matches `/`).
_FIND_HIDDEN_NAME_GLOB = "'.?*'"
_GREP_HIDDEN_GLOB = "'.[!./]*'"

# find actions that suppress the implicit `-print`
_FIND_ACTIONS = {
    "-print",
    "-print0",
    "-printf",
    "-fprint",
    "-fprint0",
    "-fprintf",
    "-ls",
    "-fls",
    "-exec",
    "-execdir",
    "-ok",
    "-okdir",
    "-delete",
}
# Options that make -prune ineffective; we leave such commands untouched.
_FIND_DEPTH_FIRST_OPTIONS = {"-depth", "-d", "-delete"}
_FIND_GLOBAL_OPTIONS_WITH_ARG = {"-maxdepth", "-mindepth"}
_FIND_GLOBAL_OPTIONS = {
    "-xdev",
    "-mount",
    "-noleaf",
    "-follow",
    "-ignore_readdir_race",
    "-noignore_readdir_race",
}

_SHELL_METACHARS = set("|&;<>()\n")
_REDIRECTION_START_RE = re.compile(r"\d*[<>]")
_HIDDEN_PATH_COMPONENT_RE = re.compile(r"(?:^|/)\.[^./]")


class _Token:
    __slots__ = ("value", "start", "end")

    def __init__(self, value: str, start: int, end: int):
        self.value = value  # unquoted value
        self.start = start  # position of the raw token in the command
        self.end = end


def _tokenize_leading_simple_command(cmd: str) -> tuple[list[_Token], int] | None:
    """
    Tokenizes the first simple command of `cmd`, i.e. up to the first unquoted shell operator or redirection.
    Returns the tokens and the index where the simple command ends, or None if it can not be parsed safely.
    """
    tokens: list[_Token] = []
    i, n = 0, len(cmd)
    while True:
        while i < n and cmd[i] in " \t":
            i += 1
        if i >= n or cmd[i] in _SHELL_METACHARS or _REDIRECTION_START_RE.match(cmd, i):
            end = tokens[-1].end if tokens else i
            return tokens, end
        start = i
        value: list[str] = []
        while i < n and cmd[i] not in " \t" and cmd[i] not in _SHELL_METACHARS:
            c = cmd[i]
            if c == "\\":
                if i + 1 >= n:
                    return None
                value.append(cmd[i + 1])
                i += 2
            elif c == "'":
                close = cmd.find("'", i + 1)
                if close == -1:
                    return None
                value.append(cmd[i + 1 : close])
                i = close + 1
            elif c == '"':
                j = i + 1
                while j < n and cmd[j] != '"':
                    if cmd[j] == "\\" and j + 1 < n:
                        j += 1
                    value.append(cmd[j])
                    j += 1
                if j >= n:
                    return None
                i = j + 1
            else:
                value.append(c)
                i += 1
        tokens.append(_Token("".join(value), start, i))


def _is_hidden_path(path: str) -> bool:
    return _HIDDEN_PATH_COMPONENT_RE.search(path) is not None


def hide_hidden_folders_from_find(command: str) -> str:
    """
    Rewrite a `find` command so that it does not descend into (or report) hidden folders.
    Returns the command unchanged if it is not a plain `find` invocation or can not be rewritten safely,
    e.g. because the agent explicitly searches inside a hidden folder.
    """
    parsed = _tokenize_leading_simple_command(command)
    if not parsed:
        return command
    tokens, end = parsed
    if not tokens or tokens[0].value != "find":
        return command

    idx = 1
    # leading find options (-H, -L, -P, -D debugopts, -Olevel)
    while idx < len(tokens) and tokens[idx].value in {"-H", "-L", "-P", "-D"}:
        idx += 2 if tokens[idx].value == "-D" else 1
    while idx < len(tokens) and tokens[idx].value.startswith("-O"):
        idx += 1

    paths_start = idx
    while idx < len(tokens) and not (
        tokens[idx].value.startswith("-") or tokens[idx].value in {"(", "!", ")", ","}
    ):
        idx += 1
    paths = [t.value for t in tokens[paths_start:idx]]
    if any(_is_hidden_path(p) for p in paths):
        return command  # explicitly looking into hidden folders

    rest = tokens[idx:]
    if any(t.value in _FIND_DEPTH_FIRST_OPTIONS for t in rest):
        return command

    # Global options must stay in front of the expression, otherwise find warns about their position.
    g = 0
    while g < len(rest):
        if rest[g].value in _FIND_GLOBAL_OPTIONS_WITH_ARG and g + 1 < len(rest):
            g += 2
        elif rest[g].value in _FIND_GLOBAL_OPTIONS:
            g += 1
        else:
            break
    global_opts, expression = rest[:g], rest[g:]

    head_end = (global_opts or tokens[:idx])[-1].end
    head = command[:head_end]
    prune = f"-type d -name {_FIND_HIDDEN_NAME_GLOB} -prune -o"
    if not expression:
        body = "-print"
    else:
        raw_expression = command[expression[0].start : expression[-1].end]
        if any(t.value in _FIND_ACTIONS for t in expression):
            body = raw_expression
        else:
            body = f"\\( {raw_expression} \\) -print"
    return f"{head} {prune} {body}{command[end:]}"


def hide_hidden_entries_from_grep(command: str) -> str:
    """
    Rewrite a `grep` command so that recursive searches skip hidden folders.
    Returns the command unchanged if it is not a plain `grep` invocation, or if it explicitly targets hidden entries.

    DevNote: We intentionally only add `--exclude-dir` and no `--exclude`:
    GNU grep includes files that match none of the patterns unless the *first* include/exclude option is `--include`,
    so a prepended `--exclude` would silently disable an agent's own `--include='*.c'`.
    """
    parsed = _tokenize_leading_simple_command(command)
    if not parsed:
        return command
    tokens, _ = parsed
    if not tokens or tokens[0].value != "grep":
        return command
    if any(_is_hidden_path(t.value) for t in tokens[1:]):
        return command
    head = command[: tokens[0].end]
    return f"{head} --exclude-dir={_GREP_HIDDEN_GLOB}" + command[tokens[0].end :]
