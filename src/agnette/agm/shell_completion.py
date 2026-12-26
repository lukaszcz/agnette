"""The completion protocols of Typer's installed shell scripts, safe for any text.

zsh evaluates what a completion run prints, bash splits and globs it and inserts
it unquoted, fish and PowerShell split it into fields. Each class here replaces
Typer's for one shell: candidates reach the command line as they are, and neither
they nor help texts are read as shell code. Bash's installed script also passes the
command line and cursor position.

A candidate is handled as the whole word it completes, so one offered after
``--flag=`` starts with ``--flag=``.
"""

from __future__ import annotations

import os
import re
import string
from typing import cast

import click
from click.shell_completion import split_arg_string
from typer import _completion_shared
from typer._click.shell_completion import (
    CompletionItem,
    ShellComplete,
    _is_incomplete_argument,
    _is_incomplete_option,
    _resolve_context,
    _resolve_incomplete,
    add_completion_class,
)
from typer._completion_classes import (
    BashComplete,
    FishComplete,
    PowerShellComplete,
    ZshComplete,
)
from typer.core import TyperOption

from agnette.core.path import expand_home
from agnette.util.unicode import surrogate_index

# Characters bash splits words at that a candidate or a ``--flag=value`` word may hold.
_BASH_WORD_BREAKS = frozenset("=:@")
_BASH_BARE = frozenset(string.ascii_letters + string.digits + "_-./:=@%+,")
# Words bash would not read, or would expand, however else they were quoted. A glob
# character must not reach the pattern bash matches against file names.
_BASH_ANSI_C = {
    "\n": "$'\\n'",
    "\x1b": "$'\\e'",  # Click strips escape sequences from its output.
    "*": "$'\\x2a'",
    "?": "$'\\x3f'",
    "[": "$'\\x5b'",
}
# What each ``$'...'`` escape above stands for.
_BASH_ESCAPE = re.compile(r"\\(?:x([0-9a-f]{2})|(.))", re.DOTALL)
_BASH_ESCAPED = {"n": "\n", "e": "\x1b"}
# One piece of a bash word; an unclosed quote is what no other quoting matches.
_BASH_PIECE = re.compile(
    r"\\(?P<escaped>.)"
    r"|\$'(?P<ansi>(?:[^'\\]|\\.)*)'"
    r"|'(?P<single>[^']*)'"
    r'''|"(?P<double>(?:[^"\\]|\\.)*)"'''
    r"""|(?P<open>\$?['"])"""
    r"|(?P<trailing>\\$)"
    r"|(?P<plain>[^\\])",
    re.DOTALL,
)
_POWERSHELL_BARE = re.compile(r"[\w./\\=+:~-]*[\w./\\=+~-]")
# The matching ``_arguments`` applies, which partial words like ``--s-j`` rely on.
_ZSH_MATCHER = "r:|[_-]=* r:|=*"

# A status, not a candidate, so older installed scripts never insert a protocol marker.
_BASH_NO_FALLBACK = 3
_BASH_SCRIPT = rf"""
%(complete_func)s() {{
    local IFS=$'\n' status=0
    COMPREPLY=( $( env COMP_WORDS="${{COMP_WORDS[*]}}" \
                   COMP_CWORD=$COMP_CWORD COMP_LINE="$COMP_LINE" COMP_POINT=$COMP_POINT \
                   %(autocomplete_var)s=complete_bash "$1" ) ) || status=$?
    [[ $status == {_BASH_NO_FALLBACK} ]] && compopt +o default
    return 0
}}

complete -o default -F %(complete_func)s %(prog_name)s
"""

# Fish checks the condition before asking for the candidates. Reuse that reply.
_FISH_SCRIPT = r"""
function %(complete_func)s
    set -g %(complete_func)s_items (env %(autocomplete_var)s=complete_fish \
        _TYPER_COMPLETE_FISH_ACTION=get-args-if-any _TYPER_COMPLETE_ARGS=(commandline -cp) \
        %(prog_name)s)
    or begin
        set -eg %(complete_func)s_items
        return 1
    end
end

function %(complete_func)s_candidates
    printf '%%s\n' $%(complete_func)s_items
    set -eg %(complete_func)s_items
end

complete --command %(prog_name)s --no-files --condition %(complete_func)s \
    --arguments '(%(complete_func)s_candidates)'
"""


