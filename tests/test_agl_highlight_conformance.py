"""AgL grammar parity against exact lexical recognition, not semantic resolution."""

import itertools
import re
from collections.abc import Sequence
from dataclasses import dataclass
from functools import cached_property

import pytest
from lark.lexer import Token

from agnette.agl.diagnostics import sentence
from agnette.agl.highlight.agl_grammar import AGL_GRAMMAR
from agnette.agl.highlight.categories import Category, Span
from agnette.agl.highlight.grammar_eval import evaluate
from agnette.agl.highlight.lexical import lexical_spans
from agnette.agl.keywords import KEYWORDS, OPERATOR_SOFT_KEYWORDS, SOFT_KEYWORDS
from agnette.agl.lexer import lex_comment_spans, tokenize_recover
from agnette.agl.lexer.scanner import scan
from agnette.agl.lexer.tokens import ENV_HOLE_TOKENS, HOLE_START_TOKENS, LAYOUT_TOKENS
from agnette.agl.parser.parser import parse_program
from agnette.agl.scope.symbols import BUILTIN_CALL_NAMES
from agnette.agl.syntax.nodes import Call
from agnette.agl.syntax.types import BUILTIN_TYPE_NAMES
from agnette.agl.value_syntax.errors import ValueSyntaxError
from agnette.agl.value_syntax.lexical import decode_escape
from agnette.util.text import normalize_newlines
from tests._agl_corpus import lexical_corpus_batches
from tests._highlight_helpers import SUCCESSIVE_FRAME_CASES


def _characters(source: str, spans: list[Span]) -> list[Category]:
    result: list[Category] = []
    for start, end, category in spans:
        assert start == len(result)
        assert end > start
        result.extend([category] * (end - start))
    assert len(result) == len(source)
    return result


def _plain_name(spelling: str, next_type: str | None) -> Category:
    if spelling in OPERATOR_SOFT_KEYWORDS:
        return Category.OPERATOR_WORD
    if spelling in BUILTIN_TYPE_NAMES:
        return Category.TYPE
    if spelling in BUILTIN_CALL_NAMES and next_type in {"LPAR", "DCOLON"}:
        return Category.BUILTIN_CALL
    return Category.NAME


def _normalized_offsets(source: str) -> tuple[str, Sequence[int]]:
    if "\r" not in source:
        return source, range(len(source) + 1)
    return normalize_newlines(source), [
        0,
        *(match.end() for match in re.finditer(r"\r\n|[\s\S]", source)),
    ]


_CONTEXT_ROLES = {
    Category.TYPE,
    Category.CONSTRUCTOR,
    Category.ATTRIBUTE,
    Category.MODULE,
    Category.FUNCTION,
    Category.LOCAL,
    Category.PARAMETER,
}


def _project(source: str, spans: list[Span]) -> list[Category]:
    """Symmetric coarse roles; never manufacture expected contextual recognition.

    Rescan only styled code spans, not token/layout history. Contextual names
    retain canonical builtin categories; only attribute/module punctuation is
    source-normalized. Strings, errors, numbers and other core categories stay
    untouched. Independent examples verify the finer contextual contract.
    """
    result = _characters(source, spans)
    for start, end, original in spans:
        if original not in _CONTEXT_ROLES | {
            Category.NAME,
            Category.KEYWORD,
            Category.OPERATOR_WORD,
            Category.OPERATOR,
        }:
            continue
        spelling = source[start:end]
        _, offsets = _normalized_offsets(spelling)
        for token in scan(spelling):
            a, b = start + offsets[token.start_pos], start + offsets[token.end_pos]
            word = source[a:b]
            category: Category | None = None
            if original in {Category.MODULE, Category.NAME, Category.OPERATOR} and word == "/*":
                category = Category.OPERATOR
            elif token.type in {"NAME", "OP_NAME"} and original in _CONTEXT_ROLES:
                marker = re.match(r"[ \t\r\n]*(\(|::)", source[b:])
                following = ("LPAR" if marker[1] == "(" else "DCOLON") if marker else None
                category = _plain_name(word, following)
            elif word in SOFT_KEYWORDS:
                category = _plain_name(word, None)
            elif word == "at" and original == Category.KEYWORD:
                category = Category.NAME
            elif word == "_" and original == Category.OPERATOR:
                category = Category.NAME
            elif original == Category.ATTRIBUTE and token.type in {"AT", "INNER_AT"}:
                category = Category.OPERATOR
            elif original == Category.MODULE and token.type in {"SLASH", "DCOLON"}:
                category = Category.OPERATOR
            if category is not None:
                result[a:b] = [category] * (b - a)
    return result


def test_context_projection_retains_plain_lexical_structure() -> None:
    for source in [
        "record Box\n  value: int\nlet b = Box(1)\nBox",
        "enum Choice = | Yes | No\nYes No",
        "@arg-pos(1) def f(x: int) -> int = x",
        'import std/text\nstd/text::split("x")',
        "scope x\nend\nx and y or not z\nlet and = 1\nf(with = 2)",
        "infixl + at 5",
        "foo/*",
    ]:
        assert _project(source, evaluate(AGL_GRAMMAR, source)) == _project(
            source, lexical_spans(source)
        ), source


def test_core_constructs_match_exact_lexical_categories() -> None:
    for source in [
        "# comment\nlet n = 12.34 + 56\ntrue false null () [] {} : , . ; := :: ? ?12 _",
        '"hello\\n\\u0041\\uD83D\\uDE00\\%${HOME} %${HOME} ${HOME} %{ {1: "nested"} }"',
        '"quoted %!{ {1: "nested"} } %!${HOME} \\%!{x} \\%!${HOME} %!${} %!"',
        "$ %${HOME} x",
        "let v = $ %!${HOME} x",
        '$ quoted %!{ {1: "nested"} } %!${HOME} \\%!{x} \\%!${HOME} %!${} %! # tail\nnext',
        "'hello\\' %{ {1: 'nested'} }'",
        '"""hello %{ {1: "nested"} }"""',
        '$ hello \\%{literal} \\%${HOME} %${HOME} ${HOME} %{ {1: "nested"} } # literal   \nnext',
        'resource-path record-id αname foo"bar a+b ++ <=> 123abc １２',
        "int decimal str bool print(1) print::[int](1) print-value print",
        "1if 1true 1int 1print(2) +if resource+if",
    ]:
        assert _characters(source, evaluate(AGL_GRAMMAR, source)) == _characters(
            source, lexical_spans(source)
        ), source


@pytest.mark.parametrize("newline", ["\n", "\r\n", "\r"])
def test_triple_strings_keep_state_but_line_delimiters_are_text(newline: str) -> None:
    source = f'"""one{newline}two %{{ {{1: 2}} }}{newline}three""" let x = 1'
    actual = _characters(source, evaluate(AGL_GRAMMAR, source))
    expected = _characters(source, lexical_spans(source))
    for index, character in enumerate(source):
        assert actual[index] == (Category.TEXT if character in "\r\n" else expected[index])


def test_canonical_word_inventory_and_identifier_boundaries() -> None:
    for word in sorted(KEYWORDS | SOFT_KEYWORDS | BUILTIN_TYPE_NAMES):
        source = f"{word} {word}-suffix α{word} {word}α"
        actual = _project(source, evaluate(AGL_GRAMMAR, source))
        expected = _project(source, lexical_spans(source))
        assert actual == expected, word


