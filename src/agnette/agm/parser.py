"""Help text and usage utilities for AgM's Typer CLI."""

from __future__ import annotations

import sys
import textwrap
from collections.abc import Iterable, Sequence
from itertools import takewhile
from typing import NoReturn

from agnette.command_catalog import COMMAND_ALIASES, COMMAND_NAMES, COMMAND_OVERVIEW
from agnette.core.terminal import help_width
from agnette.util.text import first_paragraph, format_description_column, name_clause

# Option rows shared by the AgL commands' help pages.
_MODULE_PATH_ROW = (
    "  -I, --module-path DIR  Add a module search root: an existing directory\n"
    "                         (repeatable; relative to the working directory).\n"
)
_NO_STDLIB_ROW = "  --no-stdlib            Disable the automatic `import std/prelude::*`.\n"
_WARNING_LEVEL_ROW = "  --warning NAME=LEVEL   Set a static warning's level: allow, warn, or deny\n"
_WARNING_ROW = (
    _WARNING_LEVEL_ROW + "                         (repeatable; overrides [warnings] config).\n"
)
_TEST_WARNING_ROW = (
    _WARNING_LEVEL_ROW
    + "                         (repeatable; [warnings] config does not apply).\n"
)

_HELP_TEXTS: dict[str, str] = {
    "dev": textwrap.dedent("""\
        agm dev COMMAND

        Development and integration tooling.

        Commands:
          definition FILE LINE COLUMN  Find the declaration of an AgL name.
          highlight TARGET             Export portable AgL highlighting definitions.
    """),
    "open": textwrap.dedent("""\
        agm open [-d] [-n PANES] [-p PARENT] [--fetch | --no-fetch] [--dry-run] TARGET

        Open a workspace's tmux session, creating or checking out TARGET's branch
        as needed. Also: agm workspace open, agm wsp open.

        Options:
          -d, --detach, --detached
                                 Do not attach to the session.
          -n, --num-panes PANES  Create the session with PANES panes.
          -p, --parent PARENT    Base a new branch on PARENT instead of the main
                                 workspace's branch.
          --fetch               Fetch Git remotes before resolving branches.
          --no-fetch            Resolve remote branches from local refs (default).

        TARGET:
          repo              The main workspace.
          main's branch     The main workspace (its checked-out branch).
          branch workspace  That workspace; an error with --parent.
          existing branch   Checked out into a new worktree; a remote-only branch
                            tracks its remote (error if several remotes carry
                            it); --parent is ignored with a warning.
          new branch        Created from PARENT or the main workspace's branch.

        It is an error if the workspace's session is already running (attach to
        it), if the workspace is not on TARGET, or if TARGET is checked out in
        another worktree.

        Examples:
          agm open repo
          agm open -d -n 4 feat/login
          agm open -p main feat/search
    """),
    "close": textwrap.dedent("""\
        agm close [-f] [-D] [--keep-branch] [--keep-workspace] [--dry-run] BRANCH

        Close a branch workspace: remove its worktree and workspace config,
        safe-delete its branch (git branch -d), and kill its tmux session.
        Also: agm workspace close, agm wsp close.

        Options:
          -f, --force       Remove the worktree despite uncommitted or untracked
                            changes; implies -D.
          -D                Force-delete the branch (git branch -D). The worktree is
                            removed only if the deletion would succeed.
          --keep-branch     Keep the local branch.
          --keep-workspace  Keep the worktree and branch; only kill the session.
    """),
    "init": textwrap.dedent("""\
        agm init [--embedded|--split] [--no-git-init] [--no-repo-git]
                 [--no-config-git] [--no-notes-git] [--no-scripts-git]
                 [--dry-run] [PROJECT_NAME]
        agm init ... [-b BRANCH] [PROJECT_NAME] REPO_URL
        agm init --clone ... [-b BRANCH] REPO_URL

        Initialize a project in the current directory, or in PROJECT_NAME/. With
        REPO_URL, clone it into repo/ (split) or the project root (embedded). A
        single argument is a REPO_URL if it contains ://, github.com/ or
        github.com:, has the form git@HOST:PATH, or ends in .git.
        While no config.toml declares a dependency, the ones already under
        deps/ are recorded in the main config.toml [deps].

        The layout defaults to embedded when the project directory is already a
        git repo, else split. An embedded project outside any git repo gets one,
        and one without commits an initial commit of the generated .gitignore.

        Options:
          --embedded           Embedded layout: AgM data under .agm/.
          --split              Split layout: repo/, deps/, notes/, scripts/,
                               worktrees/, config/.
          --clone              Name the project directory after REPO_URL.
          -b, --branch BRANCH  Clone BRANCH.
          --no-git-init        Create no git repos in repo/ (embedded: the project
                               root), config/, notes/, scripts/.
          --no-repo-git        Create no git repo in repo/ (or the project root).
          --no-config-git      Create no git repo in config/.
          --no-notes-git       Create no git repo in notes/.
          --no-scripts-git     Create no git repo in scripts/.
    """),
    "workspace": textwrap.dedent("""\
        agm workspace COMMAND
        agm wsp COMMAND

        Manage workspaces: the main repo and the worktrees under the project's
        worktrees directory, with their config, dependency environment, setup
        scripts, and tmux sessions.

        Commands:
          open         Open a workspace's tmux session (also: agm open)
          close        Close a branch workspace (also: agm close)
          setup        Run the current workspace's setup scripts
          list         List the project's workspaces
          shell-regen  Regenerate a session's shell wrapper files
    """),
    "sync": textwrap.dedent("""\
        agm sync COMMAND

        Synchronize the main repo, dependency repos, and their worktrees.

        Commands:
          fetch  Fetch all repos and create missing local tracking branches
          pull   Fetch, then merge in every worktree
    """),
    "config": textwrap.dedent("""\
        agm config COMMAND

        Manage project configuration.

        Commands:
          copy    Copy the project's dot config files into a directory (alias: cp)
          env     Print shell statements that set the workspace environment
          update  Create missing config.toml files and complete [deps] tables

        Config files, later ones overriding earlier:
          <install-prefix>/.agm/config.toml
          the AgM home's config.toml ($AGM_HOME, else an installed
            <install-prefix>/.agm, else ~/.agm)
          the project config directory's config.toml
          in a branch workspace, the project config directory's
            worktrees/<branch>/config.toml
          ./.agm/config.toml

        String values expand $VAR and ${VAR} from the environment; a reference to
        an undefined variable stays literal, and \\$VAR is a literal $VAR.
        Path-valued settings, including [modules] lib_root and roots, also
        expand a leading ~.
    """),
    "worktree": textwrap.dedent("""\
        agm worktree COMMAND
        agm wt COMMAND

        Low-level Git worktree management.

        Commands:
          new     Create a worktree for a branch
          remove  Remove a worktree and its branch (alias: rm)
    """),
    "dep": textwrap.dedent("""\
        agm dep COMMAND

        Manage dependency repos and their worktrees under deps/. Config.toml
        [deps] tables record each workspace's dependency checkouts.

        Commands:
          list    List dependency checkouts
          new     Clone a dependency
          switch  Select or create a dependency checkout
          rm      Remove a dependency checkout (alias: remove)
    """),
    "pkg": textwrap.dedent("""\
        agm pkg COMMAND

        Manage AgL packages in AgM's versioned store and the current project's.

        Commands:
          init       Create a package
          check      Validate a package
          create     Build a package archive
          install    Install and activate a package
          switch     Activate an installed version
          uninstall  Remove an installed version
          list       List installed packages
          info       Describe an active package
          sync       Install the store's Python requirements

        package.toml [commands] tables form multi-word command paths; an entry
        names a program (documented by its @doc) or, without one, a group with
        its own doc. [aliases] maps alternate paths to commands or groups, and
        an alias path also names config tables: rev = "devel review" makes [rev]
        equivalent to [devel.review]. Manifest reference: docs/commands/pkg.md.
    """),
    "run": textwrap.dedent("""\
        agm run [--no-sandbox] [-f SETTINGS] [--no-patch] [--pty|--no-pty]
                [--memory LIMIT|--no-memory-limit] [--swap LIMIT|--no-swap-limit]
                [--dry-run] COMMAND [ARGS...]

        Run COMMAND in an Anthropic Sandbox Runtime (srt) sandbox.
        Sandboxed Codex launches include --no-daemon to keep execution inside srt.
        Exits with COMMAND's status; 128+N if signal N killed it.

        Options:
          --no-sandbox         Run COMMAND directly, without srt or settings.
          -f, --file SETTINGS  Use the SETTINGS file as-is.
          --no-patch           Do not add the project's notes/, scripts/, deps/, and
                               repo .git to filesystem.allowWrite (added inside a
                               project).
          --pty, --no-pty      Relay a pseudo-terminal when stdin and stdout are
                               terminals (default: on).
          --memory LIMIT       Run in a delegated systemd-run --user scope with
                               MemoryMax=LIMIT (default: 32G), exporting
                               SANDBOX_CGROUP.
          --swap LIMIT         Set MemorySwapMax=LIMIT (sandbox default: 0).
          --no-memory-limit    Do not set MemoryMax.
          --no-swap-limit      Do not set MemorySwapMax.

        LIMIT: 0, infinity or unlimited, a percentage, or whitespace-separated
        <number>[KMGTPE][B] groups (case-sensitive).

        config.toml: [run] and [run.COMMAND] set memory, swap, and pty;
        [run.COMMAND] alias = "OTHER" runs OTHER instead.

        Settings: each directory below contributes COMMAND.json, else the
        alias's file, else default.json; later files override earlier:
          1. $AGM_HOME/sandbox/ (for the AgM home default, see agm help config)
          2. the project config directory's sandbox/
          3. ./.sandbox/
        network and filesystem merge by key; lists append, deduplicated. A later
        deniedDomains entry removes an earlier allowedDomains one, and a later
        denyRead/denyWrite an earlier allowRead/allowWrite. ignoreViolations is
        replaced, as is any other top-level key that is not null.
    """),
    "tmux": textwrap.dedent("""\
        agm tmux COMMAND

        Manage tmux sessions and layouts.

        Commands:
          open    Create a tmux session
          close   Kill a tmux session
          layout  Tile a window's panes
    """),
    "check": textwrap.dedent("""\
        agm check [OPTIONS] FILE...

        Statically check each AgL FILE, from parsing through lowering, without
        running anything. A FILE needs no `program def`. Every FILE is checked;
        diagnostics go to stderr as `path:line[:col[-[endline:]endcol]]: error:
        message` (or `warning:`). For package structure, see agm pkg check.

        Options:
        """)
    + _MODULE_PATH_ROW
    + _NO_STDLIB_ROW
    + _WARNING_ROW
    + textwrap.dedent("""\

        Exit codes:
          0  No errors (warnings do not count; denied ones are errors).
          1  An error diagnostic, an unreadable FILE, invalid module roots, or an
             invalid [warnings] config.
    """),
    "test": textwrap.dedent("""\
        agm test [OPTIONS] [TARGET...]

        Run AgL tests (`@test` functions), each in its own process. With no
        TARGET, run the tests/ directory of the package containing the current
        directory.

        Targets:
          DIR                      The test files under DIR (a package: its tests/)
          FILE.agl                 All tests of FILE
          FILE.agl::PATH           The test, or all tests of the scope, at PATH
          'FILE.agl::PATH[LABEL]'  One case

        A test gets empty working and temporary directories and no input.
        Settings and @param bindings have their declared defaults. Agent calls
        and std/http requests are blocked unless the test fakes or allows them.
        Shell commands and the filesystem are real; a test can fake shell commands.

        Options:
        """)
    + _MODULE_PATH_ROW
    + _NO_STDLIB_ROW
    + _TEST_WARNING_ROW
    + textwrap.dedent("""\
          --jobs N               Run N tests at a time (default: the CPU count).
          --timeout DURATION     Time limit per test, such as 30, 10m or 2h (default: 60).
          --fail-fast            Stop after the first failure.
          --show-output          Show the output of passing tests too.
          --quiet                Show progress as one character per test, and
                                 name only failures.
          --list                 List the selected tests without running them.

        Exit codes:
          0      Every selected test passed.
          1      A test failed, a file did not compile, a TARGET matched nothing,
                 or nothing was selected.
          2      Command-line error.
          128+N  Terminated by signal N (Ctrl-C: 130), after cleanup.
    """),
    "help": textwrap.dedent("""\
        agm help [COMMAND...]

        Show the command overview, or COMMAND's help (as agm COMMAND --help).
    """),
}

