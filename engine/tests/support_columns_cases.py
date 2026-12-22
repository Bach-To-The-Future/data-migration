"""Input strings for the tests of the collation and comparison column helpers (`test_support_columns.py`). Only inputs
are here: every expected value comes from SQL Server."""
from __future__ import annotations

import random

ORDER_COLLATION = "SQL_Latin1_General_CP1_CI_AS"

# Collations the helpers must compare exactly: a SQL collation and a Windows one, both case-insensitive, one case-sensitive,
# and a binary one.
EQUALITY_COLLATIONS = ["SQL_Latin1_General_CP1_CI_AS", "SQL_Latin1_General_CP1_CS_AS", "Latin1_General_CI_AS",
                       "Latin1_General_BIN2"]

# The collations for which unit utf16_units has a fold table: equality over a character beyond code page 1252 fails there.
FOLD_TABLE_COLLATIONS = ["SQL_Latin1_General_CP1_CI_AS", "SQL_Latin1_General_CP1_CS_AS", "Latin1_General_CI_AS",
                         "Latin1_General_CS_AS"]
# Binary collations, where no character fails for either unit.
BINARY_COLLATIONS = ["Latin1_General_BIN2", "Latin1_General_BIN", "Latin1_General_100_BIN2", "SQL_Latin1_General_CP850_BIN"]
# Collations and units under which equality never fails on a character: binary ones with either unit, and unit bytes.
NEVER_FAILING = ([(c, u) for c in BINARY_COLLATIONS for u in ("bytes", "utf16_units")]
                 + [(c, "bytes") for c in FOLD_TABLE_COLLATIONS])

# Characters beyond code page 1252 that SQL Server can hold in an nvarchar, each printable so the message can name it.
UNCOVERED_CHARS = ["日", "Ω", "Ł", "ā", "ſ", "\u2010", "\u2011", "\u0400", "\u1e9e"]
# Characters just outside the covered set, which may not print: only that the query fails is checked.
UNCOVERED_EDGES = ["\u0080", "\u008e", "\u009e", "\u009f", "\u0100", "\u2012", "\U0001f600"]
# Strings with an uncovered character in each place: alone, first, last, in the middle, before a trailing space, among
# covered characters that need folding.
UNCOVERED_STRINGS = [("日", "日"), ("Ωmega", "Ω"), ("abcŁ", "Ł"), ("ab\u2010cd", "\u2010"), ("café Ā", "Ā"),
                     ("Straße\u0400 ", "\u0400"), ("ÀÉÎ ā ñ", "ā"), ("x" + "y" * 30 + "ſ", "ſ")]

# Names with a feature the library cannot reproduce exactly.
# Case-insensitive collations the library has no fold table for: Spark's lower() is not their equality, so none is compared.
NO_FOLD_TABLE_COLLATIONS = ["Latin1_General_100_CI_AS", "SQL_Latin1_General_CP850_CI_AS", "Japanese_CI_AS"]
UNSUPPORTED_COLLATIONS = ["Latin1_General_CI_AI", "SQL_Latin1_General_CP1_CI_AI", "Latin1_General_CI_AS_KS",
                          "Latin1_General_CI_AS_WS", "Latin1_General_100_CI_AS_KS_WS", "Latin1_General_100_CI_AS_SC",
                          "Latin1_General_100_CI_AS_VSS", "Latin1_General_100_CI_AS_SC_UTF8", "Latin1_General_100_CI_AS_UTF8"]

# (collation, unit) of every case the equality helpers must answer exactly, and of cases they must refuse.
EXACT_EQUALITY = [("SQL_Latin1_General_CP1_CI_AS", "bytes"), ("SQL_Latin1_General_CP1_CI_AS", "utf16_units"),
                  ("Latin1_General_CI_AS", "bytes"), ("Latin1_General_CI_AS", "utf16_units"),
                  ("SQL_Latin1_General_CP1_CS_AS", "bytes"), ("Latin1_General_BIN2", "bytes"),
                  ("Latin1_General_BIN2", "utf16_units"), ("Latin1_General_BIN", "bytes"),
                  ("Latin1_General_100_BIN2", "utf16_units"), ("Latin1_General_BIN", "utf16_units"),
                  ("SQL_Latin1_General_CP1_CS_AS", "utf16_units"), ("Latin1_General_CS_AS", "bytes"),
                  ("Latin1_General_CS_AS", "utf16_units")]