def zsh_quote(text: str) -> str:
    """Return *text* as one zsh word holding no blank, which ``eval $(...)`` would rewrite."""

    def quoted(char: str) -> str:
        if char in "\\'":
            return f"\\{char}"
        if char <= " " or char == "\x7f":
            return f"\\x{ord(char):02x}"
        return char

    return f"$'{''.join(map(quoted, text))}'"


def bash_quote(text: str, quote: str = "") -> str:
    """Return *text* as typed into a bash command line.

    *quote* is the quote character left open before it, if any. The result quotes each
    character by itself, so the quoting of a prefix is a prefix of the quoting.

    A quote left open may be that of ``$'``, where a backslash escapes, so backslashes
    leave the quotes too.

    Bash applies pathname expansion to every candidate, and bash 5.0 takes a word
    holding a backslash for a pattern. So no backslash protects anything, and dropping
    them all leaves no live code. What remains on bash 5.0, for a candidate holding a
    backslash (for a backslash, newline, escape or ``*?[``): ``nullglob`` drops it, and
    under ``failglob`` bash reports no match and discards the typed line.
    """

    def unquoted(char: str) -> str:
        if char in _BASH_ANSI_C:
            return _BASH_ANSI_C[char]
        if char in _BASH_BARE or not char.isascii():
            return char
        return '''"'"''' if char == "'" else f"'{char}'"

    def quoted(char: str) -> str:
        if not quote:
            return unquoted(char)
        # Left inside the quotes unless special there, or to the glob (``(``).
        special = char in _BASH_ANSI_C or char in (quote, "(", "\\")
        if special or (quote == '"' and char in "$`!"):
            return f"{quote}{unquoted(char)}{quote}"
        return char

    return "".join(map(quoted, text))


def powershell_quote(text: str) -> str:
    """Return *text* as one PowerShell argument."""
    if _POWERSHELL_BARE.fullmatch(text):
        return text
    # PowerShell reads the typographic single quotes as quotes too.
    doubled = re.sub("(['\u2018\u2019\u201a\u201b])", r"\1\1", text)
    return f"'{doubled}'"


def _plain_help(text: str) -> str:
    """Return *text* on one line, without control characters."""
    return " ".join("".join(c if c.isprintable() else " " for c in text).split())


def _attached_prefix(incomplete: str) -> str:
    """Return the ``--flag=`` that *incomplete* starts with, or ``""``."""
    name, separator, _value = incomplete.partition("=")
    return name + separator if separator and name.startswith("-") else ""


