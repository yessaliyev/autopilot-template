"""Git: команды, ключи в сообщениях коммитов, worktree дорожки плана, уборка после прерванных сессий."""
from __future__ import annotations

import datetime
import os
import re
import subprocess
from pathlib import Path


class GitError(Exception):
    pass


def _env() -> dict:
    env = dict(os.environ)
    env.update({"GIT_PAGER": "cat", "GIT_TERMINAL_PROMPT": "0", "GIT_EDITOR": "true"})
    return env


NETWORK = {"fetch", "push", "ls-remote", "pull"}
NETWORK_TIMEOUT = int(os.environ.get("AUTOPILOT_GIT_TIMEOUT_SEC", "600"))


def git(cwd, *args, check: bool = True, input: str | None = None) -> str:
    timeout = NETWORK_TIMEOUT if args and args[0] in NETWORK else None   # зависший remote не вешает драйвер
    try:
        p = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, input=input, env=_env(),
                           timeout=timeout)
    except subprocess.TimeoutExpired:
        raise GitError(f"git {' '.join(args)}: нет ответа за {timeout} с")
    if check and p.returncode != 0:
        raise GitError(f"git {' '.join(args)}: {(p.stderr or p.stdout).strip()[-500:]}")
    return p.stdout.strip()


def ok(cwd, *args) -> bool:
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, env=_env()).returncode == 0


def sha(cwd, ref: str = "HEAD") -> str | None:
    out = subprocess.run(["git", "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"], cwd=cwd,
                         capture_output=True, text=True, env=_env())
    return out.stdout.strip() or None


def blob(cwd, ref: str, path: str) -> str | None:
    out = subprocess.run(["git", "rev-parse", "--verify", "--quiet", f"{ref}:{path}"], cwd=cwd,
                         capture_output=True, text=True, env=_env())
    return out.stdout.strip() or None


def branch_exists(cwd, name: str) -> bool:
    return ok(cwd, "show-ref", "--verify", "--quiet", f"refs/heads/{name}")


def tag_exists(cwd, name: str) -> bool:
    return ok(cwd, "show-ref", "--verify", "--quiet", f"refs/tags/{name}")


def keys(cwd, rng: str, key: str) -> list[str]:
    """Значения строк «<key>: <значение>» в телах коммитов диапазона — в любом абзаце, не только в блоке трейлеров:
    Claude Code дописывает Co-Authored-By отдельным абзацем, и тогда git не считает «Fix: …» трейлером."""
    if not rng:
        return []
    out = git(cwd, "log", "--format=%B%x1e", rng, check=False)
    pat = re.compile(rf"^\s*{re.escape(key)}:\s*(\S+)\s*$", re.M | re.I)
    vals = []
    for msg in out.split("\x1e"):
        body = msg.strip().split("\n", 1)[1] if "\n" in msg.strip() else ""
        vals += pat.findall(body)
    return vals


def dirty(cwd, paths: tuple = ()) -> bool:
    return bool(git(cwd, "status", "--porcelain", "--", *paths, check=False))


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


def merge_head(cwd) -> str | None:
    gd = Path(git(cwd, "rev-parse", "--absolute-git-dir"))
    mh = gd / "MERGE_HEAD"
    return mh.read_text().strip() if mh.exists() else None


def tidy(cwd, label: str) -> str:
    """Подготовка дерева: прерванные операции — abort, грязное дерево — в stash. Возвращает, что сделано."""
    done = []
    for op in in_progress(cwd):
        git(cwd, op, "--abort", check=False)
        done.append(f"{op} --abort")
    if dirty(cwd):
        stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
        git(cwd, "stash", "push", "-u", "-m", f"autopilot leftovers {label} {stamp}")
        done.append("stash")
    return ", ".join(done)


class NotOurWorktree(Exception):
    pass


def common_dir(cwd) -> Path:
    return Path(git(cwd, "rev-parse", "--path-format=absolute", "--git-common-dir")).resolve()


def check_worktree(root: Path, wt: Path) -> None:
    """wt — зарегистрированный worktree того же репозитория и не основной каталог; иначе NotOurWorktree."""
    wt = wt.resolve()
    if wt == root.resolve():
        raise NotOurWorktree(f"worktree плана совпадает с основным каталогом {root}")
    if not wt.exists():
        return
    if not (wt / ".git").exists():
        raise NotOurWorktree(f"{wt} существует и не является worktree этого репозитория")
    try:
        same = common_dir(wt) == common_dir(root)
    except GitError:
        same = False
    listed = {Path(line.split(" ", 1)[1]).resolve()
              for line in git(root, "worktree", "list", "--porcelain").splitlines() if line.startswith("worktree ")}
    if not same or wt not in listed:
        raise NotOurWorktree(f"{wt} — чужой git-каталог, а не worktree этого репозитория")


def ensure_worktree(root: Path, wt: Path, branch: str, base: str) -> None:
    """Worktree дорожки на ветке branch; ветки нет — создать от base. Чужой каталог не трогает."""
    check_worktree(root, wt)
    if not wt.exists():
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


def has_remote(cwd, remote: str) -> bool:
    return ok(cwd, "remote", "get-url", remote)


def changed(cwd, rng: str, paths: tuple) -> list[str]:
    out = git(cwd, "diff", "--name-only", rng, "--", *paths, check=False)
    return [x for x in out.splitlines() if x]
