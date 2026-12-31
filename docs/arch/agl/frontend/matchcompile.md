# AgL Match Compilation

The match compiler, the last static pass, turns every checked `case` into an immutable decision DAG that lowering turns into IR. It consumes checked pattern metadata only.

## Compilation Model

Patterns are normalized into typed pattern matrices and decomposed into a decision DAG that preserves source priority, chooses tests with Maranget's column heuristic, and shares nodes. A domain is either closed, with its constructors read from the type table (enums, records, booleans, the empty bottom type), or open (every other type).

## Diagnostics Match Execution

Reachability and missing-pattern witnesses are derived from the DAG that will execute, so exhaustiveness and redundancy diagnostics cannot disagree with runtime behavior. Any issue yields diagnostics and no artifact. The artifact pairs the checked program with one DAG per match site.

## References

- Luc Maranget, *Compiling Pattern Matching to Good Decision Trees* (ML Workshop 2008).
- Luc Maranget, *Warnings for Pattern Matching* (JFP 17(3), 2007) — witnesses here are reconstructed from the compiled DAG.

## Code Entry Points

- `src/agnette/agl/matchcompile/model.py`, `normalize.py` — constructor identities, checked patterns, closed signatures.
- `src/agnette/agl/matchcompile/matrix.py`, `compiler.py`, `diagnostics.py` — decomposition, DAGs, issues and witnesses.
- `src/agnette/agl/matchcompile/stage.py` — whole-program artifacts.
- Consumer: [execution/lowering.md](../execution/lowering.md).