def _word_completions(
    shell: ShellComplete, args: list[str], incomplete: str, unusable: str = ""
) -> tuple[list[CompletionItem], str, bool]:
    """Return matching items, the attached option prefix, and whether an instance owns the slot.

    Items holding a character of *unusable*, or one no command line can carry, are
    dropped.
    """
    from agnette.agm.cli_support.program_options import _option_token_ownership, option_value_map
    from agnette.agm.completion import (
        _INSTANCE_COMPLETION_META_KEY,
        ExecCommand,
        _exec_program_command,
    )

    words = list(args)
    ctx = _resolve_context(shell.cli, shell.ctx_args, shell.prog_name, words)
    params = ctx.command.get_params(ctx)
    options = [param for param in params if isinstance(param, TyperOption)]
    arity = option_value_map(cast("list[click.Option]", options))

    # Remove completed option/value pairs before asking Click which option is pending.
    def significant(tokens: list[str]) -> list[str]:
        result: list[str] = []
        index = 0
        while index < len(tokens):
            word = tokens[index]
            _, claims_next = _option_token_ownership(word, arity)
            if claims_next and index + 1 < len(tokens):
                index += 2
            else:
                result.append(word)
                index += 1
        return result

    words = significant(words)
    stopped_host_options: set[str] = set()
    if isinstance(ctx.command, ExecCommand):
        # Separators preceding the command belong to its parent, not exec.
        command_index = words.index(ctx.info_name) if ctx.info_name in words else 0
        words = words[command_index + 1 :]
        tail, _ = _exec_program_command(ctx)
        # The separator that selects FILE is not forwarded to the program.
        if words.count("--") > significant(list(tail.tokens)).count("--"):
            words.remove("--")
            stopped_host_options = {
                flag
                for param in ctx.command.params
                if isinstance(param, TyperOption)
                for flag in (*param.opts, *param.secondary_opts)
            }
    pending = next((param for param in params if _is_incomplete_option(ctx, words, param)), None)
    prefix = _attached_prefix(incomplete) if not pending and "--" not in words else ""
    # Short options consume the equals sign as part of their value.
    if prefix and len(prefix) == 3 and not prefix.startswith("--"):
        return [], prefix, False
    # After the separator even option-like words are arguments.
    ctx.meta["completion_after_separator"] = "--" in words
    if "--" in words:
        target = next(
            (param for param in ctx.command.get_params(ctx) if _is_incomplete_argument(ctx, param)),
            ctx.command,
        )
        value = incomplete
    elif pending:
        target, value = pending, incomplete
    else:
        target, value = _resolve_incomplete(ctx, words, prefix if prefix else incomplete)
        if prefix:
            value = incomplete[len(prefix) :]
    # Only an option takes an attached value.
    if prefix and not isinstance(target, TyperOption):
        return [], prefix, False
    if isinstance(target, TyperOption) and any(
        flag in stopped_host_options for flag in (*target.opts, *target.secondary_opts)
    ):
        return [], prefix, False
    unusable += "\0"
    items = [
        CompletionItem(word, help=item.help)
        for item in target.shell_complete(ctx, value)
        if surrogate_index(word := f"{prefix}{item.value}") is None
        and (target is not ctx.command or word not in stopped_host_options)
        and not any(char in word for char in unusable)
    ]
    return items, prefix, bool(ctx.meta.get(_INSTANCE_COMPLETION_META_KEY))


def _is_directory(word: str) -> bool:
    return word.endswith("/") and os.path.isdir(expand_home(word))


def _typed_args(line: str) -> tuple[list[str], str]:
    """Split the command *line* typed up to the cursor into arguments and incomplete word."""
    words = split_arg_string(line)
    # A further character starts a new word only after an unquoted blank.
    if len(split_arg_string(f"{line}x")) > len(words):
        return words[1:], ""
    return words[1:-1], words[-1] if len(words) > 1 else ""


def _escaped_char(escape: re.Match[str]) -> str:
    code, char = cast("tuple[str | None, str]", escape.groups())
    return chr(int(code, 16)) if code else _BASH_ESCAPED.get(char, char)


def _read_bash_word(word: str) -> tuple[str, int | None]:
    """Return the text of the bash *word*, and where the text of a quote left open starts."""
    text = ""
    for piece in _BASH_PIECE.finditer(word):
        kind = piece.lastgroup or "plain"
        content = cast(str, piece[kind])
        if kind == "open":
            rest = word[piece.end() :]
            if content == '"':
                rest = re.sub(r'\\([\\$`"])', r"\1", rest)
            elif content == "$'":
                rest = _BASH_ESCAPE.sub(_escaped_char, rest)
            return text + rest, piece.end()
        if kind == "trailing":
            continue  # The unfinished escape has no character yet.
        if kind == "ansi":
            content = _BASH_ESCAPE.sub(_escaped_char, content)
        elif kind == "double":
            content = re.sub(r'\\([\\$`"])', r"\1", content)
        text += content
    return text, None


def _unquote(word: str) -> str:
    return _read_bash_word(word)[0]


def _bash_line(words: list[str], cword: int) -> tuple[list[str], str, str, str]:
    """Read bash's ``COMP_WORDS``, which splits ``--flag=a:b`` into five words.

    Bash reports no spacing, so break characters normally join their neighbours.
    A following option starts a new word unless the break contains an equals sign.

    Returns
    -------
    tuple[list[str], str, str, str]
        The arguments before the cursor's word; that word; the start of it that bash
        keeps when inserting a candidate; and the quote left open there.
    """
    typed: list[str] = []
    glue = ""
    for token in words[1 : cword + 1]:
        breaks = token != "" and set(token) <= _BASH_WORD_BREAKS
        join = glue and (not token.startswith("-") or "=" in glue)
        if typed and token and (breaks or join):
            typed[-1] += token
        else:
            typed.append(token)
        glue = token if breaks else ""
    raw = typed.pop()
    return _bash_result(typed, raw, words[cword])


