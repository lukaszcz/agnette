"""Cross-cutting guarantees of ``std/git``: paths, operands, and editors."""

from __future__ import annotations

import shutil
from collections.abc import Sequence
from pathlib import Path

import pytest

from tests._agl_git_helpers import (
    agl_check,
    agl_completed,
    agl_raises,
    run_git_program,
    status_literal,
    tracked_entry,
    untracked_entry,
)
from tests._git_helpers import (
    clone_bare_remote,
    commit_file,
    conflicted_merge,
    conflicting_branches,
    git_fails,
    git_lines,
    git_output,
    git_rev,
    git_run,
    init_repo,
    worktree_files,
    write_file,
)


def test_ref_completion_uses_agl_environment(
    tmp_path: Path,
    env: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo = init_repo(tmp_path / "repo", env)
    body = """
std/env::environ.set("GIT_DIR", "missing-git-directory")
print(git::is-repo())
print(completions::[ref](""))
"""
    assert run_git_program(body, repo, monkeypatch, capsys, imports=("std/env",)) == "false\n[]\n"


def test_ref_completion_filters_prefix(
    tmp_path: Path,
    env: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo = init_repo(tmp_path / "repo", env)
    commit_file(repo, env, name="file")
    git_run(repo, ["branch", "feature-one"], env)
    git_run(repo, ["branch", "other"], env)
    body = 'print(completions::[ref]("feature"))'
    assert run_git_program(body, repo, monkeypatch, capsys) == '["feature-one"]\n'


def test_status_paths_are_root_relative_and_feed_add_from_any_subdirectory(
    tmp_path: Path,
    env: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo = init_repo(tmp_path / "repo", env)
    for directory in ("sub/deep", "other"):
        (repo / directory).mkdir(parents=True)
    commit_file(repo, env, name="sub/deep/tracked.txt", content="one\n")
    commit_file(repo, env, name="sub/keep.txt")
    head = git_rev(repo, env)
    write_file(repo, "sub/deep/tracked.txt", "two\n")
    for name in ("top.txt", "other/far.txt", "sub/deep/leaf.txt", "sub/sp ace.txt"):
        write_file(repo, name, "new\n")
    deep = "repo/sub/deep"

    def expected_status(*names: str, untracked: Sequence[str] = ()) -> str:
        changes = {n: tracked_entry(n, staged="Added") for n in names}
        changes["sub/deep/tracked.txt"] = tracked_entry("sub/deep/tracked.txt", staged="Modified")
        entries = [changes[n] for n in sorted(changes)]
        return status_literal(head, *entries, *(untracked_entry(n) for n in untracked))

    sub_paths = (
        f'git::status(repo = "{deep}").entries'
        '.select(fn(e: StatusEntry) => e.path.starts-with("sub/"))'
        ".map(fn(e: StatusEntry) => e.path)"
    )
    rest_paths = (
        f'git::status(repo = "{deep}").entries'
        ".select(fn(e: StatusEntry) => e.state is Untracked)"
        ".map(fn(e: StatusEntry) => e.path)"
    )
    body = f'let initial = git::status(repo = "{deep}")\n'
    # The paths found from one directory stage the same files when added from another.
    body += f'let sub-paths = {sub_paths}\ngit::add(sub-paths, "{deep}")\n'
    body += agl_check(
        "first",
        f'git::status(repo = "{deep}")',
        expected_status(
            "sub/deep/leaf.txt", "sub/sp ace.txt", untracked=["other/far.txt", "top.txt"]
        ),
    )
    body += f'let rest = {rest_paths}\ngit::add(rest, "repo/other")\n'
    body += agl_check(
        "second",
        'git::status(repo = "repo/sub")',
        expected_status("other/far.txt", "sub/deep/leaf.txt", "sub/sp ace.txt", "top.txt"),
    )
    # The paths of a diff unstage exactly what they name.
    body += 'let staged = git::diff(CommitToIndex("HEAD"), repo = "repo/sub")\n'
    body += 'git::reset-files(staged.map(fn(c: FileChange) => c.path), "HEAD", "repo/sub")\n'
    body += agl_check("restored", f'git::status(repo = "{deep}")', "initial")

    out = run_git_program(body, tmp_path, monkeypatch, capsys)

    assert out.splitlines() == ["ok"] * 3
    assert git_lines(repo, ["diff", "--cached", "--name-only"], env) == []


@pytest.mark.parametrize("pathspec_env", ["GIT_LITERAL_PATHSPECS", "GIT_ICASE_PATHSPECS"])
def test_pathspec_environment_does_not_override_literal_paths(
    pathspec_env: str,
    tmp_path: Path,
    env: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo = init_repo(tmp_path / "repo", env)
    commit_file(repo, env, name="a*.txt", message="lowercase")
    commit_file(repo, env, name="A*.txt", message="uppercase")
    write_file(repo, "a*.txt", "changed\n")
    write_file(repo, "A*.txt", "changed\n")
    monkeypatch.setenv(pathspec_env, "1")

    body = agl_check("files", 'git::files(["a*.txt"], "repo")', '["a*.txt"]')
    body += agl_check(
        "diff",
        'git::diff(paths = ["a*.txt"], repo = "repo").map(fn(c: FileChange) => c.path)',
        '["a*.txt"]',
    )
    body += agl_check(
        "log",
        'git::log(paths = ["a*.txt"], repo = "repo").map(fn(c: Commit) => c.subject)',
        '["lowercase"]',
    )
    out = run_git_program(body, tmp_path, monkeypatch, capsys)

    assert out.splitlines() == ["ok"] * 3


def test_paths_are_matched_literally(
    tmp_path: Path,
    env: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo = init_repo(tmp_path / "repo", env)
    commit_file(repo, env, name="a*", content="star\n", message="add a*")
    commit_file(repo, env, name="ab", content="ab\n", message="add ab")
    head = git_rev(repo, env)
    write_file(repo, "a*", "star edited\n")
    write_file(repo, "ab", "ab edited\n")
    write_file(repo, "u*", "u\n")
    write_file(repo, "ux", "u\n")

    def status(*entries: str) -> str:
        return status_literal(head, *entries)

    star = tracked_entry("a*", unstaged="Modified")
    other = tracked_entry("ab", unstaged="Modified")
    pending = (star, other, untracked_entry("u*"), untracked_entry("ux"))
    star_staged = [tracked_entry("a*", staged="Modified"), *pending[1:]]
    body = agl_check("tracked", 'git::files(["a*"], "repo")', '["a*"]')
    body += agl_check(
        "history",
        'git::log(paths = ["a*"], repo = "repo").map(fn(c: Commit) => c.subject)',
        '["add a*"]',
    )
    body += agl_check(
        "diff", 'git::diff(paths = ["a*"], repo = "repo")', '[FileChange("a*", Modified)]'
    )
    body += agl_check(
        "stat",
        'git::diff-stat(paths = ["a*"], repo = "repo")',
        '[FileStat("a*", Some(1), Some(1))]',
    )
    body += 'git::add(["a*"], "repo")\n'
    body += agl_check("added", 'git::status(repo = "repo")', status(*star_staged))
    body += agl_check(
        "index",
        'git::diff(CommitToIndex("HEAD"), repo = "repo")',
        '[FileChange("a*", Modified)]',
    )
    body += 'git::reset-files(["a*"], repo = "repo")\n'
    body += agl_check("unstaged", 'git::status(repo = "repo")', status(*pending))
    body += agl_check(
        "stashed", 'git::stash::push(paths = ["a*"], repo = "repo").is-some()', "true"
    )
    body += agl_check("kept", 'git::status(repo = "repo")', status(*pending[1:]))
    body += 'let _ = git::stash::pop(repo = "repo")\n'
    body += agl_check("popped", 'git::status(repo = "repo")', status(*pending))
    body += 'git::checkout-files(["a*"], repo = "repo")\n'
    body += agl_check("restored", 'git::status(repo = "repo")', status(*pending[1:]))
    body += 'git::clean(["u*"], repo = "repo")\n'
    body += agl_check("cleaned", 'git::status(repo = "repo")', status(other, pending[3]))
    body += 'git::remove(["a*"], repo = "repo")\n'
    body += agl_check(
        "removed",
        'git::status(repo = "repo")',
        status(tracked_entry("a*", staged="Deleted"), other, pending[3]),
    )

    out = run_git_program(body, tmp_path, monkeypatch, capsys)

    assert out.splitlines() == ["ok"] * 13
    assert sorted(p.name for p in repo.iterdir() if p.name != ".git") == [
        "README.md",
        "ab",
        "ux",
    ]
    assert (repo / "ab").read_text(encoding="utf-8") == "ab edited\n"


_OPERATION_STATE = ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "rebase-merge", "sequencer")


def _snapshot(repo: Path, env: dict[str, str]) -> dict[str, object]:
    """Return everything an operation could change in *repo*, as plain comparable values."""
    return {
        "head": git_rev(repo, env),
        "head-ref": git_output(repo, ["rev-parse", "--symbolic-full-name", "HEAD"], env),
        "refs": git_lines(repo, ["for-each-ref", "--format=%(refname) %(objectname)"], env),
        "config": git_lines(repo, ["config", "--local", "--list"], env),
        "status": git_lines(repo, ["status", "--porcelain=v2", "--branch", "-uall"], env),
        "index": git_lines(repo, ["ls-files", "--stage"], env),
        "stash": git_lines(repo, ["stash", "list", "--format=%H %gs"], env),
        "files": worktree_files(repo),
        "operation": [name for name in _OPERATION_STATE if (repo / ".git" / name).exists()],
    }


# Each operand is an option its subcommand accepts (`--force`, `--hard`, `--squash`, `--abort`,
# `--quit`, `--quiet`, ...), and would act as one if it reached git unguarded.
@pytest.mark.parametrize(
    ("template", "operands"),
    [
        ('git::checkout({}, "repo")', ["--force", "-f", "--orphan=x"]),
        ('git::reset({}, Mixed, "repo")', ["--hard", "--force", "--orphan=x"]),
        ('git::merge({}, repo = "repo")', ["--force", "--orphan=x", "--squash"]),
        ('git::merge({}, repo = "merging")', ["--abort", "--quit", "--orphan=x"]),
        ('git::branch::delete({}, repo = "repo")', ["--force", "--orphan=x", "--list"]),
        ('git::stash::drop({}, "repo")', ["--force", "--orphan=x", "--quiet"]),
    ],
)
def test_option_like_operands_never_act_as_options(
    template: str,
    operands: list[str],
    tmp_path: Path,
    env: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    if '"merging"' in template:
        repo = conflicted_merge(tmp_path / "merging", env)
    else:
        repo = init_repo(tmp_path / "repo", env)
        commit_file(repo, env, name="f.txt", content="base\n")
        git_run(repo, ["checkout", "-qb", "other"], env)
        commit_file(repo, env, name="o.txt")
        git_run(repo, ["checkout", "-q", "main"], env)
        for content in ("stash one", "stash two"):
            write_file(repo, "f.txt", content + "\n")
            git_run(repo, ["stash", "push", "-q"], env)
        write_file(repo, "f.txt", "staged\n")
        git_run(repo, ["add", "f.txt"], env)
        write_file(repo, "f.txt", "unstaged\n")
        write_file(repo, "u.txt", "untracked\n")
    before = _snapshot(repo, env)

    out = run_git_program(
        "".join(agl_raises(template.format(f'"{operand}"')) for operand in operands),
        tmp_path,
        monkeypatch,
        capsys,
    )

    # Rejected before any state change: the repository is left exactly as it was.
    assert _snapshot(repo, env) == before
    assert out.splitlines() == ["raised"] * len(operands)


def _resolved(repo: Path, env: dict[str, str]) -> Path:
    """Resolve the conflict in ``f.txt`` of *repo* and stage it."""
    write_file(repo, "f.txt", "resolved\n")
    git_run(repo, ["add", "f.txt"], env)
    return repo


def test_failing_editors_do_not_affect_merge_revert_and_resume(
    tmp_path: Path,
    env: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    merge = init_repo(tmp_path / "merge", env)
    git_run(merge, ["checkout", "-qb", "other"], env)
    commit_file(merge, env, name="o.txt")
    git_run(merge, ["checkout", "-q", "main"], env)
    commit_file(merge, env, name="m.txt")
    revert = init_repo(tmp_path / "revert", env)
    commit_file(revert, env, name="r.txt")
    resume_merge = _resolved(conflicted_merge(tmp_path / "resume-merge", env), env)
    resume_rebase = init_repo(tmp_path / "resume-rebase", env)
    conflicting_branches(resume_rebase, env)
    git_run(resume_rebase, ["checkout", "-q", "other"], env)
    git_fails(resume_rebase, ["rebase", "main"], env)
    _resolved(resume_rebase, env)
    repos = (merge, revert, resume_merge, resume_rebase)
    for repo in repos:
        git_run(repo, ["config", "core.editor", "false"], env)
    # `GIT_MERGE_AUTOEDIT` stands in for the terminal that makes git edit merge messages.
    failing = {"GIT_EDITOR": "false", "GIT_MERGE_AUTOEDIT": "yes"}
    plain = (
        (merge, ["merge", "--no-ff", "other"]),
        (resume_merge, ["merge", "--continue"]),
        (resume_rebase, ["rebase", "--continue"]),
    )
    # Unprotected, each of them runs the failing editor and fails. Outside a terminal git never
    # edits a revert message, so the revert step guards only the outcome.
    for repo, args in plain:
        copy = Path(shutil.copytree(repo, tmp_path / f"plain-{repo.name}"))
        git_fails(copy, args, {**env, **failing})
    for name, value in failing.items():
        monkeypatch.setenv(name, value)

    out = run_git_program(
        agl_completed("merged", 'git::merge("other", Never, repo = "merge")')
        + agl_completed("reverted", 'git::revert(["HEAD"], "revert")')
        + agl_completed("resumed-merge", 'git::resume(Merging, "resume-merge")')
        + agl_completed("resumed-rebase", 'git::resume(Rebasing, "resume-rebase")')
        + "".join(
            agl_check(f"idle-{repo.name}", f'git::operation("{repo.name}")', "None::[Operation]")
            for repo in repos
        ),
        tmp_path,
        monkeypatch,
        capsys,
    )

    assert out.splitlines() == [git_rev(repo, env) for repo in repos] + ["ok"] * len(repos)
    assert [git_lines(repo, ["status", "--porcelain"], env) for repo in repos] == [[]] * 4


_HISTORY_WORKFLOW = """
git::init(branch = Some("main"))
print [git::is-repo(), git::root() == std/path::absolute("."), git::operation() is None]
fs::write("a.txt", "one\\n")
git::add(["a.txt"])
let first = git::commit("first")
print [git::is-clean(), git::resolve("HEAD") == first, git::resolve?("nope") is None]

git::branch::create("topic")
print [git::branch::exists("topic"), git::branch::current() == Some("main")]
git::checkout("topic")
git::move("a.txt", "b.txt")
fs::write("b.txt", "one\\ntwo\\n")
print git::diff-stat().map(.added)
print git::status().entries.map(.path)
print(git::patch().contains("+two"))
let second = git::commit("second", all = true)
print git::files()
print git::log().map(.subject)
print git::show().subject
print(git::read-file("a.txt", first) == "one\\n")
print [git::merge-base("main", "topic") == Some(first), git::is-ancestor("main", "topic")]
print git::branch::compare("topic", "main")

fs::write("c.txt", "new\\n")
print [git::is-clean(), git::is-clean(untracked = false)]
git::add(["c.txt"])
git::reset-files(["c.txt"])
print git::status().entries.map(.state)
git::clean()
fs::write("b.txt", "lost\\n")
git::checkout-files(["b.txt"])
git::remove(["b.txt"])
print git::diff(CommitToIndex()).map(.change)
git::reset(mode = Hard)
print [git::is-clean(), fs::exists("c.txt")]

git::tag::create("v1")
print git::tag::list().map(.name)
git::tag::delete("v1")
git::branch::rename("topic", "done")
print git::branch::list().map(.name)

fs::write("b.txt", "stashed\\n")
print git::stash::push().map(.name)
print git::stash::list().map(.name)
print git::stash::apply()
git::reset(mode = Hard)
print git::stash::pop()
print git::stash::push().is-some()
git::stash::drop()
git::stash::clear()
print git::stash::list().size()

git::checkout("main")
print(git::merge("done") == FastForwarded(second))
git::branch::delete("done")
print(git::revert(["HEAD"]) is Completed)
print(git::read-file("a.txt") == "one\\n")
print(git::cherry-pick([second]) is Completed)
print git::rebase("HEAD~1")

git::config::set("my.key", "value")
print [git::config::get("my.key"), git::config::get?("my.other").unwrap-or("unset")]
git::config::unset("my.key")
print git::config::get?("my.key")
"""


def test_a_local_history_is_managed_in_the_working_directory_by_default(
    tmp_path: Path,
    env: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    imports = ("std/fs", "std/path")

    out = run_git_program(_HISTORY_WORKFLOW, tmp_path, monkeypatch, capsys, imports=imports)

    assert out.splitlines() == [
        "[true, true, true]",
        "[true, true, true]",
        "[true, true]",
        "[Option::Some(value = 1)]",
        '["b.txt"]',
        "true",
        '["b.txt"]',
        '["second", "first"]',
        "second",
        "true",
        "[true, true]",
        "Divergence(ahead = 1, behind = 0)",
        "[false, true]",
        "[EntryState::Untracked]",
        "[Change::Deleted]",
        "[true, false]",
        '["v1"]',
        '["done", "main"]',
        'Option::Some(value = "stash@{0}")',
        '["stash@{0}"]',
        "ApplyResult::Applied",
        "ApplyResult::Applied",
        "true",
        "0",
        "true",
        "true",
        "true",
        "true",
        "Outcome::UpToDate",
        '["value", "unset"]',
        "Option::None",
    ]


_COLLABORATION_WORKFLOW = """
print git::branch::upstream("main")
print git::branch::list(true).map(.name)
fs::write("a.txt", "one\\n")
git::add(["a.txt"])
let mine = git::commit("mine")
git::push()
git::fetch()
print git::branch::compare("main", "origin/main")
git::branch::unset-upstream("main")
print git::branch::upstream("main")
git::branch::set-upstream("main", "origin/main")
git::reset("HEAD~1", Hard)
print(git::pull() == FastForwarded(mine))

git::remote::add("copy", "../unused.git")
git::remote::set-url("copy", "../repo-origin.git")
git::remote::rename("copy", "mirror")
print git::remote::list().map(.name)
print git::remote::list().map(.fetch-url).contains("../repo-origin.git")
git::remote::remove("mirror")
print git::remote::list().map(.name)

git::worktree::add("../linked", new-branch = Some("side"))
git::worktree::lock("../linked")
print git::worktree::list().map(.locked)
git::worktree::unlock("../linked")
git::worktree::move("../linked", "../moved")
print git::worktree::list().map(.branch)
git::worktree::remove("../moved")
git::worktree::prune()
print git::worktree::list().size()

git::checkout("side")
fs::write("a.txt", "theirs\\n")
let theirs = git::commit("theirs", all = true)
git::checkout("main")
fs::write("a.txt", "ours\\n")
let ours = git::commit("ours", all = true)
print git::merge("side")
print git::operation()
git::abort(Merging)
print [git::operation() is None, git::resolve("HEAD") == ours]
print git::merge("side")
fs::write("a.txt", "both\\n")
git::add(["a.txt"])
print(git::resume(Merging) is Completed)
print(git::show().parents == [ours, theirs])
"""


def test_a_clone_is_managed_in_the_working_directory_by_default(
    tmp_path: Path,
    env: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _, clone = clone_bare_remote(init_repo(tmp_path / "source", env), tmp_path, env)

    out = run_git_program(_COLLABORATION_WORKFLOW, clone, monkeypatch, capsys, imports=("std/fs",))

    assert out.splitlines() == [
        'Option::Some(value = "origin/main")',
        '["origin/main"]',
        "Divergence(ahead = 0, behind = 0)",
        "Option::None",
        "true",
        '["mirror", "origin"]',
        "true",
        '["origin"]',
        '[Option::None, Option::Some(value = "")]',
        '[Option::Some(value = "main"), Option::Some(value = "side")]',
        "1",
        'Conflicted(paths = ["a.txt"])',
        "Option::Some(value = Operation::Merging)",
        "[true, true]",
        'Conflicted(paths = ["a.txt"])',
        "true",
        "true",
    ]