def test_builtin_call_inventory() -> None:
    for word in sorted(BUILTIN_CALL_NAMES):
        source = f"{word}(1) {word}::[int](1) {word}-suffix(1)"
        assert _characters(source, evaluate(AGL_GRAMMAR, source)) == _characters(
            source, lexical_spans(source)
        ), word


def test_nested_states_and_unicode_preserve_categories() -> None:
    for source in [
        '$\n  hello %{ {1: "nested"} }\nnext(1)',
        '"%{ {1: {2: {3: 4}}} }"',
        "'''one\ntwo''' let x = 1",
        "\"%{'''one\ntwo'''}\"",
        "𐐀name + 😀 ++ ≤ λname _name name+tail ${HOME}",
    ]:
        actual = _project(source, evaluate(AGL_GRAMMAR, source))
        expected = _project(source, lexical_spans(source))
        allowed = _allowed_differences(source, actual, expected)
        assert all(
            a == e or index in allowed for index, (a, e) in enumerate(zip(actual, expected))
        ), source


# Construct-specific discrepancies, never file exemptions. Each has a witness.
DIVERGENCES = {
    "native-multiline-recovery-tail": (
        "EOL pops a rejected child, not its multiline literal owner; the owner persists "
        "until its later delimiter/dedent or EOF. Independent continuation lexing owns categories."
    ),
    "literal-line-delimiters": "Line-local engines assign TEXT to newlines, even inside literals.",
    "relative-verbatim-dedent": (
        "States cannot compare indentation with a header; only column-zero dedent ends them."
    ),
    "invalid-template-escape-recovery": (
        "An invalid escape rejects its template; online states cannot recolor its emitted prefix."
    ),
    "invalid-interpolation-escape-recovery": (
        "A rejected nested quote leaves overlapping literal backgrounds in scanner recovery; "
        "finite states mark the rejected suffix as ERROR through that literal's failing line."
    ),
    "rejected-template-diagnostics": (
        "Unterminated strings/holes reject prefixes; triple buffering rejects hole code too."
    ),
    "cross-line-builtin-call": (
        "Line-local lookahead cannot promote a builtin name whose call marker is on a later line."
    ),
    "incomplete-triple-buffering": (
        "Triple-string holes remain buffered until closing; incomplete tails hide their code."
    ),
    "verbatim-blank-indentation": (
        "Line-local rules cannot distinguish interior from trailing blank-line indentation."
    ),
    "rejected-verbatim-structure": (
        "Empty or under-indented payload diagnostics require layout state."
    ),
    "deferred-verbatim-bracket-diagnostic": (
        "The scanner defers a bracketed dollar's diagnostic until brackets close; "
        "online states flag only that marker immediately."
    ),
}


@dataclass(frozen=True)
class Comparison:
    name: str
    source: str
    actual: list[Category]
    expected: list[Category]

    @cached_property
    def allowed(self) -> dict[int, str]:
        return _allowed_differences(self.source, self.actual, self.expected)


_LITERAL_BACKGROUNDS = {
    "TEMPLATE": Category.STRING,
    "VERBATIM": Category.VERBATIM,
    "INTERP": Category.TEXT,
}
_LITERAL_TOKENS = {
    "TEMPLATE": Category.STRING,
    "STRING": Category.STRING,
    "VERBATIM": Category.VERBATIM,
    "INTERP": Category.INTERPOLATION,
}
_VERBATIM_PAYLOAD = {"STRING_FRAGMENT", "VERBATIM_END", "VERBATIM_TAIL"} | HOLE_START_TOKENS


def _token_color(token: Token, spelling: str, following: str | None) -> Category:
    """Classify one recovered token by its type, or by its spelling standing alone."""
    if token.type == "ERROR":
        return Category.ERROR
    if token.type in ENV_HOLE_TOKENS:
        return Category.ENV_HOLE
    if token.type in {"NAME", "OP_NAME"}:
        return _plain_name(spelling, following)
    literal = _LITERAL_TOKENS.get(token.type.partition("_")[0])
    return literal or lexical_spans(spelling)[0][2]


def _recovered_spans(text: str, tokens: list[Token]) -> list[Span]:
    """Partition *text* by its recovered *tokens*, whichever diagnostics the caller left out.

    A token starting later owns an overlap; literals lie beneath their holes.
    """
    painted: list[Span] = []
    literals: list[tuple[int, Category]] = []
    for token, after in itertools.zip_longest(tokens, tokens[1:]):
        kind, _, edge = token.type.partition("_")
        if token.type == "ERROR":
            rejected = [at for at, _ in literals]
            if token.start_pos in rejected:
                owner = rejected.index(token.start_pos)
                painted.extend((at, token.end_pos, color) for at, color in literals[owner:])
                del literals[owner:]
        elif kind not in _LITERAL_BACKGROUNDS:
            continue
        elif edge == "END" and literals:
            at, color = literals.pop()
            painted.append((at, token.end_pos, color))
        # A dollar deferred by its bracket has no payload.
        elif edge == "START" and (
            kind != "VERBATIM" or (after is not None and after.type in _VERBATIM_PAYLOAD)
        ):
            literals.append((token.start_pos, _LITERAL_BACKGROUNDS[kind]))
    painted.extend((at, len(text), color) for at, color in literals)
    painted.extend((start, end, Category.COMMENT) for start, end in lex_comment_spans(text))
    significant = [token for token in tokens if token.type not in LAYOUT_TOKENS]
    for token, after in itertools.zip_longest(significant, significant[1:]):
        spelling = text[token.start_pos : token.end_pos]
        # A loop's implicit terminator spells nothing of its own.
        implicit = token.type == "done" and spelling != "done"
        if spelling and token.type != "STRING_FRAGMENT" and not implicit:
            color = _token_color(token, spelling, after.type if after is not None else None)
            painted.append((token.start_pos, token.end_pos, color))

    colors = [Category.TEXT] * len(text)
    for start, end, color in sorted(painted, key=lambda span: span[0]):
        colors[start:end] = [color] * (end - start)
    position = text.find("\\")
    while position >= 0:
        stop = position + 1
        if colors[position] == Category.STRING:
            color = Category.STRING_ESCAPE
            try:
                _, stop = decode_escape(text, position)
            except ValueSyntaxError as invalid:
                stop = invalid.end
                color = Category.ERROR
            colors[position:stop] = [color] * (stop - position)
        position = text.find("\\", stop)

    cuts = {0, len(text), *(edge for start, end, _ in painted for edge in (start, end))}
    cuts.update(index for index in range(1, len(text)) if colors[index] != colors[index - 1])
    return [(start, end, colors[start]) for start, end in itertools.pairwise(sorted(cuts))]


def _buffered_holes(source: str, start: int, end: int) -> list[int]:
    """Locate candidates only; the recovery lexer validates ownership and closure."""
    return [index for index in range(start, end - 1) if source.startswith(("%{", "%!{"), index)]