def _bash_result(typed: list[str], raw: str, current: str) -> tuple[list[str], str, str, str]:
    # Bash replaces the cursor's own token, or nothing after a break character.
    if set(current) <= _BASH_WORD_BREAKS:
        kept = raw
    else:
        length = min(len(raw), len(current))
        while length and not raw.endswith(current[:length]):
            length -= 1
        kept = raw[: len(raw) - length]
    # Readline replaces an @ word break, unlike = and :.
    if kept.endswith("@"):
        kept = kept[:-1]
    quote = ""
    opened = _read_bash_word(raw[len(kept) :])[1]
    if opened is not None:
        kept = raw[: len(kept) + opened]
        quote = kept[-1]
    return [_unquote(word) for word in typed], _unquote(raw), _unquote(kept), quote


def _bash_command_line(line: str, words: list[str], cword: int) -> tuple[list[str], str, str, str]:
    """Use shell word boundaries, retaining Bash's current replacement boundary."""
    tokens: list[str] = []
    raw = ""
    for piece in _BASH_PIECE.finditer(line):
        if piece.lastgroup == "open":
            raw += line[piece.start() :]
            break
        if piece.lastgroup == "plain" and piece.group() in " \t\n":
            if raw:
                tokens.append(raw)
                raw = ""
        else:
            raw += piece.group()
    return _bash_result(tokens[1:], raw, words[cword])


def install_script() -> None:
    """Install scripts that speak AgM's completion protocols."""
    _completion_shared._completion_scripts["bash"] = SafeBashComplete.source_template
    _completion_shared._completion_scripts["fish"] = SafeFishComplete.source_template


class SafeBashComplete(BashComplete):
    source_template = _BASH_SCRIPT

    def complete(self) -> str:
        # The script joins the words with newlines, its ``IFS``.
        words = os.environ["COMP_WORDS"].split("\n")
        cword = int(os.environ["COMP_CWORD"])
        if "COMP_LINE" in os.environ and "COMP_POINT" in os.environ:
            line = os.fsencode(os.environ["COMP_LINE"])[: int(os.environ["COMP_POINT"])]
            args, incomplete, kept, quote = _bash_command_line(os.fsdecode(line), words, cword)
        else:
            args, incomplete, kept, quote = _bash_line(words, cword)

        def inserted(word: str) -> str:
            rest = word[len(kept) :]
            if not rest:
                return quote * 2 if quote else "''"
            # A ``~/`` the user typed stays bare, to expand.
            home = not quote and incomplete.removeprefix(kept).startswith("~/")
            if home and rest.startswith("~/"):
                return f"~{bash_quote(rest[1:])}"
            text = bash_quote(rest, quote)
            if quote:
                # Readline drops an open quote the text repeats, and closes none it
                # ends with.
                before = quote if text.startswith(quote) else ""
                after = quote if text.endswith(quote) else ""
                return f"{before}{text}{after}"
            return text

        items, prefix, instance = _word_completions(self, args, incomplete)
        values = [item.value for item in items if item.value.startswith(kept)]
        if not values and instance:
            raise SystemExit(_BASH_NO_FALLBACK)
        current = words[cword]
        typed = incomplete[len(kept) :]
        suffix = current[len(typed) :] if prefix and typed and current.startswith(typed) else ""
        matching = [value for value in values if suffix and value.endswith(suffix)]
        if matching:
            values = [value[: -len(suffix)] for value in matching]
        answers = [inserted(value) for value in values]
        if len(values) > 1:
            prefix = inserted(os.path.commonprefix(values))
            if len(os.path.commonprefix(answers)) > len(prefix):
                # Stop Readline before a partial quote, without adding a fake match.
                marker = quote or "'"
                answers[0] = f"{prefix}{marker}{marker}{answers[0][len(prefix) :]}"
        return "\n".join(answers)


