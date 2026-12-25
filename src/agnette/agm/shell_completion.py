"""The completion protocols of Typer's installed shell scripts, safe for any text.

zsh evaluates what a completion run prints, bash splits and globs it and inserts
it unquoted, fish and PowerShell split it into fields. Each class here replaces
Typer's for one shell, keeping its installed script: candidates reach the command
line as they are, and neither they nor help texts are read as shell code.

A candidate is handled as the whole word it completes, so one offered after
``--flag=`` starts with ``--flag=``.
"""

from __future__ import annotations

import os
import re
import string

from click.shell_completion import split_arg_string
from typer._click.shell_completion import (
    CompletionItem,
    ShellComplete,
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

from agnette.util.unicode import surrogate_index

# Characters bash splits words at that a candidate or a ``--flag=value`` word may hold.
_BASH_WORD_BREAKS = frozenset("=:@")
_BASH_BARE = frozenset(string.ascii_letters + string.digits + "_-./:=@%+,")
# Characters no backslash can carry: a newline would continue the line, and Click strips
# escape sequences from its output.
_ANSI_C = {"\n": "$'\\n'", "\x1b": "$'\\e'"}
# Characters that stay special in the glob bash applies to every candidate.
_GLOB = frozenset("*?[(")
_POWERSHELL_BARE = re.compile(r"[\w./\\=+:~-]*[\w./\\=+~-]")
# The matching ``_arguments`` applies, which partial words like ``--s-j`` rely on.
_ZSH_MATCHER = "r:|[_-]=* r:|=*"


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
    """Return *text* as typed into a bash command line, safe from pathname expansion.

    *quote* is the quote character left open before it, if any. The result quotes each
    character by itself, so the quoting of a prefix is a prefix of the quoting.
    """

    def quoted(char: str) -> str:
        if char in _ANSI_C:
            return f"{quote}{_ANSI_C[char]}{quote}"
        if not quote:
            return char if char in _BASH_BARE or not char.isascii() else f"\\{char}"
        if char in _GLOB or (quote == '"' and char == "!"):
            return f"{quote}\\{char}{quote}"
        if quote == "'":
            return "'\\''" if char == "'" else char
        return f"\\{char}" if char in '\\$`"' else char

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
) -> list[CompletionItem]:
    """Return the items completing the word *incomplete*, each value being a whole word.

    Items holding a character of *unusable*, or one no command line can carry, are
    dropped.
    """
    words = list(args)
    ctx = _resolve_context(shell.cli, shell.ctx_args, shell.prog_name, words)
    target, value = _resolve_incomplete(ctx, words, incomplete)
    prefix = _attached_prefix(incomplete)
    # Only an option takes an attached value.
    if prefix and not isinstance(target, TyperOption):
        return []
    unusable += "\0"
    return [
        CompletionItem(word, help=item.help)
        for item in target.shell_complete(ctx, value)
        if (word := f"{prefix}{item.value}")
        and surrogate_index(word) is None
        and not any(char in word for char in unusable)
    ]


def _is_directory(word: str) -> bool:
    return word.endswith("/") and os.path.isdir(os.path.expanduser(word))


def _typed_args(line: str) -> tuple[list[str], str]:
    """Split the command *line* typed up to the cursor into arguments and incomplete word."""
    words = split_arg_string(line)
    # A further character starts a new word only after an unquoted blank.
    if len(split_arg_string(f"{line}x")) > len(words):
        return words[1:], ""
    return words[1:-1], words[-1] if len(words) > 1 else ""


def _unquote(word: str) -> str:
    return "".join(split_arg_string(word))


def _open_quote(word: str) -> int | None:
    """Return the position of the quote *word* leaves open, or ``None``."""
    opened: int | None = None
    escaped = False
    for position, char in enumerate(word):
        if escaped:
            escaped = False
        elif opened is None:
            escaped = char == "\\"
            opened = position if char in "'\"" else None
        elif char == word[opened]:
            opened = None
        else:
            escaped = char == "\\" and word[opened] == '"'
    return opened


def _bash_line(words: list[str], cword: int) -> tuple[list[str], str, str, str]:
    """Read bash's ``COMP_WORDS``, which splits ``--flag=a:b`` into five words.

    Bash reports no spacing, so a word of break characters is taken to join its
    neighbours.

    Returns
    -------
    tuple[list[str], str, str, str]
        The arguments before the cursor's word; that word; the start of it that bash
        keeps when inserting a candidate; and the quote left open there.
    """
    typed: list[str] = []
    glue = False
    for token in words[1 : cword + 1]:
        breaks = token != "" and set(token) <= _BASH_WORD_BREAKS
        if typed and token and (breaks or glue):
            typed[-1] += token
        else:
            typed.append(token)
        glue = breaks
    if cword >= len(words) or not typed:
        return [_unquote(word) for word in typed], "", "", ""
    raw = typed.pop()
    # Bash replaces the cursor's own token, or nothing after a break character.
    current = words[cword]
    kept = raw if set(current) <= _BASH_WORD_BREAKS else raw[: len(raw) - len(current)]
    quote = ""
    opened = _open_quote(raw[len(kept) :])
    if opened is not None:
        quote = raw[len(kept) + opened]
        kept = raw[: len(kept) + opened + 1]
    return [_unquote(word) for word in typed], _unquote(raw), _unquote(kept), quote