def _buffered_code_evidence(source: str, start: int, end: int) -> dict[int, Category]:
    """Unbuffer holes with a nonbuffering quoted host; retain real owner bounds.

    The recovery lexer owns raw categories, including nested literals and bad
    characters. Drop only the wrapper's retroactive diagnostic; project names
    with the same coarse P as both compared outputs, without contextual replay.
    """
    evidence: dict[int, Category] = {}
    for opening in _buffered_holes(source, start, end):
        # Parent BODY tokens already classify nested quotes, holes and braces.
        # A candidate inside that body cannot replace those independent facts.
        if opening in evidence:
            continue
        # Complete only the candidate's BODY to expose its real literal opener.
        prefix = normalize_newlines(source[start:opening])
        probe, _ = tokenize_recover(prefix + "%{0}" + source[start : start + 3])
        if not any(part.type == "INTERP_START" and part.start_pos == len(prefix) for part in probe):
            continue
        fragment = '"' + source[opening:end]
        text, offsets = _normalized_offsets(fragment)
        tokens, _ = tokenize_recover(text)
        depth = 0
        stop = len(fragment)
        for part in tokens:
            depth += {"INTERP_START": 1, "INTERP_END": -1}.get(part.type, 0)
            if part.type == "INTERP_END" and depth == 0:
                assert part.end_pos is not None
                stop = offsets[part.end_pos]
                break
        spans = [
            (offsets[a], offsets[b], category)
            for a, b, category in _recovered_spans(
                text, [part for part in tokens if part.type != "ERROR" or part.start_pos != 0]
            )
        ]
        for index, category in enumerate(_project(fragment, spans)[1:stop], opening):
            evidence.setdefault(index, category)
    return evidence


def _verbatim_evidence(source: str, start: int, end: int) -> list[Category]:
    """Repair only block margins; the recovery lexer owns all body categories."""
    fragment = source[start:end]
    text, offsets = _normalized_offsets(fragment)
    positions: list[int | None] = list(range(len(text)))
    probe = text
    if re.match(r"\$[ \t]*\n", text):
        probe = ""
        positions = []
        for line_index, match in enumerate(re.finditer(r"[^\n]*\n|[^\n]+$", text)):
            line = match[0]
            opening = match.start()
            if line_index == 0:
                probe += line
                positions.extend(range(len(line)))
            else:
                margin = len(line) - len(line.lstrip(" \t"))
                # Uniform one-column margins avoid the rejected layout without
                # changing payload spelling, including nested quotes and errors.
                probe += " " + line[margin:]
                positions.append(None)
                positions.extend(range(opening + margin, opening + len(line)))
    tokens, _ = tokenize_recover(probe)
    spans = _recovered_spans(
        probe, [part for part in tokens if part.type != "ERROR" or part.start_pos != 0]
    )
    # Removed block margins remain literal background, not code evidence.
    evidence = [Category.VERBATIM] * len(fragment)
    for position, category in zip(positions, _project(probe, spans), strict=True):
        if position is not None:
            evidence[offsets[position] : offsets[position + 1]] = [category] * (
                offsets[position + 1] - offsets[position]
            )
    return evidence


def _native_owner_evidence(text: str, tail: int, delimiter: str) -> dict[int, Category]:
    """Lex each rejected child independently under the unchanged literal owner."""
    verbatim = delimiter.startswith("$")
    prefix = delimiter if verbatim else delimiter + "\n"
    opening = "VERBATIM_START" if verbatim else "TEMPLATE_START"
    ending = "VERBATIM_END" if verbatim else "TEMPLATE_END"
    evidence: dict[int, Category] = {}
    while tail < len(text):
        probe = prefix + text[tail:]
        tokens, errors = tokenize_recover(probe)
        rejected = next(
            (part for part in tokens if part.type == "ERROR" and part.start_pos == 0),
            None,
        )
        failures = [
            error.span.start_offset
            for error in errors
            if rejected is not None
            and len(prefix) <= error.span.start_offset <= rejected.end_pos
            and probe[error.span.start_offset : error.span.start_offset + 1] in {"\\", "\n"}
        ]
        failure = min(failures, default=len(probe))
        newline = probe.find("\n", failure)
        # A failed child owns its entire physical line, including host closers.
        stop = newline + 1 if newline >= 0 else len(probe)
        if not failures:
            depth = 0
            for part in tokens:
                if part.type == opening:
                    depth += 1
                elif part.type == ending:
                    depth -= 1
                    if depth == 0:
                        stop = part.end_pos
                        break
            if verbatim and rejected is not None:
                # An empty reopened block has already dedented; it owns no tail.
                stop = len(prefix)
        spans = _recovered_spans(probe, [part for part in tokens if part.type != "ERROR"])
        colors = _project(probe, spans)
        if not verbatim and (
            rejected is not None
            or any(part.type == "STRING_TAIL" and part.start_pos == 0 for part in tokens)
        ):
            # This window contains at most one failing physical line. Earlier
            # failed holes never enter the ownership probe for its later holes.
            for position, category in _buffered_code_evidence(probe, 0, min(failure, stop)).items():
                colors[position] = category
        # Only independent invalid-escape diagnostics own an ERROR suffix.
        for error in errors:
            position = error.span.start_offset
            if position >= stop or not probe.startswith("\\", position):
                continue
            try:
                decode_escape(probe, position)
            except ValueSyntaxError as invalid:
                if str(error).startswith(sentence(invalid.message)):
                    end = probe.find("\n", position)
                    end = end if end >= 0 else len(probe)
                    colors[position:end] = [Category.ERROR] * (end - position)
        for position in range(len(prefix), stop):
            original = tail + position - len(prefix)
            evidence[original] = Category.TEXT if text[original] == "\n" else colors[position]
        if not failures or newline < 0:
            break
        tail += stop - len(prefix)
    return evidence


def _native_tail_evidence(source: str) -> dict[int, Category]:
    """Resume a known multiline owner after each independently diagnosed child failure."""
    text, offsets = _normalized_offsets(source)
    tokens, errors = tokenize_recover(text)
    evidence: dict[int, Category] = {}
    for token in tokens:
        if token.type != "ERROR":
            continue
        start = token.start_pos
        header = re.match(r"\$[ \t]*\n", text[start:])
        delimiter = (
            header[0]
            if header
            else next((q for q in ('"""', "'''") if text.startswith(q, start)), None)
        )
        if delimiter is None or not any(
            part.start_pos == start
            and part.type == ("VERBATIM_START" if header else "TEMPLATE_START")
            for part in tokens
        ):
            continue
        failures = [
            error.span.start_offset
            for error in errors
            if start <= error.span.start_offset <= token.end_pos
            and text[error.span.start_offset : error.span.start_offset + 1] in {"\\", "\n"}
        ]
        if not failures:
            continue
        newline = text.find("\n", min(failures))
        if newline < 0:
            continue
        for position, category in _native_owner_evidence(text, newline + 1, delimiter).items():
            for index in range(offsets[position], offsets[position + 1]):
                evidence.setdefault(index, category)
    return evidence