NOT_EXACT_EQUALITY = [("Latin1_General_100_CS_AS", "bytes"), ("Latin1_General_100_CS_AS", "utf16_units"),
                      ("Latin1_General_100_CI_AS", "utf16_units"), ("Latin1_General_100_CI_AS", "bytes"),
                      ("SQL_Latin1_General_CP850_CI_AS", "bytes"), ("Japanese_CI_AS", "utf16_units"),
                      ("SQL_Latin1_General_CP1_CI_AI", "bytes"), ("Latin1_General_CI_AS_KS_WS", "utf16_units")]

# Strings where Windows rules (and only they) make one letter equal two: inputs only.
LIGATURES = ["ss", "SS", "Ss", "sS", "ß", "ßs", "sß", "ßß", "ssss", "ae", "AE", "Ae", "aE", "æ", "Æ", "oe", "OE", "Oe",
             "œ", "Œ", "th", "TH", "Th", "tH", "þ", "Þ", "straße", "STRASSE", "strasse", "Strasse ", "encyclopædia",
             "ENCYCLOPAEDIA", "Œuvre", "oeuvre", "þorn", "THORN", "Thorn  ", "s", "t", "a", "e", "o", "h", "Æsir", "aesir",
             "¹", "1", "²", "2", "³", "3", "a\x00b", "ab", "AB\x00"]

# Collations that compare exactly but that ordering does not cover.
UNORDERED_COLLATIONS = ["Latin1_General_CI_AS", "SQL_Latin1_General_CP1_CS_AS", "Latin1_General_BIN2",
                        "Latin1_General_100_CI_AS"]

# (a, b) pairs, every character one that varchar can hold.
EQUALITY_PAIRS = [
    ("abc", "ABC"), ("abc", "abc"), ("abc", "abc  "), ("abc  ", "abc"), ("", "   "), ("", ""), ("   ", "  "),
    ("Cafe", "Café"), ("café", "CAFÉ"), ("café", "cafe"), ("naïve", "naive"), ("Ñu", "ñu"), ("ñu", "nu"),
    ("ab", "ab\x01"), ("ab\x01", "ab\x01 "), ("ab", "ab\t"), ("ab\t", "ab\t   "),
    ("a b", "a  b"), (" a", "a"), ("abc", "abd"), ("Zeta", "zETA   "), ("x" + " " * 30, "x"), ("x", "y"),
    ("A1", "a1 "), ("ab c", "AB C "), (None, "a"), ("a", None), (None, None), ("", None), (None, ""),
]

# Extra pairs for nvarchar, where characters outside the code page can occur. Under a fold-table collation (the four of
# FOLD_TABLE_COLLATIONS, unit utf16_units) such a character fails the query, so these pairs are only for the collations
# where it does not: the binary ones.
EQUALITY_PAIRS_UNICODE = [("日本", "日本"), ("日本", "日本 "), ("日", "本"), ("日本", "日本語"), ("Привет", "привет"),
                          ("Привет", "привет  "), ("αβγ", "αβγ"), ("a日", "A日 ")]

# Extra nvarchar pairs of characters that are all in code page 1252 but above U+00FF or in the U+0080-U+009F gap: equality over them is answered, never failed, under every collation.
EQUALITY_PAIRS_NVARCHAR_COVERED = [("€", "€ "), ("Œuvre", "œUVRE"), ("Šárka", "šÁRKA"), ("ÿ", "Ÿ"), ("™", "™"), ("“a”", "“A”"),
                                   ("\u0081", "\u0081 "), ("a\u008d", "A\u008d"), ("\u008f", "\u0090"), ("•–—", "•–—  "),
                                   ("ž", "Ž"), ("˜", "˜")]