class SafeBashComplete(BashComplete):
    def complete(self) -> str:
        # The script joins the words with newlines, its ``IFS``.
        words = os.environ["COMP_WORDS"].split("\n")
        args, incomplete, kept, quote = _bash_line(words, int(os.environ["COMP_CWORD"]))

        def inserted(word: str) -> str:
            rest = word[len(kept) :]
            # A ``~/`` the user typed stays bare, to expand.
            home = not quote and incomplete.removeprefix(kept).startswith("~/")
            if home and rest.startswith("~/"):
                return f"~{bash_quote(rest[1:])}"
            return bash_quote(rest, quote)

        items = _word_completions(self, args, incomplete)
        prefix = _attached_prefix(incomplete)
        # Bash appends a blank to a candidate; a lone ``--flag=`` directory is left to
        # its own filename completion, which appends none.
        if prefix and len(items) == 1 and _is_directory(items[0].value[len(prefix) :]):
            return ""
        return "\n".join(inserted(item.value) for item in items if item.value.startswith(kept))


class SafeZshComplete(ZshComplete):
    def get_completion_args(self) -> tuple[list[str], str]:
        return _typed_args(os.getenv("_TYPER_COMPLETE_ARGS", ""))

    def complete(self) -> str:
        args, incomplete = self.get_completion_args()
        items = _word_completions(self, args, incomplete)
        prefix = _attached_prefix(incomplete)
        # What compsys keeps of the word, so that it matches and quotes only the rest.
        steps = ["compset -P '[^=]#='"] if prefix else []
        if not items:
            return " && ".join([*steps, "_files"])
        cut = len(prefix)
        if incomplete[cut:].startswith("~/"):
            steps.append("compset -P '\\~/'")
            cut += 2
        # A directory offered after ``--flag=`` takes no blank, as in zsh's own file completion.
        groups: dict[str, list[str]] = {}
        for item in items:
            unsuffixed = bool(prefix) and _is_directory(item.value[len(prefix) :])
            options = " -S ''" if unsuffixed else ""
            groups.setdefault(options, []).append(self._spec(item.value[cut:], item.help))
        arrays = " ".join(
            f"ws{index}=({' '.join(specs)});" for index, specs in enumerate(groups.values())
        )
        sets = " -- ".join(
            f"ws{index} -M {zsh_quote(_ZSH_MATCHER)}{options}"
            for index, options in enumerate(groups)
        )
        steps.append(f"_describe -t argument-rest $'\\x20' {sets}")
        return f"local -a ws0 ws1; {arrays} {' && '.join(steps)}"

    def _spec(self, value: str, help_text: str | None) -> str:
        """Return the quoted ``_describe`` entry offering *value*."""
        spec = value.replace("\\", "\\\\").replace(":", "\\:")
        if help_text:
            spec = f"{spec}:{_plain_help(help_text)}"
        return zsh_quote(spec)


class SafeFishComplete(FishComplete):
    def get_completion_args(self) -> tuple[list[str], str]:
        return _typed_args(os.getenv("_TYPER_COMPLETE_ARGS", ""))

    def get_completions(self, args: list[str], incomplete: str) -> list[CompletionItem]:
        # One line per candidate, a tab before its help; fish does the quoting.
        return _word_completions(self, args, incomplete, unusable="\n\r\t\x1b")

    def format_completion(self, item: CompletionItem) -> str:
        return f"{item.value}\t{_plain_help(item.help)}" if item.help else f"{item.value}"


class SafePowerShellComplete(PowerShellComplete):
    def get_completion_args(self) -> tuple[list[str], str]:
        args, incomplete = super().get_completion_args()
        return args, incomplete[1:] if incomplete.startswith(("'", '"')) else incomplete

    def get_completions(self, args: list[str], incomplete: str) -> list[CompletionItem]:
        items = _word_completions(self, args, incomplete, unusable="\n\r\x1b")
        # ``:::`` separates the fields of a line.
        return [item for item in items if ":::" not in item.value]

    def format_completion(self, item: CompletionItem) -> str:
        help_text = _plain_help(item.help) if item.help else " "
        return f"{powershell_quote(item.value)}:::{re.sub(':{3,}', '::', help_text)}"


def register() -> None:
    """Replace Typer's completion classes with the safe ones."""
    add_completion_class(SafeBashComplete, "bash")
    add_completion_class(SafeZshComplete, "zsh")
    add_completion_class(SafeFishComplete, "fish")
    add_completion_class(SafePowerShellComplete, "powershell")
    add_completion_class(SafePowerShellComplete, "pwsh")