# Exit-code rows shared by the commands that run AgL code.
_TERMINATION_EXIT_CODE_ROWS = """\
  128+N  Terminated by signal N (SIGTERM: 143, SIGHUP: 129), after cleanup.
  0-255  The code passed to std/os::exit.
"""

# Help for commands that take the shared execution options: the text before and after
# their ``Execution options`` section.
_EXECUTION_HELP_TEXTS: dict[str, tuple[str, str]] = {
    "exec": (
        textwrap.dedent("""\
            agm exec [OPTIONS] (FILE | PACKAGE/MODULE::PROGRAM | -c SOURCE)
                     [ARG]... [--NAME VALUE]...

            Run an AgL program from FILE, an installed PACKAGE/MODULE::PROGRAM, or
            inline SOURCE.

            Options:
              -c, --code SOURCE      AgL source; wrapped in `program def main`
                                     unless it declares a program.
              -p, --program PATH     Select a `program def` by declaration path.
            """)
        + _MODULE_PATH_ROW
        + _NO_STDLIB_ROW
        + _WARNING_ROW,
        textwrap.dedent("""\
            Execution options override config files; a `std/config::KEY := VALUE`
            write overrides an engine setting from its program point. A program
            parameter named like an engine setting shadows its bare flag;
            `--std.config.NAME` always addresses the setting.

            Program arguments:
              The selected program's value parameters fill ARG slots (positional)
              and take --NAME options (named). bool: --NAME/--no-NAME; Option[T]:
              --NAME VALUE/--no-NAME, Optional[T] also --NAME default; text:
              verbatim; Agent: host Agent syntax; others: JSON or AgL value syntax,
              but a type with its own `Parse` reads its own notation (duration:
              30m, path: ~/x).
              Reached `@param` bindings and `def` parameters add bare and
              dotted flags (--A.logging.verbose). An omitted value falls back
              through @opt-env, the program's tables, @inherit, @config, the
              manifest, the declaration route, then the default
              (docs/commands/agl.md, "Configuration").
              A bare flag matching several bindings errors when used.

            With a single program or -p, `agm exec FILE -h` shows the program's
            help. With several programs and no -p, this help lists them.

            Forked std/ps processes are awaited at a normal end; Ctrl-C, SIGTERM/SIGHUP,
            an uncaught error, or std/os::exit terminate them (detached ones excepted).

            Exit codes:
              0      Success.
              1      Failure before execution: unreadable source, static error,
                     invalid config or arguments, or a denied warning.
              2      Uncaught AgL exception.
              130    Interrupted by Ctrl-C.
            """)
        + _TERMINATION_EXIT_CODE_ROWS,
    ),
    "repl": (
        textwrap.dedent("""\
            agm repl [OPTIONS]

            Evaluate AgL entries in one persistent session: bindings, types, and
            declarations accumulate, and each entry runs exactly once.

            Options:
              --quiet                Do not echo entry results.
              --plain                Use the plain line front end even on a terminal.
              --no-stdlib            Disable the automatic `import std/prelude::*`;
                                     kept by :reset.
            """)
        + _WARNING_ROW,
        textwrap.dedent("""\
            Engine settings override [exec] config; a `std/config::KEY := VALUE`
            entry holds for the session until :reset.

            The interactive console needs a terminal on stdin and stdout and TERM
            other than dumb; otherwise the plain front end runs, without styling.

            :help lists meta-commands; :quit or Ctrl-D exits; Ctrl-C cancels the
            current entry. Forked std/ps processes: Ctrl-C or an uncaught error
            terminates the entry's; exit and :reset terminate all (detached ones excepted).

            Exit codes:
              0      Normal exit.
              1      Setup failure before the prompt: invalid [exec] or [warnings]
                     config, invalid option, or an unwritable --trace-file.
            """)
        + _TERMINATION_EXIT_CODE_ROWS,
    ),
}