# Strings for the key tests: groups that are equal under some collation and not under others.
KEY_STRINGS = [
    "abc", "ABC", "Abc ", "abc  ", "abd", "", " ", "   ", "a b", "a  b", "A  B", "café", "CAFÉ", "cafe", "Cafe ", "résumé",
    "RÉSUMÉ ", "ab\x01", "ab", "ab\x01 ", "x", "X", "xx", "Xx  ", "\t", "ñ", "Ñ", "n", "N", "zz9", "ZZ9", "Zz9  ", "a",
    "ÀÉÎ", "àéî", "aei", None, None,
]

# (value, items): the items are padded to three with NULL.
IN_LIST_CASES = [
    ("abc", ["ABC", "zz", "yy"]), ("abc", ["x", "y", "abc  "]), ("abc", ["x", "y", "z"]), ("abc", ["x", None, "y"]),
    ("abc", ["abc", None, "y"]), ("abc", ["ABC", None, None]), (None, ["a", "b", "c"]), (None, [None, None, None]),
    ("a", [None, None, None]), ("café", ["CAFÉ", "b", "c"]), ("café", ["cafe", "b", "c"]), ("café", ["x", "y", "café"]),
    ("", ["   ", "x", "y"]), ("", ["x", "y", "z"]), ("ab\x01", ["ab", "x", "y"]), ("ab", ["x", "ab\x01 ", "y"]),
    ("Zeta", ["x", "ZETA  ", None]), ("q", ["x", "y", None]), ("ñ", ["Ñ", "n", "q"]),
]


def reduced_alphabet(chars: list[str], unit: str) -> list[str]:
    """The characters ordering ties and near-ties come from, restricted to those the unit's repertoire has."""
    if unit == "bytes":
        wanted = "aAbBzZ09 _-.,'!~\t\x00\x01éÉeEäÄñÑßÆæ£µ\x7f€\xa0\xad\xa1"
        return [c for c in wanted if c in chars]
    return list("aAbBzZ09 1Ii")


def full_alphabet(chars: list[str], unit: str) -> list[str]:
    if unit == "bytes":
        return list(chars)
    return [chr(c) for c in list(range(48, 58)) + list(range(65, 91)) + list(range(97, 123)) + [32]]


def ordering_sample(chars: list[str], unit: str, seed: int = 11) -> list[str]:
    """Every string of one character, every string of two over the unit's repertoire when it is small, else a share of
    them, and strings of three and four characters, half from a small alphabet where near-ties are likely."""
    rng = random.Random(seed)
    full, small = full_alphabet(chars, unit), reduced_alphabet(chars, unit)
    out = [c for c in full]
    out += [a + b for a in full for b in full]
    extra = 6000 if unit == "bytes" else 4000
    for length in (3, 4):
        for i in range(extra):
            alphabet = small if i % 2 else full
            out.append("".join(rng.choice(alphabet) for _ in range(length)))
    return list(dict.fromkeys(out))


def ordering_pool(chars: list[str], unit: str, size: int, seed: int) -> list[str | None]:
    """A small set of strings with many near-ties, and two NULLs."""
    rng = random.Random(seed)
    small = reduced_alphabet(chars, unit)
    pool = ["".join(rng.choice(small) for _ in range(rng.randint(1, 3))) for _ in range(size)]
    return list(dict.fromkeys(pool)) + [None, None]


def guid_text(byte_values: list[int]) -> str:
    h = "".join(f"{b:02X}" for b in byte_values)
    return f"{h[:8]}-{h[8:12]}-{h[12:16]}-{h[16:20]}-{h[20:]}"


def guid_sample(seed: int = 5) -> list[str | None]:
    """Guids that differ in one byte at each of the 16 positions, random ones, and the same value in both cases."""
    rng = random.Random(seed)
    out: list[str | None] = [guid_text([0] * 16)]
    for position in range(16):
        for value in (0x01, 0x80, 0xFF):
            bytes_ = [0] * 16
            bytes_[position] = value
            out.append(guid_text(bytes_))
    for _ in range(60):
        out.append(guid_text([rng.randrange(256) for _ in range(16)]))
    for _ in range(8):
        base = guid_text([rng.randrange(256) for _ in range(16)])
        out += [base.lower(), base.upper()]
    out += [None, None]
    return out
