"""The KDL subset this project actually speaks.

This is deliberately not a full KDL parser. The contract (also stated in
AGENTS.md for the LLM) is:

- One node per line; several nodes may share a line separated by `;`.
- A node is a name, then positional values and `name=value` properties.
- Values: double-quoted strings (escapes \\" \\\\ \\n \\t \\r \\b \\f
  \\/ and \\u{XXXX}), numbers, and booleans `true`/`false`/`#true`/`#false`.
- `//` starts a comment at line start or after whitespace.
- Children blocks `{ ... }` appear only in generated UI KDL, which is
  read-only for the agent; action lines never carry children.
- Anything outside the subset is an error, never a silent reinterpretation:
  unknown properties, extra positional values, and invalid booleans raise.
"""

import re

_ESCAPES = {
    "n": "\n", "t": "\t", "r": "\r", "b": "\b", "f": "\f",
    "\\": "\\", '"': '"', "/": "/",
}
_UNICODE_ESCAPE = re.compile(r"u\{([0-9a-fA-F]{1,6})\}")


def escape_kdl_string(text: str) -> str:
    """Escape a string for inclusion inside KDL double quotes."""
    out = []
    for ch in str(text):
        if ch == '"':
            out.append('\\"')
        elif ch == "\\":
            out.append("\\\\")
        elif ch == "\n":
            out.append("\\n")
        elif ch == "\t":
            out.append("\\t")
        elif ch == "\r":
            out.append("\\r")
        else:
            out.append(ch)
    return "".join(out)


def split_nodes(line: str) -> list[str]:
    """Split a line into node strings on `;`, dropping `//` comments.

    Semicolons and comment markers inside quoted strings are literal.
    """
    nodes, buf = [], []
    i, in_quote = 0, False
    while i < len(line):
        ch = line[i]
        if in_quote:
            buf.append(ch)
            if ch == "\\" and i + 1 < len(line):
                buf.append(line[i + 1])
                i += 2
                continue
            if ch == '"':
                in_quote = False
            i += 1
            continue
        if ch == '"':
            in_quote = True
            buf.append(ch)
        elif ch == ";":
            nodes.append("".join(buf))
            buf = []
        elif ch == "/" and line[i:i + 2] == "//" and (
                not buf or buf[-1] in " \t"):
            break  # comment runs to end of line
        else:
            buf.append(ch)
        i += 1
    nodes.append("".join(buf))
    return [n.strip() for n in nodes if n.strip()]


def tokenize(node: str) -> list[tuple[str, int | None]]:
    """Tokenize one node into (text, eq_index) pairs.

    Quoted segments are unescaped and concatenated with adjacent bare
    text, so `text="hi there"` is one token. eq_index is the position
    of the first unquoted `=` in the token text, or None for a
    positional value.
    """
    tokens: list[tuple[str, int | None]] = []
    i, n = 0, len(node)
    while i < n:
        while i < n and node[i] in " \t":
            i += 1
        if i >= n:
            break
        chars: list[str] = []
        eq_index: int | None = None
        while i < n and node[i] not in " \t":
            ch = node[i]
            if ch == '"':
                i += 1
                while i < n and node[i] != '"':
                    if node[i] == "\\" and i + 1 < n:
                        esc = node[i + 1]
                        if esc == "u" and (m := _UNICODE_ESCAPE.match(node, i + 1)):
                            chars.append(chr(int(m.group(1), 16)))
                            i = m.end()
                            continue
                        if esc not in _ESCAPES:
                            raise ValueError(f"invalid escape \\{esc} in {node!r}")
                        chars.append(_ESCAPES[esc])
                        i += 2
                    else:
                        chars.append(node[i])
                        i += 1
                if i >= n:
                    raise ValueError(f"unterminated string in {node!r}")
                i += 1  # closing quote
            elif ch == "=" and eq_index is None:
                eq_index = len(chars)
                chars.append(ch)
                i += 1
            else:
                chars.append(ch)
                i += 1
        tokens.append(("".join(chars), eq_index))
    return tokens


def cast_value(val: str, target_type):
    """Cast a token string to an annotated parameter type, strictly."""
    if target_type is int:
        return int(float(val))
    if target_type is float:
        return float(val)
    if target_type is bool:
        low = val.lower()
        if low in ("true", "#true", "1", "yes"):
            return True
        if low in ("false", "#false", "0", "no"):
            return False
        raise ValueError(f"invalid boolean {val!r}")
    return str(val)