def _allowed_differences(
    source: str, actual: list[Category], expected: list[Category]
) -> dict[int, str]:
    allowed: dict[int, str] = {}
    for index, character in enumerate(source):
        if (
            character in "\r\n"
            and actual[index] == Category.TEXT
            and expected[index]
            in {
                Category.STRING,
                Category.VERBATIM,
            }
        ):
            allowed[index] = "literal-line-delimiters"
    blank_indentation = {
        index
        for blank in re.finditer(r"(?:^|(?<=[\r\n]))[ \t]+(?=[\r\n]|$)", source)
        for index in range(blank.start(), blank.end())
    }
    for index in blank_indentation:
        if actual[index] == Category.TEXT and expected[index] == Category.VERBATIM:
            allowed[index] = "verbatim-blank-indentation"
    text, offsets = _normalized_offsets(source)
    tokens, errors = tokenize_recover(text)
    quote_stack: list[int] = []
    closing_owners: dict[int, int] = {}
    for token_index, token in enumerate(tokens):
        if token.type == "TEMPLATE_START":
            quote_stack.append(token.start_pos)
        elif token.type == "ERROR":
            # Recovery closes the rejected owner, not an abandoned nested quote.
            if token.start_pos in quote_stack:
                del quote_stack[quote_stack.index(token.start_pos) + 1 :]
        elif token.type == "TEMPLATE_END" and quote_stack:
            owner = quote_stack.pop()
            if token.start_pos < token.end_pos:
                closing_owners[token_index] = owner
    invalid_escapes: set[int] = set()
    for error in errors:
        position = error.span.start_offset
        if text[position : position + 1] == "\\":
            try:
                decode_escape(text, position)
            except ValueSyntaxError as invalid:
                if str(error).startswith(sentence(invalid.message)):
                    invalid_escapes.add(position)
    online: list[Category] | None = None
    significant = [
        token for token in tokens if token.type not in {"_INDENT", "_DEDENT", "_NEWLINE"}
    ]
    for token, following in zip(significant, significant[1:]):
        if (
            token.type == "NAME"
            and str(token) in BUILTIN_CALL_NAMES
            and following.type in {"LPAR", "DCOLON"}
            and "\n" in text[token.end_pos : following.start_pos]
        ):
            for index in range(offsets[token.start_pos], offsets[token.end_pos]):
                if actual[index] == Category.NAME and expected[index] == Category.BUILTIN_CALL:
                    allowed[index] = "cross-line-builtin-call"
    bracket_depth = 0
    for token_index, token in enumerate(tokens):
        bracket_depth += {
            "LPAR": 1,
            "LSQB": 1,
            "LBRACE": 1,
            "INTERP_START": 1,
            "RPAR": -1,
            "RSQB": -1,
            "RBRACE": -1,
            "INTERP_END": -1,
        }.get(token.type, 0)
        start, end = offsets[token.start_pos], offsets[token.end_pos]
        if token.type == "VERBATIM_START" and bracket_depth > 0:
            for index in range(start, end):
                if actual[index] == Category.ERROR and expected[index] == Category.VERBATIM:
                    allowed[index] = "deferred-verbatim-bracket-diagnostic"
        if token.type == "STRING_TAIL" and text[token.start_pos :].startswith(('"""', "'''")):
            owner = next(
                part for part in reversed(tokens[:token_index]) if part.type == "TEMPLATE_START"
            )
            # A nested unfinished literal owns its tail, not its buffered host hole.
            stop = start if token.start_pos > owner.start_pos else end
            for position, category in _buffered_code_evidence(
                source, offsets[owner.start_pos], stop
            ).items():
                if expected[position] == Category.STRING and actual[position] == category:
                    allowed[position] = "incomplete-triple-buffering"
        if token.type == "VERBATIM_START" and re.match(r"\$[ \t]*\n", text[token.start_pos :]):
            line_start = max(source.rfind("\n", 0, start), source.rfind("\r", 0, start)) + 1
            if source[line_start:start].startswith((" ", "\t")):
                # Only the approximation's spill after the exact payload is
                # exempt, and only when it is still classified as VERBATIM.
                payload_end = next(
                    (
                        offsets[part.start_pos]
                        for part in tokens
                        if part.type == "VERBATIM_END" and part.start_pos > token.start_pos
                    ),
                    len(source),
                )
                boundary = re.search(r"(?:\r\n|\r|\n)(?=[^ \t\r\n])", source[payload_end:])
                stop = payload_end + boundary.end() if boundary else len(source)
                for index in range(payload_end, stop):
                    if actual[index] == Category.VERBATIM and expected[index] not in {
                        Category.VERBATIM,
                        Category.INTERPOLATION,
                    }:
                        allowed[index] = "relative-verbatim-dedent"
        if token.type == "ERROR":
            # Scanner recovery can retain a nested quote's raw background after
            # its real/synthetic closer. Exempt only the rejected literal's
            # STRING suffix, never the recovered statements beyond its extent.
            for position in invalid_escapes:
                nested = [
                    part
                    for part in tokens
                    if part.type == "TEMPLATE_START"
                    and token.start_pos < part.start_pos < position < token.end_pos
                    and any(
                        hole.type == "INTERP_START"
                        and token.start_pos <= hole.start_pos < part.start_pos
                        for hole in tokens
                    )
                ]
                if nested:
                    for index in range(offsets[position], end):
                        if actual[index] == Category.ERROR and expected[index] == Category.STRING:
                            allowed[index] = "invalid-interpolation-escape-recovery"
            spelling = source[start:end]
            if spelling.startswith(('"', "'")):
                reason = (
                    "invalid-template-escape-recovery"
                    if any(
                        token.start_pos <= position < token.end_pos for position in invalid_escapes
                    )
                    else "rejected-template-diagnostics"
                )
                if online is None:
                    # Drop retroactive diagnostics, retaining real raw-token/escape evidence.
                    online = _characters(
                        source,
                        [
                            (offsets[a], offsets[b], category)
                            for a, b, category in _recovered_spans(
                                text, [part for part in tokens if part.type != "ERROR"]
                            )
                        ],
                    )
                failure = min(
                    (offsets[p] for p in invalid_escapes if token.start_pos <= p < token.end_pos),
                    default=end,
                )
                buffered = (
                    _buffered_code_evidence(source, start, failure)
                    if spelling.startswith(('"""', "'''"))
                    else {}
                )
                for index in range(start, failure):
                    category = buffered.get(index, online[index])
                    if expected[index] == Category.ERROR and (
                        actual[index] == category
                        or (
                            source[index] in "\r\n"
                            and actual[index] == Category.TEXT
                            and category == Category.STRING
                        )
                    ):
                        allowed[index] = reason
                # Only this rejected owner's real closer after failure may be ERROR.
                for closing_index, closing in enumerate(tokens):
                    if (
                        closing_owners.get(closing_index) == token.start_pos
                        and failure <= offsets[closing.start_pos]
                        and token.start_pos <= closing.start_pos < closing.end_pos <= token.end_pos
                    ):
                        for index in range(offsets[closing.start_pos], offsets[closing.end_pos]):
                            if (
                                actual[index] == Category.ERROR
                                and expected[index] == Category.STRING
                            ):
                                allowed[index] = reason
            elif spelling.startswith("$") and any(
                part.type == "VERBATIM_START" and part.start_pos == token.start_pos
                for part in tokens
            ):
                evidence = _verbatim_evidence(source, start, end)
                for index in range(start, end):
                    category = evidence[index - start]
                    if expected[index] == Category.ERROR and (
                        actual[index] == category
                        or (
                            actual[index] == Category.TEXT
                            and category in {Category.VERBATIM, Category.TEXT}
                            and (source[index] in "\r\n" or index in blank_indentation)
                        )
                    ):
                        allowed[index] = "rejected-verbatim-structure"
    for index, category in _native_tail_evidence(source).items():
        if actual[index] == category and actual[index] != expected[index]:
            allowed[index] = "native-multiline-recovery-tail"
    return allowed


def test_divergences_do_not_exempt_unrelated_or_payload_code() -> None:
    for source, word in [
        ('"""one\ntwo""" let x = 1', "two"),
        ("$\n  hello %{value}\nnext", "value"),
        ("def f() =\n  let x = $\n    hi %{value}\n  print(1)", "value"),
        ('"bad\\q"\nlet x = 1', "let"),
        ('"%{ "bad\\q" }"\nlet x=1', "let"),
        ('$ hi %{ "bad\\q" }\nlet x=1', "let"),
        ("[$\n  x\n]\nlet x=1", "x"),
        ('"%{ $\n  x\n}"\nlet x=1', "x"),
        ("$ hi\nlet x = 1", "let"),
        ("$\rlet x=1", "let"),
        ("$\r\nlet x=1", "let"),
        ("[$ true]\rlet x=1", "let"),
        ("[$ true]\rlet x=1", "true"),
        ("[$\n  x\nlet x=1", "x"),
        ("[$\n  x\nlet x=1", "let"),
    ]:
        actual = _project(source, evaluate(AGL_GRAMMAR, source))
        expected = _project(source, lexical_spans(source))
        index = source.index(word)
        actual[index] = (
            Category.VERBATIM if expected[index] != Category.VERBATIM else Category.ERROR
        )
        assert actual[index] != expected[index], source
        assert index not in _allowed_differences(source, actual, expected), source


