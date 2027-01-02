"""SQL Server's fixed patterns for likely secrets (spec section 3, "Secrets"): credentials
in connection strings, OPENROWSET, linked-server logins and PASSWORD or SECRET clauses in
T-SQL text, command-line credentials in SQL Agent job steps, and connection details in raw
rows (`provider_string` in sys.servers). Each pattern marks the value, never the key word.
Pattern matching misses some, and the report says so (core.secrets.MISSES_SOME)."""
from __future__ import annotations

import re

from ...core.secrets import SecretSpan, merged

_LITERAL = r"N?'((?:[^']|'')*)'"
# Key=value pairs of a connection string; a value in quotes is T-SQL, caught by the others.
_CONNECTION = re.compile(r"\b(?:user id|uid|password|pwd)\s*=\s*(?!N?')([^\s;'\"][^;'\"\r\n]*)", re.I)
# A variable or named parameter for a credential assigned a literal: @rmtpassword = 'x'.
_VARIABLE = re.compile(r"@(?=\w*(?:password|pwd|secret|rmtuser))\w*+\s*=\s*" + _LITERAL, re.I)
# PASSWORD = 'x' and SECRET = 'x': CREATE LOGIN, CREATE CREDENTIAL, keys and certificates.
_CLAUSE = re.compile(r"\b(?:password|secret)\s*=\s*" + _LITERAL, re.I)
# OPENROWSET('provider', 'server'; 'user'; 'password', ...)
_OPENROWSET = re.compile(r"\bOPENROWSET\s*\(\s*" + _LITERAL + r"\s*,\s*" + _LITERAL + r"\s*;\s*" + _LITERAL +
                         r"\s*;\s*" + _LITERAL, re.I)
# sp_addlinkedsrvlogin 'server', 'false', NULL, 'user', 'password', with positional arguments.
_LINKED_LOGIN = re.compile(r"\bsp_addlinkedsrvlogin\b([^;\r\n]*)", re.I)
_ARGUMENT = re.compile(r"\s*(" + _LITERAL + r"|NULL|@\w+\s*=|[^,]+)\s*(?:,|$)", re.I)
# Command-line credentials: sqlcmd and bcp -U and -P, dtexec /DE[CRYPT].
_COMMAND_LINE = [re.compile(r"(?<!\S)-[UP]\s*([^\s\"]+)"), re.compile(r"(?<!\S)/DE(?:CRYPT)?\s+([^\s\"]+)", re.I)]
# Raw columns that are connection details whenever they hold a value.
CONNECTION_COLUMNS = {("sys.servers", "provider_string")}

# ---- Forms added beside the patterns above. The T-SQL ones run on the text and again on the text with its comments
# blanked (_read), so that they need only pass over white space. Every repeat is bounded or possessive.
# Password=--x is a value, not a comment.
_TOKEN = re.compile(r"""/\*|(?<!user id=)(?<!uid=)(?<!password=)(?<!pwd=)--[^\n]*|'(?:[^']++|'')*+('?)|"""
                    r""""(?:[^"]++|"")*+"?|\[(?:[^\]]++|\]\])*+\]?""", re.I)
_COMMENT_EDGE = re.compile(r"/\*|\*/")
_DOUBLE_QUOTED = r'"((?:[^"]|"")*)"'
_TYPE = r"[\w.\[\]]{1,200}(?:\s*+\([^()']{1,20}\))?"
# = 'x', = CAST('x' AS ...) and = CONVERT(type, 'x'), up to the literal.
_ASSIGNED = (rf"\s*+\+?=\s*+(?:(?:TRY_)?(?:CAST\s*+\(\s*+|CONVERT\s*+\(\s*+{_TYPE}\s*+,\s*+)){{0,3}}")
# A credential's variable, with its type when it is declared: @pwd nvarchar(50) = 'x'.
_ANY_VARIABLE = re.compile(rf"@(?=\w*(?:password|passwd|pwd|secret|rmtuser))\w*+"
                           rf"(?:\s*+(?:AS\s+)?(?!END\b){_TYPE}(?:\s*+(?:NOT\s+)?NULL)?)?"
                           rf"{_ASSIGNED}(?:{_LITERAL}|{_DOUBLE_QUOTED})", re.I)
_ANY_CLAUSE = re.compile(rf"\b(?:old_password|password|secret)\]?{_ASSIGNED}{_LITERAL}", re.I)
# Password="x", Password={x}, Password='x' and, inside a T-SQL string, Password=''x''.
_QUOTED_CONNECTION = re.compile(
    r"\b(?:user id|uid|password|pwd|AccountKey|SharedAccessKey)=(?:''([^'\r\n]{1,500})''|'((?:[^'\r\n]|''){1,500})'"
    r'|"((?:[^"\r\n]|""){1,500})"|\{((?:[^}\r\n]|\}\}){1,500})\})', re.I)

