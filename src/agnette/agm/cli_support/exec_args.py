"""The arguments of running an AgL program.

Apart from the other commands' (``args.py``), which a package's program never needs.
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(slots=True)
class ExecArgs:
    file: str | None
    echo: bool | None = None
    argument_tokens: list[str] = field(default_factory=list)
    code: str | None = None
    program: str | None = None
    module_paths: list[str] = field(default_factory=list)
    no_stdlib: bool = False
    # Optional recursion call-depth override (None = no override).
    max_call_depth: int | None = None
    # Static artifacts produced only when CLI ambiguity required early discovery.
    pipeline_cache: object | None = field(default=None, repr=False, compare=False)
