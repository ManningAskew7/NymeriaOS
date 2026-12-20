"""The command layer's one reading of a typed command line (``core/command_split.py``).

A command line is not a shell line. These tests pin each reading rule, the
offsets and the ``quoted`` mark every word carries (the binder slices free
text and skips option recognition with them), and the compatibility
guarantee with ``shlex``: what ``shlex.quote`` writes reads back exactly,
and a line with no quote and no backslash reads exactly as ``shlex.split``
reads it. The properties run over a seeded generator (the suite does not
use ``hypothesis``) on an alphabet built from the characters that matter.

Not covered here: how the binder uses the reading (``test_command_params``)
and what reaches a handler through the route
(``test_command_raw_line_spellings``).
"""

from __future__ import annotations

import copy
import pickle
import random
import shlex

import pytest

from nymeria.core.command_split import Word, quote_word, read_line

# Quotes, backslashes, every separator, '=' and dashes (the option and
# key=value grammars), letters, a non-breaking space and a non-ASCII letter.
_NASTY = "ab'\"\\ \t\r\n=-\u00a0\u00e9"


def _values(text: str) -> list[str]:
    return [str(word) for word in read_line(text).words]


# -- separators ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "words"),
    [
        pytest.param("", [], id="empty"),
        pytest.param(" \t\r\n ", [], id="only-separators"),
        pytest.param("a  b\tc\r\nd", ["a", "b", "c", "d"], id="every-separator"),
        pytest.param("a\u00a0b c", ["a\u00a0b", "c"], id="nbsp-is-a-character"),
        pytest.param("a\x0bb", ["a\x0bb"], id="vertical-tab-is-a-character"),
        pytest.param("#tag $HOME `x`", ["#tag", "$HOME", "`x`"], id="no-shell-meaning"),
    ],
)
def test_words_split_on_the_separators_shlex_uses(text: str, words: list[str]) -> None:
    assert _values(text) == words


# -- where a quote opens -------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "words"),
    [
        pytest.param('"a b" c', ["a b", "c"], id="start-of-word-double"),
        pytest.param("'a b' c", ["a b", "c"], id="start-of-word-single"),
        pytest.param('--opt="x y"', ["--opt=x y"], id="after-equals-double"),
        pytest.param("key='v w'", ["key=v w"], id="after-equals-single"),
        pytest.param("'it'\"'\"'s here'", ["it's here"], id="after-a-closing-quote"),
        pytest.param("\"a\"'b c'", ["ab c"], id="double-then-single"),
        pytest.param("Bob's and Sue's", ["Bob's", "and", "Sue's"], id="inside-words"),
        pytest.param('55" tv', ['55"', "tv"], id="inch-mark"),
        pytest.param("6'2\"", ["6'2\""], id="feet-and-inches"),
        pytest.param('a"b c"', ['a"b', 'c"'], id="mid-word-never-opens"),
    ],
)
def test_a_quote_opens_only_where_a_word_starts_or_after_equals_or_a_close(
    text: str, words: list[str]
) -> None:
    line = read_line(text)

    assert _values(text) == words
    assert line.unclosed == ()


# -- where a quote closes ----------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "words"),
    [
        pytest.param("'it's here'", ["it's here"], id="inner-apostrophe-is-content"),
        pytest.param("'a b'", ["a b"], id="at-the-end"),
        pytest.param("'a b' c", ["a b", "c"], id="before-a-separator"),
        pytest.param("''", [""], id="empty-span"),
        pytest.param("'' ''", ["", ""], id="two-empty-spans"),
    ],
)
def test_a_span_closes_only_where_a_word_can_end(text: str, words: list[str]) -> None:
    assert _values(text) == words


