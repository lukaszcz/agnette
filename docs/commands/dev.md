# Development and integration tooling

`agm dev` provides development and integration tools.

| Command | Description |
| ------- | ----------- |
| [`agm dev highlight TARGET [--output PATH]`](#export-agl-highlighting-definitions) | Export an AgL highlighting definition for an editor or tool |
| [`agm dev definition FILE LINE COLUMN`](#find-a-declaration) | Print where the AgL name at a source position is declared |

The other sections describe what `just install` does with the exported definitions
([Installed definitions](#installed-definitions)) and how this documentation highlights AgL
([Exact documentation highlighting](#exact-documentation-highlighting)).

## Export AgL highlighting definitions

```text
agm dev highlight TARGET [--output PATH]
```

Targets come from the highlighting generator registry:

| Target | Output |
| ------ | ------ |
| `kde` | KSyntaxHighlighting XML, also usable by Pandoc |
| `textmate` | TextMate grammar JSON (`source.agl`) |
| `sublime` | Sublime Text syntax YAML (`source.agl`), also read by bat |
| `emacs` | Lisp keyword/builtin inventory providing `agl-inventory` |

| Option | Meaning |
| ------ | ------- |
| `--output PATH` | Write a UTF-8 file at PATH, creating missing parent directories and replacing an existing file. Default: stdout |

Unknown targets are rejected. Shell completion suggests target names and output paths. There
are no semantic or theme export flags; `agm help dev highlight` documents the same targets and
output option.

```sh
agm dev highlight kde --output build/highlighting/agl.xml
agm dev highlight textmate --output build/highlighting/AgL.tmLanguage.json
agm dev highlight sublime --output build/highlighting/agl.sublime-syntax
agm dev highlight emacs --output build/emacs/agl-inventory.el
```

Portable grammars approximate lexical/contextual roles; they do not run scope
resolution. The REPL uses the exact lexical tier; documentation adds scope-resolved
names with lexical fallback. See [highlighting architecture](../arch/highlighting.md)
for native recovery and target restrictions.

## Installed definitions

`just install [PREFIX] [--force]` installs:

- `<AgM home>/highlighting/agl.xml`, `agl.tmLanguage.json` (TextMate) and
  `agl.sublime-syntax` (Sublime Text).
- `$(bat --config-dir)/syntaxes/agl.sublime-syntax`, followed by `bat cache --build`,
  when `bat` (or Debian's `batcat`) is installed. Prefix installs skip bat.
- `<XDG data>/org.kde.syntax-highlighting/syntax/agl.xml` for Kate and other KDE editors.
- `<XDG data>/pandoc/defaults/agl.yaml`; use `pandoc -d agl input.md -o output.html`.
- Generated `agl-inventory.el` inside the Emacs mode package, when Emacs is available.

How the installation resolves and writes them:

- **Generator.** Generation uses the **installed** `agm`, not a similarly named executable on
  `PATH`.
- **AgM home** honors `AGM_HOME`, else a populated installation-prefix `.agm`, else `~/.agm`;
  an explicit prefix uses `PREFIX/.agm`, overriding `AGM_HOME`.
- **XDG data** honors `XDG_DATA_HOME`, defaulting to `~/.local/share`; an explicit prefix uses
  `PREFIX/.local/share`, overriding `XDG_DATA_HOME`.
- **Overwriting.** Generated definitions always refresh. Existing Pandoc defaults are preserved
  unless `--force` is supplied; forced defaults are replaced without a backup.
- No generated definitions are tracked.

### Using the definitions

Use `agl` as the fenced-code language in Markdown. No editor settings are changed
automatically.

| Tool | How it picks up AgL |
| ---- | ------------------- |
| Kate | Discovers the installed KDE syntax definition for `.agl` files |
| TextMate-compatible editors | Need their own registration of `agl.tmLanguage.json` with scope `source.agl` |
| Sublime Text | Loads `agl.sublime-syntax` from its `Packages/User` directory |
| bat | Highlights `.agl` files and `--language agl`; rerun `bat cache --build` after upgrading bat |
| mcat | Bundles its syntaxes and cannot load the definition |
| Emacs | The package includes the generated inventory and hand-written font-lock, installed into `package-user-dir` (normally `~/.emacs.d/elpa/`, or under the prefix's `HOME`); non-package.el setup is described in `config/emacs/README.md` |
| Micro | Its rules remain hand-written |
| Pandoc | Select the defaults file explicitly (below) |

Pandoc does not auto-load syntax definitions from its data directory: select
`-d agl` explicitly. With a prefix, set `XDG_DATA_HOME=PREFIX/.local/share` when
running Pandoc, or pass the defaults file's full path. You can bypass defaults:

```sh
pandoc --syntax-definition /path/to/AgM-home/highlighting/agl.xml input.md -o output.html
```

## Find a declaration

```text
agm dev definition [-I DIR] [--no-stdlib] [--stdin] FILE LINE COLUMN
```

Prints where the AgL name at LINE and COLUMN (1-based, counted in characters) of
FILE is declared, as one `path:line:col: text` line per declaration, with an absolute path and
the declaration's source line. Editors use it for go-to-definition; the Emacs mode binds it to
`M-.`.

```sh
agm dev definition src/main.agl 12 9
```

| Option | Meaning |
| ------ | ------- |
| `-I`, `--module-path DIR` | Add a module search root (repeatable; relative to the working directory; an existing directory) |
| `--no-stdlib` | Disable the automatic `import std/prelude::*` |
| `--stdin` | Read FILE's text from stdin, e.g. an unsaved buffer; imports still resolve from FILE's location |

The compiler resolves the name, so the answer follows imports, aliases, re-exports,
scopes, and shadowing exactly. What a position resolves to depends on the kind of name:

| Name at the position | Result |
| -------------------- | ------ |
| Locals, parameters, pattern and loop binders, functions, types, type parameters, constructors, traits and their members, named instances, scopes, operators, named arguments of a function or constructor called by name | The declaration. FILE need only load and resolve its names |
| Module names | The first line of the module's file |
| Record fields, methods and their named arguments, fields of a record update, bare constructor patterns | The declaration, but only when FILE type-checks |
| Builtin types, the names in a `use` declaration, field labels in patterns, named arguments of a function value, keywords, literals | Nothing |

Exit status is 0 when a declaration was found, otherwise 1: no declaration, an
unreadable FILE, a position outside it, invalid module roots, or a load or scope error
(diagnostics go to stderr).

## Exact documentation highlighting

The `highlight` extra registers the Pygments `agl` lexer and Python-Markdown
`agl_highlight` extension; the repository's docs environment installs both with
`uv sync --group docs`. `mkdocs.yml` wires the extension to SuperFences.
Pygments accepts hidden `context` source and a `semantic` option (default on).
Adjacent metadata supplies context in Markdown without displaying it. This example
has a hidden `record Point` declaration with an `x: int` field:

<!-- agl-context: record Point -->
<!-- agl-context:   x: int -->
```agl
let p: Point = Point(x = 1)
```

Hidden source participates in compile checks and name resolution, but never appears
in the highlighted body. It does not affect Pandoc; that path uses KDE XML only.
