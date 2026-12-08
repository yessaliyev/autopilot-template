"""Агенты: Claude пишет (claude -p), Codex ревьюит (codex exec, только чтение). Разбор ответа ревью."""
from __future__ import annotations

import contextlib
import dataclasses
import datetime
import json
import os
import re
import shlex
from pathlib import Path

from . import proc

LIMIT_RE = re.compile(r"usage limit|rate limit|limit reached|hit your limit|overloaded|quota|"
                      r"(^|[^0-9])(429|529)([^0-9]|$)", re.I)

SESSION_ENV = {
    "CLAUDE_CODE_DISABLE_BACKGROUND_TASKS": "1",   # фоновые задачи в -p обрываются на end_turn
    "BASH_DEFAULT_TIMEOUT_MS": "600000",
    "BASH_MAX_TIMEOUT_MS": "3900000",               # make verify может идти долго
    "GIT_PAGER": "cat",
}

# Сессиям нельзя: пушить, звать gh, спрашивать человека, править автопилот и дорожную карту.
DENY = ["Bash(git push:*)", "Bash(gh:*)", "AskUserQuestion",
        "Edit(autopilot/**)", "Write(autopilot/**)", "Edit(autopilot.toml)", "Write(autopilot.toml)",
        "Edit(docs/autopilot/steps/**)", "Write(docs/autopilot/steps/**)"]


@dataclasses.dataclass
class Session:
    outcome: str            # ok | fail | limit
    text: str = ""
    log: str = ""
    reason: str = ""
    cost: float = 0.0
    seconds: float = 0.0


def session_env(root: Path, state: Path, role: str, plan: str, task: str, config_dir: str) -> dict:
    env = {**os.environ, **SESSION_ENV, "AUTOPILOT": "1", "AUTOPILOT_STEP": role, "AUTOPILOT_PLAN": plan or "-",
           "AUTOPILOT_TASK": task or "", "AUTOPILOT_STATE_DIR": str(state), "AUTOPILOT_ROOT": str(root)}
    env.pop("CLAUDECODE", None)              # иначе вложенный claude -p не стартует
    explicit = config_dir or os.environ.get("AUTOPILOT_CLAUDE_CONFIG_DIR", "")
    if explicit:
        env["CLAUDE_CONFIG_DIR"] = os.path.expanduser(explicit)
    else:
        env.pop("CLAUDE_CONFIG_DIR", None)   # аккаунт обычной команды claude
    return env


def run_claude(cfg, role: str, cwd: Path, prompt: str, *, plan: str = "", task: str = "") -> Session:
    """Свежая сессия claude -p: промпт на stdin, stream-json — в .autopilot/log/, итог — строка type=result."""
    c = cfg.claude
    hook = cfg.root / "autopilot" / "hooks" / "bash-stdin.sh"
    settings = {"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command",
                                                                         "command": shlex.quote(str(hook))}]}]}}
    cmd = [c["bin"], "-p", "--model", c["model"], "--effort", cfg.claude_effort(role),
           "--output-format", "stream-json", "--verbose", "--no-session-persistence",
           "--permission-mode", "bypassPermissions", "--settings", json.dumps(settings),
           "--disallowedTools", *DENY]
    logs = cfg.state / "log"
    logs.mkdir(parents=True, exist_ok=True)
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    log = logs / f"{stamp}-{plan or '-'}-{role}{'-' + task if task else ''}.jsonl"
    timeout = cfg.claude_timeout(role)
    start = datetime.datetime.now()
    rc, timed = proc.run_group(cmd, cwd, prompt, log, log.with_suffix(".err"), timeout,
                               session_env(cfg.root, cfg.state, role, plan, task, c.get("config_dir", "")), cfg.state)
    seconds = (datetime.datetime.now() - start).total_seconds()
    err = log.with_suffix(".err").read_text(encoding="utf-8", errors="replace")
    result = None
    for line in reversed(log.read_text(encoding="utf-8", errors="replace").splitlines()):
        with contextlib.suppress(json.JSONDecodeError):
            rec = json.loads(line)
            if isinstance(rec, dict) and rec.get("type") == "result":
                result = rec
                break
    tail = "\n".join(err.strip().splitlines()[-20:])
    if timed:
        return Session("fail", log=str(log), reason=f"таймаут {timeout // 60} мин", seconds=seconds)
    if result is None:
        outcome = "limit" if LIMIT_RE.search(tail) else "fail"
        return Session(outcome, log=str(log), reason=f"нет строки result (код {rc}): {tail[-300:]}", seconds=seconds)
    text = str(result.get("result") or "")
    cost = float(result.get("total_cost_usd") or 0)
    if result.get("is_error"):
        outcome = "limit" if LIMIT_RE.search(text) or LIMIT_RE.search(tail) else "fail"
        return Session(outcome, text, str(log), f"is_error: {text[:300]}", cost, seconds)
    return Session("ok", text, str(log), "", cost, seconds)


