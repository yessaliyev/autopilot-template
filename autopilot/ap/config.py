"""Конфиг проекта: autopilot.toml в корне репозитория (настройки + дорожная карта)."""
from __future__ import annotations

import copy
import dataclasses
import re
import tomllib
from pathlib import Path

DEFAULTS: dict = {
    "project": {
        "name": "",
        "main_branch": "main",
        "spec": "docs/spec.md",
        "norms": "docs/autopilot/norms.md",
        "plans_dir": "docs/plans",
        "review_exceptions": "docs/review-exceptions.md",
        "open_questions": "docs/open-questions.md",
        "state_dir": ".autopilot",
        "worktree": "",          # каталог дорожки плана; пусто — ../<имя корня>-plan
    },
    "git": {"remote": "origin", "push": False},
    "ci": {
        "mode": "local",         # local | github | none
        "local_command": "make verify",
        "workflows": [],         # github: обязательные workflow (имена); пусто — все прогоны на SHA после затишья
        "settle_sec": 90,        # github: столько ждать поздних и одноимённых прогонов после первого замеченного
        "timeout_min": 45,
        "start_timeout_min": 10,
        "red_in_row": 3,
    },
    "claude": {
        "bin": "claude",
        "model": "claude-opus-5-5",
        "effort": {"plan": "xhigh", "fix-plan": "high", "task": "xhigh", "fix": "xhigh", "fix-ci": "xhigh"},
        "timeout_min": {"task": 180, "fix": 120, "fix-ci": 120, "default": 60},
        "config_dir": "",        # пусто — аккаунт обычной команды claude (~/.claude)
    },
    "codex": {
        "bin": "codex",
        "model": "gpt-6.1-sol",
        "effort": "high",
        "timeout_min": 60,
    },
    "review": {
        "plan": True,            # Codex ревьюит план до первой задачи
        "kinds": ["review"],     # ревью границы плана: шаблоны steps/<kind>.md
        "max_rounds": 3,
        "max_repeats": 2,
    },
    "limits": {
        "fails_in_row": 3,
        "sessions_per_step": 4,
        "sessions_per_task": 3,
        "no_progress": 2,
        "limit_wait_min": 15,
        "limit_wait_max_h": 24,
        "plan_max_tasks": 15,
        "plan_max_kb": 60,
    },
    "notify": {"command": ""},  # команда уведомления: <cmd> "<заголовок>" "<текст>"; пусто — macOS
}


class ConfigError(Exception):
    pass


@dataclasses.dataclass
class Plan:
    id: str
    title: str
    milestone: str
    goal: str = ""
    criteria: list = dataclasses.field(default_factory=list)
    spec: str = ""


@dataclasses.dataclass
class Milestone:
    id: str
    title: str
    interactive: bool
    plans: list


def _merge(base: dict, over: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in over.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


class Config:
    def __init__(self, root: Path, data: dict):
        self.root = root
        self.raw = data
        cfg = _merge(DEFAULTS, {k: v for k, v in data.items() if k != "milestones"})
        self.project, self.git, self.ci = cfg["project"], cfg["git"], cfg["ci"]
        self.claude, self.codex, self.review = cfg["claude"], cfg["codex"], cfg["review"]
        self.limits, self.notify = cfg["limits"], cfg["notify"]
        self.milestones = self._milestones(data.get("milestones") or [])
        if self.ci["mode"] not in ("local", "github", "none"):
            raise ConfigError(f"ci.mode: local | github | none, а не {self.ci['mode']!r}")
        if self.ci["mode"] == "github" and not self.git["push"]:
            raise ConfigError("ci.mode = github требует git.push = true")
        if "workflow" in self.ci:
            raise ConfigError("ci.workflow устарел: укажите ci.workflows = [\"<имя workflow из поля name:>\"] — "
                              "драйвер ждёт успешный прогон каждого из них на SHA ветки плана")
        if not isinstance(self.ci["workflows"], list):
            raise ConfigError("ci.workflows — список имён workflow")
        kinds = self.review["kinds"]
        if not isinstance(kinds, list) or not kinds:
            raise ConfigError("review.kinds — непустой список видов ревью, например [\"review\"]")
        if len(set(kinds)) != len(kinds):
            raise ConfigError(f"review.kinds: повторы в {kinds}")
        for k in kinds:
            if k == "plan" or not re.fullmatch(r"[a-z][a-z0-9-]*", str(k)) or k.startswith(("fix", "review-plan")):
                raise ConfigError(f"review.kinds: недопустимый вид {k!r} (plan зарезервирован; латиница, цифры, «-»)")

    @staticmethod
    def _milestones(items: list) -> list:
        seen, out = set(), []
        for m in items:
            if not m.get("id"):
                raise ConfigError("у milestone нет id")
            plans = []
            for p in m.get("plans") or []:
                pid = p.get("id")
                if not pid or pid in seen:
                    raise ConfigError(f"план без id или повтор id: {pid!r}")
                seen.add(pid)
                plans.append(Plan(pid, p.get("title", pid), m["id"], p.get("goal", ""), list(p.get("criteria") or []),
                                  p.get("spec", "")))
            if m["id"] in seen:
                raise ConfigError(f"повтор id: {m['id']!r}")
            seen.add(m["id"])
            out.append(Milestone(m["id"], m.get("title", m["id"]), bool(m.get("interactive")), plans))
        return out

    # --- пути -------------------------------------------------------------------------------------
    @property
    def main(self) -> str:
        return self.project["main_branch"]

    @property
    def state(self) -> Path:
        return self.root / self.project["state_dir"]

    @property
    def worktree(self) -> Path:
        wt = self.project["worktree"]
        return (self.root / wt).resolve() if wt else self.root.parent / f"{self.root.name}-plan"

    def plan_file(self, plan: str) -> str:
        return f"{self.project['plans_dir']}/{plan}.md"

    def plan(self, plan_id: str) -> Plan:
        for m in self.milestones:
            for p in m.plans:
                if p.id == plan_id:
                    return p
        raise ConfigError(f"плана {plan_id} нет в autopilot.toml")

    def claude_effort(self, role: str) -> str:
        return self.claude["effort"].get(role, "high")

    def claude_timeout(self, role: str) -> int:
        t = self.claude["timeout_min"]
        return int(t.get(role, t.get("default", 60))) * 60


def load(root: Path) -> Config:
    path = root / "autopilot.toml"
    if not path.exists():
        raise ConfigError(f"нет {path}: скопируйте autopilot/autopilot.example.toml")
    with open(path, "rb") as fh:
        return Config(root, tomllib.load(fh))
