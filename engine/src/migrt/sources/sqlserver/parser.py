"""SQL Server's parser: Microsoft ScriptDom through pythonnet, one parser per
compatibility level (spec sections 16 and 17)."""
from __future__ import annotations

import dataclasses
from typing import Any

from ...core.ir import SourceSpan
from . import dotnet

# Compatibility level -> ScriptDom parser class. Levels 80 and 90 are the unverified preview.
PARSERS = {80: "TSql80Parser", 90: "TSql90Parser", 100: "TSql100Parser", 110: "TSql110Parser",
           120: "TSql120Parser", 130: "TSql130Parser", 140: "TSql140Parser", 150: "TSql150Parser",
           160: "TSql160Parser", 170: "TSql170Parser"}


@dataclasses.dataclass(frozen=True)
class ParseError:
    line: int
    column: int
    message: str


class ParseFailed(Exception):
    def __init__(self, identity: str, errors: list[ParseError]):
        self.errors = errors
        super().__init__(f"{identity} did not parse: " +
                         "; ".join(f"L{e.line}:{e.column} {e.message}" for e in errors))


@dataclasses.dataclass(frozen=True)
class Comment:
    text: str
    offset: int


@dataclasses.dataclass
class Parsed:
    text: str
    tree: Any                       # ScriptDom TSqlScript, a .NET object
    comments: list[Comment]

    def span(self, fragment) -> SourceSpan:
        """A fragment's position, with its end worked out from the text."""
        start, end = bounds(fragment)
        before = self.text[:end]
        end_line = before.count("\n") + 1
        end_column = end - (before.rfind("\n") + 1) + 1
        return SourceSpan(*position(fragment), end_line, end_column, start, end - start)


# Only this module reads ScriptDom's positions: every other one asks here, and gets them counted in characters.

def bounds(fragment) -> tuple[int, int]:
    """Where a parsed fragment's text starts and ends."""
    start = int(fragment.StartOffset)
    if fragment.LastTokenIndex < 0:           # a fragment with no tokens has ScriptDom's -1s
        return start, start + int(fragment.FragmentLength)
    # Not FragmentLength, which counts the last token in UTF-16 code units.
    return start, token_bounds(fragment.ScriptTokenStream[fragment.LastTokenIndex])[1]


def token_bounds(token) -> tuple[int, int]:
    """Where a token of a parsed tree starts and ends."""
    start = int(token.Offset)
    return start, start + len(str(token.Text or ""))


def position(fragment) -> tuple[int, int]:
    """The line and column a parsed fragment starts at."""
    return int(fragment.StartLine), int(fragment.StartColumn)


def _astral(text: str) -> int:
    """How many of the characters take two UTF-16 code units."""
    return sum(c > "\uffff" for c in text)


def _error_column(text: str, error) -> int:
    before = text.encode("utf-16-le", "surrogatepass")[:2 * error.Offset].decode("utf-16-le", "surrogatepass")
    return error.Column - _astral(before[max(before.rfind("\n"), before.rfind("\r")) + 1:])


def _count_characters(tree) -> None:
    """ScriptDom counts offsets and columns in UTF-16 code units: rewrite each token's to count characters, as
    Python's strings do. Fragments take their positions from their tokens."""
    extra = extra_on_line = 0
    for t in tree.ScriptTokenStream:
        t.Offset -= extra
        t.Column -= extra_on_line
        piece = str(t.Text or "")
        extra += _astral(piece)
        newline = max(piece.rfind("\n"), piece.rfind("\r"))
        extra_on_line = _astral(piece[newline + 1:]) + (extra_on_line if newline < 0 else 0)