def run_codex(cfg, role: str, cwd: Path, prompt: str, out: Path, images=(), plan: str = "") -> Session:
    """codex exec только на чтение; ответ — файл out. Пустой ответ — сбой, причина — в out.err."""
    c = cfg.codex
    out.parent.mkdir(parents=True, exist_ok=True)
    out.unlink(missing_ok=True)
    attach = [a for img in images for a in ("-i", str(img))]
    cmd = [c["bin"], "exec", "-s", "read-only", "-m", c["model"], "-c", f'model_reasoning_effort="{c["effort"]}"',
           "--skip-git-repo-check", *attach, "-o", str(out), "-"]
    env = {**os.environ, "GIT_PAGER": "cat", "AUTOPILOT": "1", "AUTOPILOT_STEP": role, "AUTOPILOT_PLAN": plan or "-",
           "AUTOPILOT_STATE_DIR": str(cfg.state), "AUTOPILOT_ROOT": str(cfg.root)}
    timeout = int(c["timeout_min"]) * 60
    start = datetime.datetime.now()
    rc, timed = proc.run_group(cmd, cwd, prompt, out.with_suffix(".stdout"), out.with_suffix(".err"), timeout, env,
                               cfg.state)
    seconds = (datetime.datetime.now() - start).total_seconds()
    err = out.with_suffix(".err").read_text(encoding="utf-8", errors="replace")
    text = out.read_text(encoding="utf-8") if out.exists() else ""
    if timed:
        return Session("fail", log=str(out), reason=f"codex: таймаут {timeout // 60} мин", seconds=seconds)
    if rc != 0 or not text.strip():
        lines = [x for x in err.splitlines() if x.startswith("ERROR")] or err.splitlines()[-3:]
        outcome = "limit" if LIMIT_RE.search(err) else "fail"
        return Session(outcome, log=str(out), reason=f"codex exec: код {rc}: {' '.join(lines)[-300:]}",
                       seconds=seconds)
    return Session("ok", text, str(out), seconds=seconds)


# --- ответ ревью ----------------------------------------------------------------------------------
BLOCKER_RE = re.compile(r"^\s*\**BLOCKER\s+([^\s:\[]+)\s*(?:\[repeat\]\s*)?:", re.M | re.I)


def verdict(text: str) -> str | None:
    """passed | blockers; None — ответ невалиден (повторить ревью). Вердикт обязан согласоваться со списком блокеров:
    passed — ни одной строки BLOCKER; blockers — хотя бы одна строка BLOCKER с id, id не повторяются.
    Без строки VERDICT — blockers, если есть строки BLOCKER."""
    ids = blockers(text)
    if len(set(ids)) != len(ids):
        return None
    found = None
    for line in text.splitlines():
        s = line.strip().strip("*`").strip()
        if s.upper().startswith("VERDICT:"):
            found = s.partition(":")[2].strip().strip("*`").lower()
            break
    if found is None:
        return "blockers" if ids else None
    if found == "passed":
        return None if ids else "passed"
    if found == "blockers":
        return "blockers" if ids else None
    return None


def blockers(text: str) -> list[str]:
    return BLOCKER_RE.findall(text)


def repeats(text: str) -> int:
    """Блокеры, которые ревьюер повторил с пометкой [repeat]: прошлая починка их не сняла."""
    return sum(1 for line in text.splitlines() if BLOCKER_RE.match(line) and "[repeat]" in line.lower())


def owner_line(text: str) -> str | None:
    """Последняя непустая строка «OWNER: …» — сессии нужен владелец."""
    lines = [x.strip() for x in text.strip().splitlines() if x.strip()]
    if lines and lines[-1].upper().startswith("OWNER:"):
        return lines[-1].partition(":")[2].strip()
    return None