_HELP_ALIASES: dict[str, str] = {
    "wt": "worktree",
    "wsp": "workspace",
}

# Subcommand paths documented by another path's help.
_PATH_ALIASES: dict[tuple[str, ...], tuple[str, ...]] = {
    ("workspace", "open"): ("open",),
    ("workspace", "close"): ("close",),
    ("config", "cp"): ("config", "copy"),
    ("worktree", "rm"): ("worktree", "remove"),
    ("dep", "remove"): ("dep", "rm"),
}

_PATH_HELP_TEXTS: dict[tuple[str, ...], str] = {
    ("dev", "definition"): textwrap.dedent("""\
        agm dev definition [OPTIONS] FILE LINE COLUMN

        Find the declaration of the AgL name at LINE and COLUMN (1-based, in
        characters) of FILE. Prints one `path:line:col: text` line per
        declaration, with an absolute path and the declaration's source line.
        FILE must resolve its imports; type checking refines field, method, and
        pattern lookups when it succeeds.

        Options:
          --stdin                Read FILE's text from stdin (e.g. an unsaved
                                 buffer); imports still resolve from FILE.
        """)
    + _MODULE_PATH_ROW
    + _NO_STDLIB_ROW
    + textwrap.dedent("""\

        Exit codes:
          0  A declaration was found.
          1  None was found, or an unreadable FILE, a position outside it,
             invalid module roots, or a load or scope error.
    """),
    ("dev", "highlight"): textwrap.dedent("""\
        agm dev highlight TARGET [--output PATH]

        Export an AgL highlighting definition. TARGET is kde (XML), textmate
        (JSON), sublime (Sublime Text/bat YAML), or emacs (Lisp keyword
        inventory).

        Options:
          --output PATH  Write UTF-8 to PATH, creating parent directories and
                         replacing an existing file. Default: stdout.
    """),
    ("workspace", "setup"): textwrap.dedent("""\
        agm workspace setup [--dry-run]

        Run the current workspace's configured setup scripts.
    """),
    ("workspace", "list"): textwrap.dedent("""\
        agm workspace list [-v]

        List the project's workspaces, whether or not their sessions run.

        Options:
          -v, --verbose  Show workspace directories.
    """),
    ("workspace", "shell-regen"): textwrap.dedent("""\
        agm workspace shell-regen [--dry-run] SHELL_DIR

        Regenerate the session shell wrapper and rc files in SHELL_DIR, for
        manual recovery. PROJ_DIR and REPO_DIR supply the workspace paths.
    """),
    ("sync", "fetch"): textwrap.dedent("""\
        agm sync fetch [--dry-run]

        Fetch the main repo and all checked-out dependencies, then create missing
        local tracking branches.
    """),
    ("sync", "pull"): textwrap.dedent("""\
        agm sync pull [--dry-run]

        Run agm sync fetch, then git merge in the main workspace, every branch
        workspace, and every dependency worktree. A checkout whose branch has no
        upstream is skipped; a merge that fails stops the command.
    """),
    ("config", "copy"): textwrap.dedent("""\
        agm config copy [--dry-run] DIRNAME

        Copy the project's dot config files into the existing directory DIRNAME.
        Alias: cp.
    """),
    ("config", "env"): textwrap.dedent("""\
        agm config env

        Print shell statements that set the current workspace's environment from
        the project and workspace config.toml [deps] tables, .env, .env.local,
        and env.sh. Apply with: eval "$(agm config env)"
    """),
    ("config", "update"): textwrap.dedent("""\
        agm config update [--dry-run]

        Create missing project and workspace config.toml files in the project
        config directory and complete the [deps] table of each for the
        dependencies its workspace declares: its own entries and, in a branch
        workspace, the main workspace's. Dependencies that are only on disk or
        only in another branch workspace's table are not added.

        An entry naming an existing checkout of its dependency is kept, so an
        agm dep switch selection survives. A missing or dangling entry is set to
        the checkout named after the workspace's branch, else the main checkout.
    """),
    ("worktree", "new"): textwrap.dedent("""\
        agm worktree new [-d DIR] [--fetch | --no-fetch] [--dry-run] BRANCH

        Create a worktree for BRANCH, creating the branch or checking out an
        existing one.

        Options:
          -d, --dir DIR  Create it under DIR instead of the project's worktrees
                         directory.
          --fetch       Fetch Git remotes before resolving branches.
          --no-fetch    Resolve remote branches from local refs (default).
    """),
    ("worktree", "remove"): textwrap.dedent("""\
        agm worktree remove [-f] [--dry-run] BRANCH

        Remove BRANCH's worktree and safe-delete its local branch (git branch
        -d). Alias: rm.

        Options:
          -f, --force  Remove despite uncommitted changes or a lock.
    """),
    ("dep", "list"): textwrap.dedent("""\
        agm dep list [-v] [--all]

        List the current workspace's dependencies as DEP/BRANCH: its own
        config.toml [deps] entries and, in a branch workspace, those it
        inherits from the main workspace.

        Options:
          -v, --verbose  Show checkout paths and mark inherited entries.
          --all          List every dependency checkout on disk.
    """),
    ("dep", "new"): textwrap.dedent("""\
        agm dep new [-b BRANCH] [--dry-run] REPO_URL

        Clone a dependency into deps/.

        Options:
          -b, --branch BRANCH  Clone BRANCH instead of the default branch.
    """),
    ("dep", "switch"): textwrap.dedent("""\
        agm dep switch [-b] [--fetch | --no-fetch] [--dry-run] DEP BRANCH

        Use DEP's checkout named BRANCH (directory name or checked-out branch),
        adding a worktree at deps/DEP/BRANCH for an existing branch if none
        exists, and record it in the current workspace's config.toml [deps],
        overriding an entry inherited from the main workspace.

        Options:
          -b, --branch  Create BRANCH from DEP's default branch first.
          --fetch      Fetch Git remotes before resolving branches.
          --no-fetch   Resolve remote branches from local refs (default).
    """),
    ("dep", "rm"): textwrap.dedent("""\
        agm dep rm [--dry-run] DEP/NAME_OR_BRANCH | DEP/repo | DEP/MAIN_CHECKOUT
        agm dep rm --all [--dry-run] DEP

        Remove a dependency worktree (by directory name under deps/DEP/ or
        checked-out branch) and its local branch, the main checkout (DEP/repo or
        its directory name) when no worktree is linked to it, or with --all the
        whole deps/DEP/ directory. Alias: remove.

        Removing a whole dependency deletes its config.toml [deps] entries;
        removing a worktree makes the entries selecting it select the main
        checkout. Each changed config file is reported.

        A target is a relative path without . or .. components, resolving below
        deps/ (a worktree below its dependency). A worktree that is locked, has
        uncommitted or untracked files or initialized submodules, or is on an
        unmerged branch stops removal before anything is removed; with --all, so
        does a detached or out-of-dependency one.
    """),
    ("pkg", "init"): textwrap.dedent("""\
        agm pkg init [--name NAME] [--version VERSION] [--dry-run] [DIR]

        Create a package in DIR (default: the current directory, created if
        missing): a package.toml manifest and a starter src/main.agl.

        Options:
          --name NAME        Package name (default: the directory name).
          --version VERSION  Initial version (default: 0.1.0).
    """),
    ("pkg", "check"): textwrap.dedent("""\
        agm pkg check [DIR]

        Validate and compile the package in DIR (default: the current directory):
        manifest, module-tree discipline, registered program references, every
        module including those in tests/, with [test.dependencies], and [python]
        and [test.python] requirements, which are reported, not installed (see
        agm pkg sync).
    """),
    ("pkg", "create"): textwrap.dedent("""\
        agm pkg create [-o FILE] [--dry-run] [DIR]

        Validate and compile the package in DIR (default: the current directory)
        and write a deterministic <name>-<version>.agmpkg archive beside it, or
        to FILE.
        tests/ and the manifest's [test] tables are left out.

        Options:
          -o, --output FILE  Write the archive to FILE.
    """),
    ("pkg", "install"): textwrap.dedent("""\
        agm pkg install [--project] [--editable] [--reinstall] [--shadow] [--dry-run] SRC

        Install a package directory or .agmpkg archive into the store and
        activate it. A package that does not compile is refused. URL
        dependencies are fetched and verified against their SHA-256. If any
        [python] requirement of the packages a sync covers (see sync) is
        unsatisfied, all of them are installed together into AgM's interpreter
        (uv, else pip); a failure fails the install. Installing a selected
        version whose store directory is gone re-creates it.

        With --project the package goes into the current project's store, which
        is visible only inside the project and whose packages replace
        same-named global ones there. Its dependencies resolve from the project
        store, then the global selection; missing path or URL dependencies
        install into the project store. The project packages' [python]
        requirements are instead rebuilt as a whole into the project's Python
        overlay, never into AgM's interpreter, and never as a different
        version of anything AgM's interpreter has; a failure fails the install.

        Options:
          --project    Use the current project's store, not the global one;
                       not for std.
          --editable   Activate the SRC directory in place. This development
                       install also resolves its [test.dependencies] and
                       installs its [test.python] requirements.
          --reinstall  Replace the installation of the same name and version;
                       not with --editable.
          --shadow     Replace conflicting registered commands instead of
                       failing.
    """),
    ("pkg", "uninstall"): textwrap.dedent("""\
        agm pkg uninstall [--project] [--dry-run] NAME[@VERSION]

        Remove a stored version (default: the active one), clearing its
        activation. One holding files that are not part of the package is refused
        unchanged. An editable package is only deactivated, as is a selection
        whose store directory is already gone (with a warning).

        Options:
          --project  Use the current project's store, not the global one; this
                     rebuilds its Python overlay, rerunning the installer.
    """),
    ("pkg", "switch"): textwrap.dedent("""\
        agm pkg switch [--project] [--dry-run] NAME@VERSION

        Activate a version already in the store, installing unsatisfied
        [python] requirements as install does.

        Options:
          --project  Use the current project's store, not the global one; this
                     rebuilds its Python overlay, rerunning the installer.
    """),
    ("pkg", "list"): textwrap.dedent("""\
        agm pkg list

        List installed versions and active editable packages; active means the
        store selection a run uses (development checkouts aside), [packages]
        pins included. Inside a project, list both stores, global first, each
        line ending in its store (global or project). An index selection the
        effective selection replaces stays listed, marked (shadowed).
    """),
    ("pkg", "info"): textwrap.dedent("""\
        agm pkg info NAME

        Show an active package's metadata, registered commands, direct
        dependencies, and [python] requirements, each installed VERSION,
        installed VERSION (unsatisfied), missing, stale overlay, or not
        applicable (marker false). An editable package's test dependencies and
        [test.python] requirements follow in sections of their own.

        Look NAME up in the effective selection (as for list), check
        dependencies against it, and print a "store: global|project" line
        naming the index selections it shadows (always inside a project, else
        only when it shadows one).
    """),
    ("pkg", "sync"): textwrap.dedent("""\
        agm pkg sync [--project] [--dry-run]

        If any [python] requirement of the global index selection (and of the
        global packages pinned in the install-prefix or AgM home config) is
        unsatisfied, install all of them together into AgM's interpreter (uv,
        else pip) and list the unsatisfied ones. Editable packages' [test.python]
        requirements count as theirs. Nothing is uninstalled.

        Options:
          --project  Instead rebuild the Python overlay of the current project
                     store's index selection (and of the project packages pinned
                     in the install-prefix, home or project config) and list
                     every requirement installed into it. Always rebuilds,
                     which also cures a stale overlay.
    """),
    ("tmux", "open"): textwrap.dedent("""\
        agm tmux open [-d] [-n PANES] [--dry-run] [SESSION]

        Create a tmux session, named SESSION or by tmux.

        Options:
          -d, --detach           Do not attach to the session.
          -n, --num-panes PANES  Create the session with PANES panes.
    """),
    ("tmux", "close"): textwrap.dedent("""\
        agm tmux close [--dry-run] SESSION

        Kill the tmux session SESSION.
    """),
    ("tmux", "layout"): textwrap.dedent("""\
        agm tmux layout [-w WINDOW_ID] [--dry-run] PANES

        Apply AgM's tiled layout for PANES panes to the current tmux window.

        Options:
          -w, --window WINDOW_ID  Target window WINDOW_ID instead.
    """),
}