# What an unquoted connection value is when it is T-SQL and no secret: NULL or, after a space, name(... or @name.
_END = r"(?=[\s,;)'\"+]|--|/\*|$)"
_NAME = r"(?:[a-z_]\w{0,127}|\[[^\]\r\n]{1,128}\])"
_EXPRESSION = rf"(?:\s*+NULL{_END}|(?<=\s)\s*+(?:{_NAME}(?:\.{_NAME}){{0,3}}\(|@\w+{_END}))"
_IS_EXPRESSION = re.compile(_EXPRESSION, re.I)
# Every other unquoted value, also one that follows such an expression on its line: password = NULL, pwd=x.
_ANY_CONNECTION = re.compile(r"\b(?:(?:user id|uid|password|pwd)\s*=\s*+|(?:AccountKey|SharedAccessKey)=)"
                             rf"(?!N?'|\{{[^}}\r\n]{{1,500}}\}}|{_EXPRESSION})([^\s;'\"][^;'\"\r\n]*)", re.I)
# Code between two strings, read as a literal: 'Password=' + @p + ';', or N';'.
_CONCATENATION = re.compile(r"(?:'')*+\s*+[+,](?:[^']*[+,(])?\s*[Nn]?'")

# Procedures that take credentials as positional arguments, with the places of those arguments.
_PROCEDURES = {"sp_addlinkedsrvlogin": (3, 4), "sp_addlogin": (1,), "sp_password": (0, 1), "sp_setapprole": (1,)}
_PROCEDURE = re.compile(rf"\b({'|'.join(_PROCEDURES)})\b\]?+(?!['\"])", re.I)
_PROCEDURE_ARGUMENT = re.compile(
    rf"\s*+(?:(@\w+)\s*+=\s*+)?(?:\{{\s*Encrypt\s+)?"
    rf"(?:{_LITERAL}|{_DOUBLE_QUOTED}|\[[^\]]{{0,300}}\]|(?:(?!--|/\*)[^,;'\"\s])+)\s*\}}?\s*+(,?)", re.I)

# An option's value: "x y", 'x y' or x. After a space, -x and /x are the next option, not a value.
_NOT_OPTION = r"(?!(?<=\s)[-/][A-Za-z])"
_QUOTED_VALUE = r""""((?:[^"\r\n]|""){1,500})"|'((?:[^'\r\n]|''){1,500})'"""
_VALUE = rf"""{_NOT_OPTION}(?:{_QUOTED_VALUE}|([^\s"']+(?:'[^\s"']+)*))"""
_SEPARATED = r"""(?:\s*+[:=]\s*+|\s++|(?=["']))"""


def _option(option: str, separator: str = _SEPARATED) -> list[re.Pattern]:
    """An option with its value, the option in quotes of its own, and both in one pair of quotes."""
    return [re.compile(rf"""(?:(?<![^\s=(,;])|(?<=["'])(?!{option}["'])){option}{separator}{_VALUE}"""),
            re.compile(rf"""(?:"{option}"|'{option}')[\s,]+{_VALUE}"""),
            re.compile(rf""""{option}{separator}{_NOT_OPTION}(?!')((?:(?!\s[-/]\w)[^"\r\n]){{1,500}})\"""" +
                       rf"""|'{option}{separator}{_NOT_OPTION}(?!")((?:(?!\s[-/]\w)[^'\r\n]){{1,500}})'""")]


def _prefixes(word: str, least: int) -> str:
    return "|".join(word[:n] for n in range(len(word), least - 1, -1))


# The options that take a credential, by the command they belong to.
_ANY_COMMAND = [*_option("-[UP]", r"\s*+"), *_option("(?i:-user(?:name)?|-pass(?:word)?|/de(?:crypt)?)"),
                re.compile(rf"(?i:\b(?:SQLCMD|OSQL)PASSWORD)\s*=\s*{_NOT_OPTION}"
                           rf"""(?:{_QUOTED_VALUE}|([^\s"'&]+(?:'[^\s"'&]+)*))"""),
                re.compile(r"(?i:\"(?:SQLCMD|OSQL)PASSWORD)=([^\"\r\n]{1,500})\"")]