@pytest.mark.parametrize(
    ("text", "words"),
    [
        pytest.param('"Buy milk". --notes "x"', ["Buy milk.", "--notes", "x"], id="full-stop"),
        pytest.param('"milk", "eggs"', ["milk,", "eggs"], id="comma-between-phrases"),
        pytest.param("'milk', 'eggs'", ["milk,", "eggs"], id="single-quotes-too"),
        pytest.param('"C:\\Program Files"\\bin', ["C:\\Program Files\\bin"], id="a-path-goes-on"),
        pytest.param('--title="a b"; next', ["--title=a b;", "next"], id="after-equals"),
    ],
)
def test_punctuation_may_follow_a_closing_quote(text: str, words: list[str]) -> None:
    """A phrase quoted inside a sentence ends at its quote: the comma or the
    full stop after it joins the word, as a shell reads it, and never makes
    the span run on to a later quote."""
    line = read_line(text)
    assert [str(word) for word in line.words] == words
    assert line.unclosed == ()


@pytest.mark.parametrize(
    "follower",
    ["a", "Z", "7", "_", "\u00e9"],
)
def test_a_letter_digit_or_underscore_after_a_quote_keeps_the_span_open(follower: str) -> None:
    """``don't``, ``6'2``: a quote with a word character after it sits
    inside a word, so it is content, not the end of the span."""
    assert _values(f"'a'{follower}b c'") == [f"a'{follower}b c"]
    assert _values(f'"a"{follower}b c"') == [f'a"{follower}b c']


@pytest.mark.parametrize(
    ("text", "words", "unclosed"),
    [
        pytest.param('"milk"and "eggs"', ['"milk"and', "eggs"], (0,), id="double"),
        pytest.param("'90s rock 'n' roll", ["'90s", "rock", "n", "roll"], (0,), id="apostrophes"),
        pytest.param('say "a "b" c', ["say", '"a', "b", "c"], (4,), id="nested-start"),
    ],
)
def test_a_span_never_runs_past_a_later_word_that_opens_with_the_same_quote(
    text: str, words: list[str], unclosed: tuple[int, ...]
) -> None:
    """The later quote is a new phrase starting, so the first one never
    closed: it is an ordinary character, reported, and the later phrase
    still groups."""
    line = read_line(text)
    assert [str(word) for word in line.words] == words
    assert line.unclosed == unclosed


def test_a_quote_of_the_other_kind_at_a_word_start_does_not_end_a_span() -> None:
    assert _values("'he said \"go now\" twice'") == ['he said "go now" twice']
    assert _values("\"it is 'fine' here\"") == ["it is 'fine' here"]


def test_a_word_opening_apostrophe_never_pairs_with_a_later_inner_one() -> None:
    line = read_line("'tis the season, isn't it")

    assert _values("'tis the season, isn't it") == [
        "'tis", "the", "season,", "isn't", "it",
    ]
    assert line.unclosed == (0,)


# -- backslashes ---------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "words"),
    [
        pytest.param("C:\\Users\\me", ["C:\\Users\\me"], id="outside-quotes"),
        pytest.param("a\\ b", ["a\\", "b"], id="does-not-escape-a-space"),
        pytest.param("\\'x'", ["\\'x'"], id="does-not-escape-a-quote"),
        pytest.param("trailing\\", ["trailing\\"], id="trailing"),
        pytest.param('"a\\"b"', ['a"b'], id="escapes-a-double-quote-inside"),
        pytest.param('"a\\\\"', ["a\\"], id="escapes-a-backslash-inside"),
        pytest.param('"C:\\Users"', ["C:\\Users"], id="kept-before-other-characters"),
        pytest.param("'a\\'", ["a\\"], id="literal-inside-single-quotes"),
        pytest.param('"a\\" b"', ['a" b'], id="escaped-quote-does-not-close"),
    ],
)
def test_a_backslash_escapes_only_a_quote_or_backslash_inside_double_quotes(
    text: str, words: list[str]
) -> None:
    assert _values(text) == words


# -- quotes that never close -------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "words", "unclosed"),
    [
        pytest.param("'tis", ["'tis"], (0,), id="apostrophe"),
        pytest.param('k "go now', ["k", '"go', "now"], (2,), id="double-quote"),
        pytest.param("x 'a b' 'c", ["x", "a b", "'c"], (8,), id="after-a-closed-span"),
        pytest.param("'a \"b", ["'a", '"b'], (0, 3), id="one-of-each"),
        pytest.param('"a\\"', ['"a\\"'], (0,), id="its-only-close-is-escaped"),
        pytest.param("'''", ["'"], (2,), id="third-quote-opens-after-a-close"),
    ],
)
def test_a_quote_that_never_closes_is_an_ordinary_character_and_reported(
    text: str, words: list[str], unclosed: tuple[int, ...]
) -> None:
    line = read_line(text)

    assert _values(text) == words
    assert line.unclosed == unclosed