def _registered_command_overview() -> tuple[tuple[str, str], ...] | None:
    """Read registered command names and summaries, without compiling any program, if possible.

    A command's summary is the opening paragraph of its program's ``@doc``,
    cached in the activation index when the package was installed.
    """
    try:
        from agnette.agm.cli_dispatch import load_command_index
        from agnette.config.context import current_config_context

        context = current_config_context()
        index = load_command_index(home=context.home, proj_dir=context.proj_dir, cwd=context.cwd)
    except (OSError, SystemExit, ValueError):
        return None
    return tuple(
        (path_name, first_paragraph(registration.doc) if registration.doc else "")
        for path_name, registration in sorted(index.commands.items())
    )


def overview_page() -> tuple[str, bool]:
    """Return the overview, and whether the registered commands it lists could be read."""
    lines = [
        "Agnette - Agentic Notation & Execution Toolkit",
        "AgM (Agnette Manager) CLI and AgL (Agnette Language) workflow DSL",
        "",
        "Usage: agm COMMAND [ARGS]...",
        "",
        "Commands:",
    ]
    width = help_width()
    lines.extend(format_description_column(COMMAND_OVERVIEW, width=width))
    registered_commands = _registered_command_overview()
    if registered_commands:
        lines.extend(("", "Registered commands:"))
        lines.extend(format_description_column(registered_commands, width=width))
    lines.extend(
        [
            "",
            "Options:",
            "  --version             Show the AgM and AgL standard-library versions.",
            "  --install-completion  Install shell completion for the current shell.",
            "  --show-completion     Print the shell completion script.",
            "",
            "Command options:",
            "  -h, --help  Show the command's help.",
            "  --dry-run   Print planned actions instead of performing them, where the",
            "              command's usage lists it.",
            "",
            "Run 'agm help COMMAND' for a command's help.",
        ]
    )
    return "\n".join(lines) + "\n", registered_commands is not None