def parse(identity: str, text: str, compatibility_level: int, quoted_identifier: bool) -> Parsed:
    dotnet.load()
    import Microsoft.SqlServer.TransactSql.ScriptDom as scriptdom  # pyright: ignore[reportMissingImports]  (a .NET namespace, loaded by pythonnet at run time)
    from System.IO import StringReader  # pyright: ignore[reportMissingImports]  (a .NET namespace, loaded by pythonnet at run time)

    if compatibility_level not in PARSERS:
        raise ValueError(f"no T-SQL parser for compatibility level {compatibility_level}")
    parser = getattr(scriptdom, PARSERS[compatibility_level])(quoted_identifier)
    tree, errors = parser.Parse(StringReader(text), None)
    if errors is not None and errors.Count:
        raise ParseFailed(identity, [ParseError(e.Line, _error_column(text, e), e.Message) for e in errors])
    if _astral(text):
        _count_characters(tree)
    comment_types = {scriptdom.TSqlTokenType.SingleLineComment, scriptdom.TSqlTokenType.MultilineComment}
    comments = [Comment(str(t.Text), int(t.Offset)) for t in tree.ScriptTokenStream if t.TokenType in comment_types]
    return Parsed(text, tree, comments)


@dataclasses.dataclass(frozen=True)
class Token:
    """A lexical token of the text, found without parsing it. `kind` is `go`, `semicolon`, `space`, `comment`, `end`,
    `other`, or `unread`: all the text from where the lexer could not read on."""
    kind: str
    offset: int
    text: str

    @property
    def end(self) -> int:
        return self.offset + len(self.text)


def tokens(text: str, compatibility_level: int, quoted_identifier: bool) -> list[Token]:
    """The text's tokens, which the lexer finds whether or not the text parses."""
    dotnet.load()
    import Microsoft.SqlServer.TransactSql.ScriptDom as scriptdom  # pyright: ignore[reportMissingImports]  (a .NET namespace, loaded by pythonnet at run time)
    from System.IO import StringReader  # pyright: ignore[reportMissingImports]  (a .NET namespace, loaded by pythonnet at run time)

    if compatibility_level not in PARSERS:
        raise ValueError(f"no T-SQL parser for compatibility level {compatibility_level}")
    stream, _errors = getattr(scriptdom, PARSERS[compatibility_level])(quoted_identifier).GetTokenStream(
        StringReader(text), None)
    kinds = {scriptdom.TSqlTokenType.Go: "go", scriptdom.TSqlTokenType.Semicolon: "semicolon",
             scriptdom.TSqlTokenType.WhiteSpace: "space", scriptdom.TSqlTokenType.SingleLineComment: "comment",
             scriptdom.TSqlTokenType.MultilineComment: "comment", scriptdom.TSqlTokenType.EndOfFile: "end"}
    found, at, units = [], 0, 0
    for t in stream:           # the tokens tile the text, so offsets are counted in its characters (.NET counts UTF-16 units)
        if t.Offset != units:
            break              # the lexer could not read on
        piece = str(t.Text) if t.Text is not None else ""
        found.append(Token(kinds.get(t.TokenType, "other"), at, piece))
        at += len(piece)
        units += len(piece) + _astral(piece)
    if at < len(text):         # what the lexer cannot read is one token
        found.append(Token("unread", at, text[at:]))
    return found


_visitor_class = None
_visits: list = []   # the callbacks of the walks in progress, innermost last


def walk(fragment, visit) -> None:
    """Visit a ScriptDom fragment and every fragment below it. The .NET subclass is defined
    once: pythonnet refuses a second type of the same name."""
    global _visitor_class
    if _visitor_class is None:
        import Microsoft.SqlServer.TransactSql.ScriptDom as scriptdom  # pyright: ignore[reportMissingImports]  (a .NET namespace, loaded by pythonnet at run time)

        class Visitor(scriptdom.TSqlFragmentVisitor):
            __namespace__ = "migrt.parser"

            def Visit(self, node):  # noqa: N802 (ScriptDom's name)
                _visits[-1](node)

        _visitor_class = Visitor
    _visits.append(visit)
    try:
        fragment.Accept(_visitor_class())
    finally:
        _visits.pop()