_SQLCMD = re.compile(r"(?<![a-z])(?:sqlcmd|osql|bcp)(?![a-z])", re.I)
_SQLCMD_OPTIONS = [*_option("(?:/[UP]|-[zZ])", r"\s*+"), *_option("(?i:--password)")]
_DTEXEC = re.compile(r"dtexec|/(?:FILE|SQL|ISSERVER|DTS)\b", re.I)
_DTEXEC_OPTIONS = _option(f"(?i:[-/](?:{_prefixes('decrypt', 2)}|{_prefixes('password', 1)}|{_prefixes('user', 1)}))")
# A command value that is a whole variable reference, $x, $(x) or %x%, and one that is the next option.
_REFERENCE = re.compile(r"'?(?:\$\w+|\$\([^()]*\)|%[^%\s]+%)'?")
_NEXT_OPTION = re.compile(r"[-/][A-Za-z]")


def _groups(pattern: re.Pattern, text: str, name: str, groups=None) -> list[SecretSpan]:
    spans = []
    for match in pattern.finditer(text):
        for group in groups or [len(match.groups())]:
            value = match.group(group)
            if value is None:
                continue
            start, value = match.start(group), value.rstrip()
            if value:
                spans.append(SecretSpan(start, len(value), name))
    return spans


def _linked_logins(text: str) -> list[SecretSpan]:
    spans = []
    for match in _LINKED_LOGIN.finditer(text):
        args, at = match.group(1), match.start(1)
        position, index = 0, 0
        while position < len(args):
            arg = _ARGUMENT.match(args, position)
            if arg is None or arg.end() == position:
                break
            if arg.group(1).startswith("@"):
                break   # named arguments: _VARIABLE marks them
            if index in (3, 4) and arg.group(2) is not None and arg.group(2):
                spans.append(SecretSpan(at + arg.start(2), len(arg.group(2)), "linked-server login"))
            position, index = arg.end(), index + 1
    return spans


def _read(text: str) -> tuple[str, set[int]]:
    """One pass over T-SQL: the text with its comments blanked, and where its string literals close."""
    pieces, closes, at, kept = [], set(), 0, 0
    while token := _TOKEN.search(text, at):
        start, at = token.span()
        depth = int(token.group() == "/*")
        while depth:   # block comments nest
            edge = _COMMENT_EDGE.search(text, at)
            if edge is None:
                at = len(text)
                break
            depth, at = depth + (1 if edge.group() == "/*" else -1), edge.end()
        if text[start] in "-/":
            pieces += [text[kept:start], " " * (at - start)]
            kept = at
        elif token.group(1):
            closes.add(at - 1)
    return "".join(pieces) + text[kept:], closes


def _after_string(text: str, start: int, closes: set[int]) -> bool:
    """Whether the quote before a value closes a string, as in 'uid=' + @x, so that it is no value."""
    while text.startswith("''", start):
        start += 2
    return start - 1 in closes


def _literals(pattern: re.Pattern, text: str, name: str, closes: set[int]) -> list[SecretSpan]:
    spans, at = [], 0
    while match := pattern.search(text, at):
        group = match.lastindex or 0   # the one group that took part
        start, at = match.start(group), match.end()
        if _after_string(text, start, closes):
            at = start
        elif value := match.group(group).rstrip():
            spans.append(SecretSpan(start, len(value), name))
    return spans


def _procedure_arguments(text: str, closes: set[int]) -> list[SecretSpan]:
    spans = []
    for call in _PROCEDURE.finditer(text):
        places, at = _PROCEDURES[call.group(1).lower()], call.end()
        for place in range(5):
            argument = _PROCEDURE_ARGUMENT.match(text, at)
            if argument is None:
                break
            name = argument.group(1)
            if name.lower() in ("@old", "@new") if name else place in places:
                spans += [SecretSpan(argument.start(g), len(argument.group(g)), "procedure argument")
                          for g in (2, 3) if argument.group(g) and not _after_string(text, argument.start(g), closes)]
            if not argument.group(4):
                break
            at = argument.end()
    return spans


def _command_line(text: str) -> list[SecretSpan]:
    patterns = _COMMAND_LINE + _ANY_COMMAND
    if _SQLCMD.search(text):
        patterns += _SQLCMD_OPTIONS
    if _DTEXEC.search(text):
        patterns += _DTEXEC_OPTIONS
    return [span for pattern in patterns
            for span in _groups(pattern, text, "command-line credentials", groups=range(1, pattern.groups + 1))]