def test_context_projection_does_not_collapse_core_categories() -> None:
    for source, word, category in [
        ("record Box\n  value: int", "int", Category.TYPE),
        ('@doc("text") def f() = 12', "12", Category.NUMBER),
        ("import std/text\nlet x = true", "true", Category.KEYWORD_CONSTANT),
        ('"with"', "with", Category.STRING),
    ]:
        expected = _project(source, lexical_spans(source))
        start = source.index(word)
        assert expected[start : start + len(word)] == [category] * len(word), source


def test_symmetric_projection_does_not_erase_core_regressions() -> None:
    for source, spelling, replacement in [
        ("record Box", "record", Category.ATTRIBUTE),
        ("record Box", "Box", Category.NUMBER),
        ("import std/text", "std", Category.ERROR),
        ("@tag(12)", "12", Category.TYPE),
        ("int", "int", Category.NAME),
        ("print(1)", "print", Category.NAME),
        ("true", "true", Category.NAME),
        ("12", "12", Category.MODULE),
        ("?2", "?2", Category.CONSTRUCTOR),
        ("x = 1", "=", Category.MODULE),
        ("# import", "import", Category.KEYWORD),
        ('"scope"', "scope", Category.KEYWORD),
        ('"\\\\n"', "\\\\n", Category.ATTRIBUTE),
        ('"%${HOME}"', "%${HOME}", Category.MODULE),
        ('"%{ x }"', "%{", Category.ATTRIBUTE),
        ("$ import", "import", Category.KEYWORD),
        ('"bad\\\\q"', "\\\\q", Category.TYPE),
    ]:
        spans = evaluate(AGL_GRAMMAR, source)
        expected = _project(source, spans)
        start = source.index(spelling)
        end = start + len(spelling)
        # Split at source boundaries: simulate a wrong core classification rather
        # than relying on the grammar's current span coalescing.
        mutated: list[Span] = []
        for a, b, category in spans:
            if a < start:
                mutated.append((a, min(b, start), category))
            if a < end and b > start:
                mutated.append((max(a, start), min(b, end), replacement))
            if b > end:
                mutated.append((max(a, end), b, category))
        assert _project(source, mutated) != expected, source


@pytest.mark.parametrize("category", [Category.FUNCTION, Category.LOCAL, Category.PARAMETER])
def test_semantic_only_roles_project_to_plain_names(category: Category) -> None:
    source = "let value = 1"
    spans = lexical_spans(source)
    overlay = [(a, b, category if source[a:b] == "value" else original) for a, b, original in spans]
    assert _project(source, overlay) == _characters(source, spans)


@pytest.mark.parametrize("newline", ["\r\n", "\r"])
def test_context_projection_uses_original_newline_offsets(newline: str) -> None:
    source = newline.join(
        ["record Box", "  value: int", "let b = Box(1)", "scope s", "end", "s with x"]
    )
    expected = _project(source.replace(newline, "\n"), lexical_spans(source.replace(newline, "\n")))
    expanded: list[Category] = []
    for character, category in zip(source.replace(newline, "\n"), expected, strict=True):
        expanded.extend([category] * (len(newline) if character == "\n" else 1))
    assert _project(source, lexical_spans(source)) == expanded
    assert _project(source, evaluate(AGL_GRAMMAR, source)) == expanded


@pytest.mark.parametrize("newline", ["\n", "\r\n", "\r"])
def test_relative_verbatim_divergence_uses_original_newline_offsets(newline: str) -> None:
    source = newline.join(["def f() =", "  let x = $", "    hi %{value}", "  print(1)"])
    case = _comparison("relative-newlines", source)
    _assert_conformance(case)
    assert "relative-verbatim-dedent" in case.allowed.values()
    assert source.index("value") not in case.allowed


def test_diagnosed_literal_exemptions_reject_core_mutations() -> None:
    for source, spelling, replacement in [
        ('"bad\\n', "bad", Category.NUMBER),
        ('"bad\\n', "\\n", Category.NUMBER),
        ('"bad\\n', "\\n", Category.STRING),
        ('"""bad\\n%{1\nlet x=1', "\\n", Category.NUMBER),
        ('"""bad\\n%{1\ntail""" let x=1', "let", Category.STRING),
        ('"abc\\n%{1} tail', "tail", Category.NUMBER),
        ('"bad\\q"\nlet x=1', "bad", Category.NUMBER),
        ('"bad\\q suffix"\nlet x=1', "suffix", Category.STRING),
        ('"bad\\q"\nlet x=1', "let", Category.STRING),
    ]:
        case = _comparison("diagnosed-literal-mutation", source)
        _assert_conformance(case)
        index = source.index(spelling)
        assert case.actual[index] != replacement, source
        case.actual[index] = replacement
        assert index not in _allowed_differences(source, case.actual, case.expected), source


def test_rejected_literal_closer_exemption_keeps_nested_delimiters_strict() -> None:
    for before_failure, nested in [
        (False, "'"),
        (False, "'''"),
        (True, "'"),
        (True, "'''"),
        (True, '"'),
        (True, '"""'),
    ]:
        for complete in [
            False,
            True,
        ]:
            for outer in [
                '"',
                '"""',
            ]:
                hole = "%{ " + nested + "hi" + nested + " }"
                body = "abc" + hole + " tail\\q" if before_failure else "abc\\q" + hole + " tail"
                source = outer + body + (outer if complete else "")
                case = _comparison("nested-delimiters-around-failure", source)
                _assert_conformance(case)
                opening = source.index(nested + "hi", len(outer))
                closing = opening + len(nested) + len("hi")
                replacement = Category.ERROR if before_failure else Category.STRING
                for start in (opening, closing):
                    positions = range(start, start + len(nested))
                    assert all(case.actual[index] != replacement for index in positions), (
                        outer,
                        complete,
                        before_failure,
                        nested,
                    )
                    mutated = case.actual.copy()
                    for index in positions:
                        mutated[index] = replacement
                    assert (
                        not set(positions)
                        & _allowed_differences(source, mutated, case.expected).keys()
                    ), (outer, complete, before_failure, nested)
                if complete:
                    positions = range(len(source) - len(outer), len(source))
                    assert all(case.actual[index] == Category.ERROR for index in positions), (
                        outer,
                        complete,
                        before_failure,
                        nested,
                    )
                    assert all(case.expected[index] == Category.STRING for index in positions), (
                        outer,
                        complete,
                        before_failure,
                        nested,
                    )
                    assert all(
                        case.allowed[index] == "invalid-template-escape-recovery"
                        for index in positions
                    ), (outer, complete, before_failure, nested)
                    mutated = case.actual.copy()
                    for index in positions:
                        mutated[index] = Category.NUMBER
                    assert (
                        not set(positions)
                        & _allowed_differences(source, mutated, case.expected).keys()
                    ), (outer, complete, before_failure, nested)


