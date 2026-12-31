"""The AgL AST package (agnette.agl.syntax).

This package is the *firewall* between the Lark-aware front-end (lexer +
parser) and all downstream passes (scope, typecheck, match compilation,
lowering, and evaluation). Nothing in this package imports Lark or any other
AgL-internal module except dependency-free leaves: ``modules.ids`` and
``value_syntax`` — see ``tests/test_agl_dependencies.py`` for the enforced
allowlist.

It re-exports nothing: ``spans`` serves runtime layers that must not load the
syntax tree in ``nodes``.
"""