def test_many_unclosed_quotes_read_in_one_pass() -> None:
    """Each never-closing quote is found without re-reading the rest of the
    line, so a long paste full of them cannot turn the reading quadratic.
    The bound is the suite's per-test timeout: this reads in well under a
    second, while one pass over the rest of the line per unclosed quote
    (the obvious re-read) runs past it."""
    text = "'x " * 60_000

    line = read_line(text)

    assert len(line.words) == 60_000 and line.words[-1] == "'x"
    assert line.unclosed == tuple(range(0, len(text), 3))


# -- what every word remembers ---------------------------------------------------


def test_words_carry_their_source_offsets_and_quoted_mark() -> None:
    text = " --opt=\"a b\"  'it'\"'\"'s'  \"--json\"\tplain"

    words = read_line(text).words

    assert [(str(w), w.quoted, text[w.start : w.end]) for w in words] == [
        ("--opt=a b", False, '--opt="a b"'),
        ("it's", True, "'it'\"'\"'s'"),
        ("--json", True, '"--json"'),
        ("plain", False, "plain"),
    ]


def test_a_word_is_a_str_and_survives_copy_and_pickle() -> None:
    word = read_line('x "a b"').words[1]

    assert isinstance(word, str) and word == "a b" and hash(word) == hash("a b")
    assert type(word.upper()) is str
    for clone in (copy.copy(word), copy.deepcopy(word), pickle.loads(pickle.dumps(word))):
        assert isinstance(clone, Word)
        assert (str(clone), clone.quoted, clone.start, clone.end) == ("a b", True, 2, 7)


# -- the compatibility guarantee ---------------------------------------------------


def _random_text(rng: random.Random, alphabet: str, longest: int) -> str:
    return "".join(rng.choice(alphabet) for _ in range(rng.randint(0, longest)))


def test_shlex_quote_reads_back_exactly() -> None:
    rng = random.Random(20261220)
    for _ in range(5_000):
        value = _random_text(rng, _NASTY, 14)
        assert _values(shlex.quote(value)) == [value], repr(value)


def test_a_line_of_shlex_quoted_words_reads_back_as_the_words() -> None:
    rng = random.Random(1220)
    for _ in range(3_000):
        words = [_random_text(rng, _NASTY, 8) for _ in range(rng.randint(0, 5))]
        line = " ".join(shlex.quote(word) for word in words)
        assert _values(line) == words, repr(line)


def test_a_line_without_quotes_or_backslashes_reads_as_shlex_split() -> None:
    rng = random.Random(2026)
    alphabet = "ab =-,.#$`\t\r\n\x0b\u00a0\u00e9"
    for _ in range(5_000):
        text = _random_text(rng, alphabet, 18)
        assert _values(text) == shlex.split(text), repr(text)


# -- quote_word ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "spelled"),
    [
        ("plain", "plain"),
        ("--all", "--all"),
        ("Bob's", "Bob's"),
        ("C:\\x", "C:\\x"),
        ('55"', '55"'),
        ("'tis", "''\"'\"'tis'"),
        ("a b", "'a b'"),
        ("", "''"),
        ('a="b', "'a=\"b'"),
    ],
)
def test_quote_word_leaves_a_value_bare_when_it_reads_back_as_itself(
    value: str, spelled: str
) -> None:
    assert quote_word(value) == spelled


def test_quote_word_always_reads_back_as_the_same_word() -> None:
    rng = random.Random(7)
    for _ in range(5_000):
        words = [_random_text(rng, _NASTY, 8) for _ in range(rng.randint(1, 4))]
        line = " ".join(quote_word(word) for word in words)
        assert _values(line) == words, repr(line)
