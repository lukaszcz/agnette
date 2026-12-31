# Custom commands

This chapter turns the programs of the previous chapters into `agm` commands of the project,
with options, help, and configuration.

## Parameters are the command line

`fix-tests.agl` already has a command-line interface: the parameters of its `program def`.

```bash
agm exec fix-tests.agl --help
```

```text
Usage: agm exec fix-tests.agl [OPTIONS]

  Run the tests and have an agent fix the code until they pass.

Options:
  --test-command TEXT  Command that runs the tests.
  --max-rounds VALUE   Fix attempts before giving up.
  -h, --help           Show this message and exit.
```

Below them, the help lists the execution options, such as `--agent` and `--timeout`, that every
program accepts. The mapping:

- A parameter with a default is an option: `max-rounds: int = 3` gives `--max-rounds 5`.
- A parameter without one is a positional argument, as `file` was in `report.agl`.
- A `bool` parameter is a switch: `strict: bool = false` gives `--strict` and `--no-strict`.
- A value is checked against its type before anything runs, so `--max-rounds many` is a usage
  error.

```bash
agm exec fix-tests.agl --max-rounds 1 --test-command "uv run pytest -q -x"
```

## Create a package

A **package** is a directory with a manifest and a tree of AgL modules. These workflows
manage the project rather than belong to its code, so they go in the project's `scripts/`
directory, not the repository: one copy serves all workspaces and branches, versioned in
a git repository of its own.

```bash
cd $PROJ_DIR/scripts
agm pkg init lc
mv $REPO_DIR/{commit,fix-tests,review}.agl lc/src/
rm lc/src/main.agl    # the starter program
mkdir lc/tests        # tests stay outside src/
mv $REPO_DIR/review-test.agl lc/tests/review.agl
```

In `lc/tests/review.agl`, change `import review::*` to `import lc/review::*`; `agm test lc`
now runs the package's tests. Delete the other scratch files in `repo/`.

```text
lc/
├── package.toml    the manifest: name "lc", version "0.1.0"
├── src/            the modules
│   ├── commit.agl
│   ├── fix-tests.agl
│   └── review.agl
└── tests/          the tests
    └── review.agl
```

A program becomes a command through a `@command` attribute, which names the words that invoke
it. Add it above the `program def` in `lc/src/commit.agl`, along with a description:

<!-- agl-check: fragment -->
```agl
@command("lc commit")
@doc("Commit the staged changes with an agent-written message.")
program def main() -> unit =
```

and in `lc/src/fix-tests.agl` and `lc/src/review.agl`, which already have descriptions:

<!-- agl-check: fragment -->
```agl
@command("lc fix-tests")
@doc("Run the tests and have an agent fix the code until they pass.")
program def main(
```

<!-- agl-check: fragment -->
```agl
@command("lc review")
@doc("Review the source from several angles at once.")
program def main() -> unit =
```

Validate the package and install it:

```bash
agm pkg check lc
agm pkg install --project --editable lc
```

- `--project` installs into the project's own package store: the commands exist inside this
  project only. Without it, a package is installed for your user and its commands work in
  every directory.
- `--editable` uses the `lc/` directory in place, so an edit takes effect on the next run.
  Without it, AgM installs an immutable copy.

The commands are now part of `agm`:

```bash
agm help lc
```

```text
Usage: agm lc [OPTIONS] COMMAND [ARGS]...

  Commands available under lc.

Options:
  --help  Show this message and exit.

Commands:
  commit     Commit the staged changes with an agent-written message.
  fix-tests  Run the tests and have an agent fix the code until they pass.
  review     Review the source from several angles at once.
```

They take the same options as under `agm exec`, and the package can commit itself:

```bash
git add lc
agm lc commit
cd $REPO_DIR
agm lc fix-tests --max-rounds 5
```

A command runs in the directory it is invoked from, in every workspace of the project: in the
`feat/anchors` workspace, `agm lc fix-tests` fixes the tests of that branch.

## Configure a command

Every option of a command can get a default in `config.toml`, in a table named after the
command. In `linkcheck/config/config.toml`:

```toml
[lc]                          # every lc command
agent = "claude/sonnet"

[lc.fix-tests]                # one command
max-rounds = 5
agent = "claude/opus@high"
timeout = "20m"
```

A key is a parameter of the program, or an [engine setting](../commands/agl.md#engine-settings):
`agent`, `sandbox`, `timeout`, `trace`, and a few more. Each value comes from the first source
that sets it:

1. the option on the command line;
2. the command's table, `[lc.fix-tests]`;
3. the table of its command group, `[lc]`;
4. for an engine setting, `[exec]`;
5. the default written in the program.

The tables follow the configuration [layers](configuration.md#choose-the-agents): your
`~/.agm/config.toml` can set `[lc.fix-tests]` for you alone, and
`config/worktrees/feat/anchors/config.toml` for one workspace.

## Beyond one file

As the package grows:

- **Modules.** Each file in `src/` is a module. A function that several commands share goes
  into its own file: `lc/src/checks.agl` is imported with `import lc/checks`, and its function
  `run` is called as `checks::run()`, like a function of a standard library module.
- **Package defaults.** A `[config]` table in `package.toml` ships defaults with the package.
  They rank below the command and group tables of the configuration files, and above `[exec]`.
- **Distribution.** `agm pkg create lc` writes `lc-0.1.0.agmpkg`, which
  `agm pkg install` installs on another machine.

[Packages](../commands/pkg.md) is the reference for the manifest and the `agm pkg` commands,
and [Host environment](../agl/reference/host-environment.md) for how parameters and
configuration resolve.

Next: [Development workflows](devel.md).