def _is_secret(text: str, code: str, closes: set[int], span: SecretSpan) -> bool:
    """False for the few marks that are code and hold no credential: a T-SQL expression, the
    code between two strings, a whole variable reference, or the next option of a command."""
    if span.pattern == "connection string":
        key = span.start - 1   # the key's last character, before the "=" and white space
        while text[key] == "=" or text[key].isspace():
            key -= 1
        # Blanked in `code`, the key is in a comment, and its value is no T-SQL.
        return code[key].isspace() or not _IS_EXPRESSION.match(code, span.start)
    if span.pattern == "command-line credentials":
        return not (_REFERENCE.fullmatch(text, span.start, span.end) or
                    (text[span.start - 1].isspace() and _NEXT_OPTION.match(text, span.start)))
    return not (_after_string(text, span.start, closes) and _CONCATENATION.match(text, span.start))


def in_text(text: str, *, command_line: bool = False) -> list[SecretSpan]:
    """Mark likely secrets in T-SQL text, or in a job step's command when command_line."""
    if not text:
        return []
    spans = (_groups(_CONNECTION, text, "connection string") + _groups(_VARIABLE, text, "credential variable") +
             _groups(_CLAUSE, text, "password or secret clause") +
             _groups(_OPENROWSET, text, "OPENROWSET credentials", groups=[3, 4]) + _linked_logins(text))
    code, closes = _read(text)
    for read in dict.fromkeys((text, code)):
        spans += (_groups(_ANY_CONNECTION, read, "connection string") +
                  _literals(_QUOTED_CONNECTION, read, "quoted connection value", closes) +
                  _literals(_ANY_VARIABLE, read, "credential variable", closes) +
                  _literals(_ANY_CLAUSE, read, "password or secret clause", closes) +
                  _procedure_arguments(read, closes))
    if command_line:
        spans += _command_line(text)
    return merged(span for span in spans if _is_secret(text, code, closes, span))


# An SSIS package's XML: a connection manager's connection string, as an attribute or as an
# element, and the value of every property the package marks sensitive, such as a password.
_PACKAGE_CONNECTION = re.compile(r"\b(?:\w+:)?ConnectionString=\"([^\"]*)\"")
_PACKAGE_CONNECTION_ELEMENT = re.compile(r"<(?:\w+:)?Property\s[^>]*?(?:\w+:)?Name=\"ConnectionString\"[^>]*>([^<]*)<",
                                         re.I)
_PACKAGE_SENSITIVE = re.compile(r"<[\w:]+\s[^>]*?(?:\w+:)?Sensitive=\"1\"[^>]*>([^<]*)<", re.I)
_PACKAGE_PASSWORD = re.compile(r"<(?:\w+:)?Property\s[^>]*?(?:\w+:)?Name=\"Password\"[^>]*>([^<]*)<", re.I)


# A package expression that names a credential, such as @[User::Password].
_NAMES_CREDENTIAL = re.compile(r"password|passwd|pwd|secret", re.I)


def whole(value: str | None, pattern: str) -> list[SecretSpan]:
    """A value that is a likely secret through and through, such as a connection string."""
    return [SecretSpan(0, len(value), pattern)] if value else []


def in_expression(text: str) -> list[SecretSpan]:
    """Mark an SSIS expression: whole when it names a credential, else by the text patterns."""
    return whole(text, "credential expression") if _NAMES_CREDENTIAL.search(text) else in_text(text)


def in_package(text: str) -> list[SecretSpan]:
    """Mark likely secrets in an SSIS package's XML, as the file holds it: connection strings
    whole, every sensitive property's value, and the T-SQL patterns over the whole text."""
    spans = (_groups(_PACKAGE_CONNECTION, text, "connection string") +
             _groups(_PACKAGE_CONNECTION_ELEMENT, text, "connection string") +
             _groups(_PACKAGE_SENSITIVE, text, "sensitive property") +
             _groups(_PACKAGE_PASSWORD, text, "sensitive property"))
    return merged(spans + in_text(text))


def in_rows(view: str, rows: list[dict], *, command_columns: frozenset[str] = frozenset()) -> list[SecretSpan]:
    """Mark likely secrets in the raw rows of one metadata view: every string cell is scanned
    with the text patterns, and connection-detail columns are marked whole."""
    spans = []
    for index, row in enumerate(rows):
        for column, value in row.items():
            if not isinstance(value, str) or not value:
                continue
            if (view, column) in CONNECTION_COLUMNS:
                spans.append(SecretSpan(0, len(value), "connection details", index, column))
                continue
            for span in in_text(value, command_line=column in command_columns):
                spans.append(SecretSpan(span.start, span.length, span.pattern, index, column))
    return merged(spans)
