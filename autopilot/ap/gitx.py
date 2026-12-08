"""Git: команды, трейлеры, worktree дорожки плана, уборка после прерванных сессий."""
from __future__ import annotations

import datetime
import subprocess
from pathlib import Path


class GitError(Exception):
    pass


def git(cwd, *args, check: bool = True, input: str | None = None) -> str:
    p = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, input=input,
                       env=_env())
    if check and p.returncode != 0:
        raise GitError(f"git {' '.join(args)}: {(p.stderr or p.stdout).strip()[-500:]}")
    return p.stdout.strip()


def ok(cwd, *args) -> bool:
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, env=_env()).returncode == 0


def _env() -> dict:
    import os
    env = dict(os.environ)
    env.update({"GIT_PAGER": "cat", "GIT_TERMINAL_PROMPT": "0", "GIT_EDITOR": "true"})
    return env


def sha(cwd, ref: str = "HEAD") -> str | None:
    out = subprocess.run(["git", "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"], cwd=cwd,
                         capture_output=True, text=True, env=_env())
    return out.stdout.strip() or None


def branch_exists(cwd, name: str) -> bool:
    return ok(cwd, "show-ref", "--verify", "--quiet", f"refs/heads/{name}")


def tag_exists(cwd, name: str) -> bool:
    return ok(cwd, "show-ref", "--verify", "--quiet", f"refs/tags/{name}")


def trailers(cwd, rng: str, key: str) -> list[str]:
    """Значения трейлера key во всех коммитах диапазона (ветки, SHA или a..b)."""
    if not rng:
        return []
    out = git(cwd, "log", "--format=%(trailers:key=" + key + ",valueonly,separator=%x1f)%x1e", rng, check=False)
    vals = []
    for rec in out.split("\x1e"):
        for v in rec.split("\x1f"):
            v = v.strip()
            if v:
                vals.append(v)
    return vals


def dirty(cwd) -> bool:
    return bool(git(cwd, "status", "--porcelain", check=False))


def in_progress(cwd) -> list[str]:
    gd = Path(git(cwd, "rev-parse", "--absolute-git-dir"))
    found = []
    if (gd / "MERGE_HEAD").exists():
        found.append("merge")
    if (gd / "rebase-merge").exists() or (gd / "rebase-apply").exists():
        found.append("rebase")
    if (gd / "CHERRY_PICK_HEAD").exists():
        found.append("cherry-pick")
    return found


def tidy(cwd, label: str) -> str:
    """Подготовка дерева перед шагом: прерванные операции — abort, грязное дерево — в stash. Возвращает что сделано."""
    done = []
    for op in in_progress(cwd):
        git(cwd, op, "--abort", check=False)
        done.append(f"{op} --abort")
    if dirty(cwd):
        stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
        git(cwd, "stash", "push", "-u", "-m", f"autopilot leftovers {label} {stamp}")
        done.append("stash")
    return ", ".join(done)


def ensure_worktree(root: Path, wt: Path, branch: str, base: str) -> None:
    """Worktree дорожки на ветке branch; ветки нет — создать от base."""
    if not (wt / ".git").exists():
        git(root, "worktree", "prune")
        if branch_exists(root, branch):
            git(root, "worktree", "add", str(wt), branch)
        else:
            git(root, "worktree", "add", "-b", branch, str(wt), base)
        return
    cur = git(wt, "rev-parse", "--abbrev-ref", "HEAD", check=False)
    if cur != branch:
        tidy(wt, f"switch-{branch}")
        if branch_exists(root, branch):
            git(wt, "checkout", branch)
        else:
            git(wt, "checkout", "-b", branch, base)


def is_ancestor(cwd, a: str, b: str) -> bool:
    return ok(cwd, "merge-base", "--is-ancestor", a, b)


def commits(cwd, rng: str) -> list[str]:
    out = git(cwd, "rev-list", rng, check=False)
    return out.split() if out else []


def has_remote(cwd, remote: str) -> bool:
    return ok(cwd, "remote", "get-url", remote)