def help_text_for(command: str) -> str | None:
    canonical = _HELP_ALIASES.get(command, command)
    if canonical in _EXECUTION_HELP_TEXTS:
        from agnette.agm.cli_support.program_options import execution_options_section

        before, after = _EXECUTION_HELP_TEXTS[canonical]
        return f"{before}\n{execution_options_section(width=help_width())}\n{after}"
    return _HELP_TEXTS.get(canonical)


def _canonical_command_path(command_path: Sequence[str]) -> tuple[str, ...]:
    """Resolve command-group and subcommand aliases to the path documenting them."""
    head, *rest = command_path
    path = (_HELP_ALIASES.get(head, head), *rest)
    return _PATH_ALIASES.get(path, path)


def help_page_for(command_path: Sequence[str]) -> str:
    """Return the built-in *command_path*'s help, its usage spelled as typed when it is an alias.

    Raises ``ValueError`` for a path that names no built-in command.
    """
    normalized = _canonical_command_path(command_path)
    if len(normalized) == 1:
        text = help_text_for(normalized[0])
    else:
        text = _PATH_HELP_TEXTS.get(normalized)
    if text is None:
        raise ValueError(f"unknown command path: {' '.join(command_path)}")
    usage, separator, body = text.partition("\n\n")
    typed = f"agm {' '.join(command_path)}"
    if typed not in usage:
        usage = usage.replace(f"agm {' '.join(normalized)}", typed)
    return usage + separator + body