def test_buffered_hole_exemptions_require_exact_code_evidence() -> None:
    for source, spelling, replacement in [
        ('""" payload %{1 """', "1", Category.KEYWORD),
        ('"""%{1', "%{1", Category.STRING),
        ("'''%{1\nlet x=1", "1", Category.KEYWORD),
        ('"""%{let x = 12 + \'hi\'\nlet y=2', "let", Category.NUMBER),
        ('"""%{let x = 12 + \'hi\'\nlet y=2', "12", Category.STRING),
        ('"""%{let x = 12 + \'hi\'\nlet y=2', "hi", Category.KEYWORD),
        ('"""%{let x = 12 + \'hi\'\nlet y=2', "+", Category.NUMBER),
        ('"""%{let x = 12 + \'hi\'\nlet y=2', " ", Category.STRING),
        ('"""%{1\t+ 2', "\t", Category.NUMBER),
        ('"""%{ # }', "#", Category.KEYWORD),
        ('"""%{let x = 12 + \'hi\' }', "let", Category.NUMBER),
        ('"""%{let x = 12 + \'hi\' }', "12", Category.KEYWORD),
        ('"""%{let x = 12 + \'hi\' }', "hi", Category.KEYWORD),
        ('"""%{let x = 12 + \'hi\' }', "+", Category.NUMBER),
        ('"""%{let x = 12 + \'hi\' }', " ", Category.OPERATOR),
        ('"""%{let x = 12 + \'hi\' }', "12", Category.ERROR),
        ('"""%{let x = 12 + \'hi\' }\nlet y=2', "12", Category.OPERATOR),
        ('"""%{ {1: {2: {3: 4}}} }', "4", Category.KEYWORD),
        ('"""%{ {1: \'%{2}\'} }', "2", Category.KEYWORD),
    ]:
        case = _comparison("buffered-hole-mutation", source)
        _assert_conformance(case)
        index = source.index(spelling)
        assert case.actual[index] == case.expected[index] or index in case.allowed, source
        assert case.actual[index] != replacement, source
        positions = range(index, index + len(spelling))
        for position in positions:
            case.actual[position] = replacement
        assert (
            not set(positions) & _allowed_differences(source, case.actual, case.expected).keys()
        ), source


def test_buffered_holes_keep_eof_and_recovery_bounds() -> None:
    for source in [
        '"""%{1',
        '"""%{1\n# recovered comment\nlet x=1',
        '"""%!{1\nlet x=1',
        "'''%{1\nlet x=1",
        '"""%{let x = 12 + \'hi\'\nlet y=2',
        '"""%{ {1: {2: {3: 4}}} }',
        '"""%{ {1: \'%{2}\'} }',
    ]:
        case = _comparison("buffered-hole-bounds", source)
        _assert_conformance(case)
        assert source.index("%") in case.allowed, source
        if "\nlet" in source:
            recovered = source.index("\nlet") + 1
            evidence = _native_tail_evidence(source)
            assert case.actual[recovered:] == [
                evidence[index] for index in range(recovered, len(source))
            ], source
            assert set(case.allowed.values()) <= {
                "rejected-template-diagnostics",
                "native-multiline-recovery-tail",
            }, source


def test_buffered_hole_topology_rejects_fabricated_delimiters() -> None:
    for source, positions in [
        ('"""%{foo%{1}}', (8, 9, 11)),
        ('"""%{foo%{1}', (8, 9, 11)),
        ('"""%{ {1: 2} }', (6, 11)),
        ('"""%{ {1: \'%{2}\'} }', (13, 16)),
        ('"""\\%{1}', (4, 5, 7)),
        ('"""%{ \'foo\\%{1}\' }', (11, 12, 14)),
    ]:
        case = _comparison("fabricated-hole-delimiters", source)
        _assert_conformance(case)
        for changed in [positions, *((position,) for position in positions)]:
            mutated = case.actual.copy()
            for index in changed:
                assert mutated[index] != Category.INTERPOLATION, source
                mutated[index] = Category.INTERPOLATION
            allowed = _allowed_differences(source, mutated, case.expected)
            assert not set(changed) & allowed.keys(), source


@pytest.mark.parametrize("nested", ["'%{2}'", "'''%{2}'''"])
def test_buffered_parent_retains_real_nested_quoted_hole_evidence(nested: str) -> None:
    source = '"""%{ {1: ' + nested + "} }"
    case = _comparison("real-nested-quoted-hole", source)
    _assert_conformance(case)
    opening = source.index("%{", source.index("%{") + 2)
    assert all(index in case.allowed for index in range(opening, opening + 4))
    for index, replacement in [(opening, Category.PUNCTUATION), (opening + 2, Category.NAME)]:
        mutated = case.actual.copy()
        mutated[index] = replacement
        assert index not in _allowed_differences(source, mutated, case.expected)


def test_incomplete_nested_triple_hole_has_a_live_bounded_divergence() -> None:
    for suffix in [
        "",
        "\nmore literal",
    ]:
        for quote in [
            '"""',
            "'''",
        ]:
            source = quote + " payload %{1 " + quote + suffix
            case = _comparison("unfinished-nested-triple", source)
            _assert_conformance(case)
            opening = source.index("%{")
            assert all(
                case.allowed[index] == "incomplete-triple-buffering"
                for index in range(opening, opening + 4)
            ), (quote, suffix)
            assert not set(range(opening)) & case.allowed.keys(), (quote, suffix)
            for index, replacement in [
                (source.index("payload"), Category.NUMBER),
                (opening, Category.STRING_ESCAPE),
                (opening + 1, Category.PUNCTUATION),
                (opening + 2, Category.VERBATIM),
                (opening + 3, Category.NUMBER),
                (opening + 4, Category.NUMBER),
            ]:
                mutated = case.actual.copy()
                mutated[index] = replacement
                assert index not in _allowed_differences(source, mutated, case.expected), (
                    quote,
                    suffix,
                )


def test_valid_escapes_in_unterminated_strings_are_not_invalid_escape_divergences() -> None:
    for source in [
        '"bad\\n',
        '"bad\\n\nlet x=1',
        '"bad\\n\n# recovered comment\nlet x=1',
        "'bad\\t",
    ]:
        actual = _project(source, evaluate(AGL_GRAMMAR, source))
        expected = _project(source, lexical_spans(source))
        _assert_conformance(_comparison("valid-escape-recovery", source))
        assert (
            "invalid-template-escape-recovery"
            not in _allowed_differences(source, actual, expected).values()
        ), source


def test_aborted_templates_do_not_leak_states_into_recovered_code() -> None:
    for source in [
        '"""bad\\q\nlet x=1',
        "'''bad\\uD800\nlet x=1",
        '"%{ {{{1\nlet x=1',
        '"""%{ {{{1\nlet x=1',
        '"""%{ "bad\\q\nlet x=1',
        '"%{ "bad\\q" }"\nlet x=1',
        '$ hi %{ "bad\\q" }\nlet x=1',
        '"""%{ "bad\\q" }"""\nlet x=1',
        "$ hi %{ {{{1\nlet x=1",
        "$\n  hi %{ {{{1\nlet x=1",
        '"%{ {{{1\nlet x=1\n}',
        '"""%{ {{{1\nlet x=1\n}',
    ]:
        actual = _project(source, evaluate(AGL_GRAMMAR, source))
        expected = _project(source, lexical_spans(source))
        start = source.index("let")
        evidence = _native_tail_evidence(source)
        if start in evidence:
            assert actual[start:] == [evidence[index] for index in range(start, len(source))], (
                source
            )
        else:
            assert actual[start:] == expected[start:], source
            assert (
                not set(range(start, len(source)))
                & _allowed_differences(source, actual, expected).keys()
            ), source
        _assert_conformance(_comparison("recovery", source))