class SafeZshComplete(ZshComplete):
    def get_completion_args(self) -> tuple[list[str], str]:
        return _typed_args(os.getenv("_TYPER_COMPLETE_ARGS", ""))

    def complete(self) -> str:
        args, incomplete = self.get_completion_args()
        items, prefix, instance = _word_completions(self, args, incomplete)
        # What compsys keeps of the word, so that it matches and quotes only the rest.
        steps = ["compset -P '[^=]#='"] if prefix else []
        if not items:
            return "return 1" if instance else " && ".join([*steps, "_files"])
        if not prefix and not incomplete and len(items) == 1 and not items[0].value:
            description = zsh_quote(_plain_help(items[0].help or ""))
            return (
                f"local -a descriptions; descriptions=({description}); "
                "if [[ -n $QIPREFIX ]]; then compadd -U -d descriptions -- ''; "
                "else compadd -Q -U -d descriptions -- \\\"''\\\"; fi"
            )
        cut = len(prefix)
        if incomplete[cut:].startswith("~/"):
            steps.append("compset -P '\\~/'")
            cut += 2
        # A directory offered after ``--flag=`` takes no blank, as in zsh's own file completion.
        groups: dict[str, list[str]] = {}
        for item in items:
            unsuffixed = bool(prefix) and _is_directory(item.value[len(prefix) :])
            options = " -S ''" if unsuffixed else ' "${quote_opts[@]}"'
            groups.setdefault(options, []).append(self._spec(item.value[cut:], item.help))
        arrays = " ".join(
            f"ws{index}=({' '.join(specs)});" for index, specs in enumerate(groups.values())
        )
        sets = " -- ".join(
            f"ws{index} -M {zsh_quote(_ZSH_MATCHER)}{options}"
            for index, options in enumerate(groups)
        )
        steps.append(f"_describe -t argument-rest $'\\x20' {sets}")
        # A closing quote already in the suffix must precede any appended blank.
        return (
            f"local -a ws0 ws1 quote_opts; [[ -n $QISUFFIX ]] && quote_opts=(-S ''); "
            f"{arrays} {' && '.join(steps)}"
        )

    def _spec(self, value: str, help_text: str | None) -> str:
        """Return the quoted ``_describe`` entry offering *value*."""
        spec = value.replace("\\", "\\\\").replace(":", "\\:")
        if help_text:
            spec = f"{spec}:{_plain_help(help_text)}"
        return zsh_quote(spec)


class SafeFishComplete(FishComplete):
    source_template = _FISH_SCRIPT

    def complete(self) -> str:
        action = os.getenv("_TYPER_COMPLETE_FISH_ACTION")
        items = self.get_completions(*self.get_completion_args())
        if action == "is-args":  # Older installed scripts check separately.
            raise SystemExit(0 if items else 1)
        if action == "get-args-if-any" and not items:
            raise SystemExit(1)
        if action in ("get-args", "get-args-if-any"):
            return "\n".join(map(self.format_completion, items))
        return ""

    def get_completion_args(self) -> tuple[list[str], str]:
        return _typed_args(os.getenv("_TYPER_COMPLETE_ARGS", ""))

    def get_completions(self, args: list[str], incomplete: str) -> list[CompletionItem]:
        # One line per candidate, a tab before its help; fish does the quoting.
        items, _, _ = _word_completions(self, args, incomplete, unusable="\n\r\t\x1b")
        return items

    def format_completion(self, item: CompletionItem) -> str:
        return f"{item.value}\t{_plain_help(item.help)}" if item.help else f"{item.value}"


class SafePowerShellComplete(PowerShellComplete):
    def get_completion_args(self) -> tuple[list[str], str]:
        args, incomplete = super().get_completion_args()
        return args, incomplete[1:] if incomplete.startswith(("'", '"')) else incomplete

    def get_completions(self, args: list[str], incomplete: str) -> list[CompletionItem]:
        items, _, _ = _word_completions(self, args, incomplete, unusable="\n\r\x1b")
        # ``:::`` separates the fields of a line.
        return [item for item in items if ":::" not in item.value]

    def format_completion(self, item: CompletionItem) -> str:
        help_text = _plain_help(item.help or "") or " "
        return f"{powershell_quote(item.value)}:::{re.sub(':{3,}', '::', help_text)}"


def register() -> None:
    """Replace Typer's completion classes with the safe ones."""
    add_completion_class(SafeBashComplete, "bash")
    add_completion_class(SafeZshComplete, "zsh")
    add_completion_class(SafeFishComplete, "fish")
    add_completion_class(SafePowerShellComplete, "powershell")
    add_completion_class(SafePowerShellComplete, "pwsh")