def _usage_lines(command_path: Sequence[str]) -> str | None:
    """Return *command_path*'s usage lines, or ``None`` for a path without a help page here."""
    if not command_path:
        return None
    try:
        return help_page_for(command_path).partition("\n\n")[0]
    except ValueError:
        return None


def error_clause(sentence: str) -> str:
    """Return *sentence* as it reads after ``error: ``: uncapitalized, without its period."""
    return f"{sentence[:1].lower()}{sentence[1:].removesuffix('.')}"


def unknown_command_message(words: Sequence[str], package_commands: Iterable[str] = ()) -> str:
    """Say which command path at the start of *words* is unknown, and which ones are there.

    *package_commands* are the paths of the registered commands.
    """
    paths: list[tuple[str, ...]] = [
        *((name,) for name in (*COMMAND_NAMES, *COMMAND_ALIASES)),
        *_PATH_HELP_TEXTS,
        *_PATH_ALIASES,
        *(tuple(path.split()) for path in package_commands),
    ]
    known = [path[:end] for path in paths for end in range(1, len(path) + 1)]
    unknown = next(
        path for end in range(1, len(words) + 1) if (path := tuple(words[:end])) not in known
    )
    siblings = [path[-1] for path in known if path[:-1] == unknown[:-1]]
    hint = name_clause(unknown[-1], siblings, "commands")
    return "; ".join(filter(None, (f"no such command '{' '.join(unknown)}'", hint)))