def test_holes_track_only_curly_nesting_and_recover_at_line_end() -> None:
    for opening, closing in [
        ('"', '"'),
        ("'", "'"),
        ('"""', '"""'),
        ("'''", "'''"),
        ("$ hi ", ""),
        ("$\n  hi ", ""),
    ]:
        for newline in [
            "\n",
            "\r\n",
            "\r",
        ]:
            for body, complete in (
                ("{1: 2) }", False),
                ("{1: 2] }", False),
                ("([{1: 2)]}", False),
                ("{[1) } (", False),
                ("{1: 2) } }", True),
                ("{1: 2] } }", True),
                ("([1 }", True),
                ("([{1: 2)]} }", True),
                ("{[1) } }", True),
                ('{1: "})] %{ {2: 3) } }"} }', True),
                ("{1: '}([ %{ [2 }'} }", True),
            ):
                source = (
                    opening + "%{ " + body + (closing if complete else "") + "\nlet x=1"
                ).replace("\n", newline)
                case = _comparison("mixed-hole-brackets", source)
                recovered = source.index("let")
                if len(closing) == 3 and not complete:
                    assert case.actual[recovered:] == [Category.STRING] * (
                        len(source) - recovered
                    ), (newline, opening, closing)
                    assert set(case.allowed.values()) <= {
                        "rejected-template-diagnostics",
                        "native-multiline-recovery-tail",
                    }, (newline, opening, closing)
                else:
                    assert case.actual[recovered:] == case.expected[recovered:], source
                    assert case.actual[recovered : recovered + 3] == [Category.KEYWORD] * 3, source
                    assert not set(range(recovered, len(source))) & case.allowed.keys(), source
                _assert_conformance(case)


def test_root_brackets_keep_all_bracket_depth_across_lines() -> None:
    for newline in [
        "\n",
        "\r\n",
        "\r",
    ]:
        for closing in ")]}":
            for opening in "([{":
                source = f"{opening}1{newline}{closing} $ hi{newline}let x=1"
                actual = _characters(source, evaluate(AGL_GRAMMAR, source))
                assert actual == _characters(source, lexical_spans(source)), (
                    opening,
                    closing,
                    newline,
                )
                start = source.index("$")
                assert actual[start : start + 4] == [Category.VERBATIM] * 4, (
                    opening,
                    closing,
                    newline,
                )


@pytest.mark.parametrize("source", ['"%{ # }" let x=1', '"%{ {1: #} }" let x=1'])
def test_hash_in_interpolation_is_error_not_comment(source: str) -> None:
    assert _characters(source, evaluate(AGL_GRAMMAR, source)) == _characters(
        source, lexical_spans(source)
    )


def test_rejected_bracketed_verbatim_does_not_open_a_payload() -> None:
    for source in [
        "[$\n  x\n]\nlet x=1",
        "({[$\n  x\n]})\nlet x=1",
        "[ $ true ]\nlet x=1",
        '"%{ $\n  x\n}"\nlet x=1',
        "$ hi %{ $\n  x\n}\nlet x=1",
    ]:
        case = _comparison("bracketed-verbatim", source)
        _assert_conformance(case)
        word = "x" if "x\n" in source else "true"
        start = source.index(word)
        assert case.actual[start : start + len(word)] == case.expected[start : start + len(word)], (
            source
        )
        assert start not in case.allowed, source
        recovered = source.index("let")
        assert case.actual[recovered:] == case.expected[recovered:], source
        assert not set(range(recovered, len(source))) & case.allowed.keys(), source


def test_rejected_verbatim_prefix_requires_verbatim_evidence() -> None:
    for replacement in [
        Category.NUMBER,
        Category.NAME,
        Category.STRING,
    ]:
        for newline in [
            "\n",
            "\r\n",
            "\r",
        ]:
            source = "$" + newline + "let x=1"
            case = _comparison("rejected-verbatim-prefix", source)
            _assert_conformance(case)
            assert case.allowed[0] == "rejected-verbatim-structure", (newline, replacement)
            case.actual[0] = replacement
            assert 0 not in _allowed_differences(source, case.actual, case.expected), (
                newline,
                replacement,
            )


def test_rejected_verbatim_extent_keeps_payload_and_recovery_categories_strict() -> None:
    for source, spelling, replacement in [
        ("$\nlet x=1", "\n", Category.NUMBER),
        ("$\n ", " ", Category.NUMBER),
        ('$ hi %{ "bad\\q" }\nlet x=1', "\\q", Category.VERBATIM),
        ("$\n  hi %{ # }\n x\nlet x=1", "#", Category.TEXT),
        ("$\n  hi %{1}\n x\nlet x=1", "%{", Category.VERBATIM),
        ("$\n  hi %{1}\n x\nlet x=1", "1}", Category.VERBATIM),
        ("$\n  hi\n x\nlet x=1", "hi", Category.TEXT),
        ("$\n  hi\n x\nlet x=1", "hi", Category.KEYWORD),
        ("$\n  hi\n x\nlet x=1", "x\n", Category.NUMBER),
        ("$\nlet x=1", "let", Category.VERBATIM),
        ("[$\n  x\n]\nlet x=1", "x\n", Category.VERBATIM),
    ]:
        case = _comparison("rejected-verbatim-mutation", source)
        _assert_conformance(case)
        index = source.index(spelling)
        assert case.actual[index] != replacement, source
        case.actual[index] = replacement
        assert index not in _allowed_differences(source, case.actual, case.expected), source


def test_verbatim_trailing_blank_line_indentation_is_trivia() -> None:
    source = "$\n  hello\n  \nlet x=1"
    actual = _characters(source, evaluate(AGL_GRAMMAR, source))
    start = source.index("  \n")
    assert actual[start : start + 3] == [Category.TEXT] * 3


@pytest.mark.parametrize("newline", ["\n", "\r\n", "\r"])
def test_cross_line_builtin_call_has_only_a_name_spelling_divergence(newline: str) -> None:
    source = f"(print{newline} (1))"
    assert isinstance(parse_program(source).body.items[0], Call)
    actual = _project(source, evaluate(AGL_GRAMMAR, source))
    expected = _project(source, lexical_spans(source))
    allowed = _allowed_differences(source, actual, expected)
    assert allowed == dict.fromkeys(range(1, 6), "cross-line-builtin-call")
    assert all(a == e or index in allowed for index, (a, e) in enumerate(zip(actual, expected)))


def test_core_constructs_and_malformed_prefixes_are_total_and_conform() -> None:
    for source in [
        "let x = 123.45 + ?1 and true",
        'import std/text\n@doc("abc") record Box\n  value: int',
        '@!doc("abc")\n@!allow("tab-indentation")\n\nscope s\n  @!doc("x")\nend s',
        '"abc\\n%{ {1: print(2)} }%${HOME}"',
        '"abc ${HOME} %$ %${} %${HOME"',
        "$ abc ${HOME} %${HOME} %$ %${} %${HOME\nlet x=1",
        "'abc\\t%{ {1: print(2)} }'",
        '"""abc\ndef %{ {1: print(2)} }"""',
        "$ hello %{ {1: print(2)} }\nlet x=1",
        '"%{ "bad\\q" }"\nlet x=1',
        '$ hi %{ "bad\\q" }\nlet x=1',
        "[$\n  x\n]\nlet x=1",
        "[$\n  x\nlet x=1",
        "$\n  hi\n  \n  bye\nlet x=1",
        "def f() =\n  let x = $\n    hi %{value}\n  print(1)",
        '"""bad\\q\nlet x=1',
        '"%{ {{{1\nlet x=1\n}',
        '"%{ # }" let x=1',
        '"""%{ {1: 2) }\nlet x=1',
        '"""%{ {1: 2] }\nlet x=1',
        '"%{ ([1 }"\nlet x=1',
        "$ hi %{ ([{1: 2)]} }\nlet x=1",
        '"bad\\uD800"\nlet x=1',
        '"bad\\u12z4"\nlet x=1',
        "'bad\\q'\nlet x=1",
        '"unfinished\\',
        '"%${bad name} %{x}"',
        "αname 𐐀name + 😀 ++ ≤ ?12 １２ @ () [] {} # comment",
    ]:
        for end in range(len(source) + 1):
            _assert_conformance(_comparison(f"prefix-{end}", source[:end]))