def command_path_named_by(args: Sequence[str]) -> list[str]:
    """The longest run of *args*' leading words that names a command with a help page here."""
    words = list(takewhile(lambda arg: not arg.startswith("-"), args))
    return next(
        (words[:end] for end in range(len(words), 0, -1) if _usage_lines(words[:end]) is not None),
        [],
    )


# Commands whose command-line errors exit with a status other than 1.
_USAGE_STATUS: dict[tuple[str, ...], int] = {("test",): 2}


def exit_with_usage_error(command_path: Sequence[str], message: str) -> NoReturn:
    """Report *message*, the command's usage lines, and where its help is; exit with status 1.

    ``agm test`` exits with status 2 instead.

    The empty path is ``agm`` itself, and a path without a help page here (a package
    command) has no usage lines to show.
    """
    print(message, file=sys.stderr)
    usage = _usage_lines(command_path)
    if usage is not None:
        prefix = "usage: "
        print(prefix + usage.replace("\n", "\n" + " " * len(prefix)), file=sys.stderr)
    if command_path:
        print(f"Run 'agm help {' '.join(command_path)}' for details.", file=sys.stderr)
    else:
        print("Run 'agm help' to see available commands.", file=sys.stderr)
    raise SystemExit(_USAGE_STATUS.get(tuple(command_path), 1))