def _comparison(name: str, source: str) -> Comparison:
    approximate = evaluate(AGL_GRAMMAR, source)
    exact = lexical_spans(source)
    actual = _project(source, approximate)
    return Comparison(
        name, source, actual, actual if approximate == exact else _project(source, exact)
    )


@pytest.mark.parametrize("cases", lexical_corpus_batches(), ids=lambda cases: cases[0][0])
def test_full_corpus_conformance(cases: tuple[tuple[str, str], ...]) -> None:
    for case in cases:
        comparison = _comparison(*case)
        _assert_conformance(comparison)


def _assert_conformance(case: Comparison) -> None:
    unexpected = [
        (index, case.source[max(0, index - 20) : index + 30], expected, actual)
        for index, (actual, expected) in enumerate(zip(case.actual, case.expected, strict=True))
        if actual != expected and index not in case.allowed
    ]
    assert not unexpected, (case.name, unexpected[:10])


def _assert_mutations_are_rejected(
    case: Comparison, positions: set[int], replacement: Category
) -> None:
    """No position is exempt once it holds *replacement*; each is judged by itself alone."""
    mutated = [
        replacement if index in positions else category
        for index, category in enumerate(case.actual)
    ]
    exempt = positions & _allowed_differences(case.source, mutated, case.expected).keys()
    assert not exempt, (replacement, sorted(exempt))


DIVERGENCE_WITNESSES = [
    ("native-multiline-recovery-tail", '"""%{1\nlet x=1'),
    ("literal-line-delimiters", '"""one\ntwo"""'),
    ("relative-verbatim-dedent", "def f() =\n  let x = $\n    hello\n  print(1)"),
    ("invalid-template-escape-recovery", '"bad\\q"\nlet x=1'),
    ("invalid-interpolation-escape-recovery", '"%{ "bad\\q" }"\nlet x=1'),
    ("invalid-interpolation-escape-recovery", '$ hi %{ "bad\\q" }\nlet x=1'),
    ("rejected-template-diagnostics", '"bad\\n\nlet x=1'),
    ("rejected-verbatim-structure", "$\nlet x=1"),
    ("rejected-verbatim-structure", "$\n  hi %{1}\n x\nlet x=1"),
    ("deferred-verbatim-bracket-diagnostic", "[$\n  x\nlet x=1"),
    ("cross-line-builtin-call", "(print\n (1))"),
    ("incomplete-triple-buffering", '"""abc %{ {1: print(2)} }'),
    ("incomplete-triple-buffering", '""" payload %{1 """'),
    ("verbatim-blank-indentation", "$\n  hi\n  \n  bye\nlet x=1"),
]


@pytest.mark.parametrize("newline", ["\n", "\r\n", "\r"])
def test_native_recovery_tail_requires_owner_and_per_position_evidence(newline: str) -> None:
    sources = [
        '"""%{1\ntail\\n %{2} tail""" let after=3',
        '"""bad\\q consumed"""\ntail\\n %{2} tail""" let after=3',
        '"""%{1\ntail\\n %{2}',
        '"""%{1\ntail\\q',
        "$\n  hi %{1\n  tail %{2}\nlet after=3",
    ]
    for source in sources:
        source = source.replace("\n", newline)
        case = _comparison("native-owner-tail", source)
        _assert_conformance(case)
        evidence = _native_tail_evidence(source)
        assert evidence
        mutable: set[int] = set()
        for spelling in ["tail", "\\n", "\\q", "%{2}"]:
            start = source.find(spelling, source.index(newline) + len(newline))
            if start < 0:
                continue
            mutable |= set(range(start, start + len(spelling)))
        for replacement in (
            Category.ERROR,
            Category.COMMENT,
            Category.TYPE,
            Category.NUMBER,
            Category.STRING,
        ):
            replaced = {index for index in mutable if evidence[index] != replacement}
            _assert_mutations_are_rejected(case, replaced, replacement)
        if "let after" in source:
            following = source.index("let after")
            assert following not in evidence
            assert case.actual[following:] == case.expected[following:]
            mutated = case.actual.copy()
            mutated[following] = Category.STRING
            assert following not in _allowed_differences(source, mutated, case.expected)


def test_successive_native_recoveries_keep_live_owner_evidence() -> None:
    for source in [
        *(source for source, _, _ in SUCCESSIVE_FRAME_CASES),
        "  let s = $ \n    hi %{1\n    tail %{2\n    more\nlet after=3",
        "\tlet s = $\t\n\t\thi %{1\n\t\ttail %{2\n\t\tmore\nlet after=3",
    ]:
        for newline in [
            "\n",
            "\r\n",
            "\r",
        ]:
            source = source.replace("\n", newline)
            case = _comparison("successive-native-recovery", source)
            _assert_conformance(case)
            evidence = _native_tail_evidence(source)
            second = source.index("tail")
            assert evidence[second] == (Category.VERBATIM if "$" in source else Category.STRING), (
                source
            )
            opening = source.index("%{", second)
            assert evidence[opening] == Category.INTERPOLATION, source
            assert any(
                reason == "native-multiline-recovery-tail" for reason in case.allowed.values()
            ), source
            following = source.index("let after")
            assert not set(range(following, len(source))) & evidence.keys(), source
            assert case.actual[following:] == case.expected[following:], source


@pytest.mark.parametrize(
    "source",
    [
        '"""%{1\nx %{let n=2 + \'%{3}\'} %{4\ny %{5\nz""" let after=6',
        "$ \n  hi %{1\n  x %{let n=2 + '%{3}'} %{4\n  y %{5\n  z\nlet after=6",
    ],
)
def test_successive_native_recovery_rejects_each_core_category_mutation(source: str) -> None:
    case = _comparison("successive-native-mutations", source)
    # Mutations must fail even when the unmutated comparison is not consulted.
    for replacement in set(Category) - _CONTEXT_ROLES:
        mutated = {
            index
            for index in range(source.index("x"), len(source))
            if replacement not in {case.actual[index], case.expected[index]}
        }
        _assert_mutations_are_rejected(case, mutated, replacement)
    _assert_conformance(case)


def test_every_divergence_has_a_handwritten_witness() -> None:
    assert {name for name, _ in DIVERGENCE_WITNESSES} == DIVERGENCES.keys()


def test_divergence_list_is_reasoned_and_not_stale() -> None:
    for divergence, source in DIVERGENCE_WITNESSES:
        assert DIVERGENCES[divergence], source
        case = _comparison(divergence, source)
        _assert_conformance(case)
        assert any(
            reason == divergence and case.actual[index] != case.expected[index]
            for index, reason in case.allowed.items()
        ), divergence
