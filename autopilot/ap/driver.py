"""Драйвер: состояние → следующий шаг → исполнение → проверка. Маршрут — код, модель делает один шаг.

Цикл плана P (ветка plan/P в соседнем worktree):
  start → plan (Claude) → review-plan (Codex) ⇄ fix-plan (Claude)
  → task* (Claude, по зависимостям) → ci ⇄ fix-ci
  → review (Codex, виды из review.kinds) ⇄ fix (Claude) → ci → sync → merge (Plan-Done: P) → … → tag <M>-done
"""
from __future__ import annotations

import concurrent.futures
import dataclasses
import datetime
import json
import os

import string
import subprocess
import time
from pathlib import Path

from . import agents, gitx, plan as planmod, proc
from .config import Config
from .ledger import Ledger

OWNER, ERROR, DONE, ONE_STEP = 10, 1, 0, 11
SESSION_STEPS = ("plan", "fix-plan", "task", "fix", "fix-ci")


class Blocked(Exception):
    """Нужен владелец: причина и что сделать."""

    def __init__(self, reason: str, need: str, kind: str = "blocked"):
        super().__init__(reason)
        self.reason, self.need, self.kind = reason, need, kind


class Stop(Exception):
    pass


@dataclasses.dataclass
class State:
    step: str                # start | plan | review-plan | fix-plan | task | ci | fix-ci | review | fix | sync | merge
                             # | tag | owner | blocked | stop | done
    plan: str = ""
    task: str = ""
    milestone: str = ""
    stages: tuple = ()
    reason: str = ""
    need: str = ""
    kind: str = ""

    def label(self) -> str:
        parts = [self.step, self.plan or self.milestone, self.task, ",".join(self.stages)]
        return " ".join(p for p in parts if p)


class Driver:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.root = cfg.root
        self.state = cfg.state
        self.state.mkdir(parents=True, exist_ok=True)
        self.ledger = Ledger(self.state)
        self.wt = cfg.worktree
        self.main = cfg.main
        self.push = bool(cfg.git["push"]) and gitx.has_remote(self.root, cfg.git["remote"])
        self.remote = cfg.git["remote"]

    # --- служебное -------------------------------------------------------------------------------
    def log(self, msg: str) -> None:
        line = f"{datetime.datetime.now():%Y-%m-%d %H:%M:%S} {msg}"
        print(line, flush=True)
        with open(self.state / "autopilot.log", "a", encoding="utf-8") as fh:
            fh.write(line + "\n")

    def history(self, plan: str, step: str, outcome: str, seconds: float = 0) -> None:
        with open(self.state / "history.tsv", "a", encoding="utf-8") as fh:
            fh.write(f"{datetime.datetime.now():%Y-%m-%d %H:%M:%S}\t{plan or '-'}\t{step}\t{outcome}\t{int(seconds)}\n")

    def counters(self) -> dict:
        path = self.state / "counters.json"
        try:
            return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        except json.JSONDecodeError:
            return {}

    def save_counters(self, data: dict) -> None:
        proc.write_atomic(self.state / "counters.json", json.dumps(data, ensure_ascii=False, indent=1))

    def bump(self, key: str, by: int = 1) -> int:
        c = self.counters()
        c.setdefault("n", {})[key] = c.get("n", {}).get(key, 0) + by
        self.save_counters(c)
        return c["n"][key]

    def notify(self, title: str, text: str) -> None:
        proc.notify(self.cfg.notify.get("command", ""), title, text)

    def render(self, step: str, **values) -> str:
        """Шаблон шага: docs/autopilot/steps/<step>.md проекта, иначе autopilot/steps/<step>.md."""
        for base in (self.root / "docs" / "autopilot" / "steps", self.root / "autopilot" / "steps"):
            path = base / f"{step}.md"
            if path.exists():
                text = path.read_text(encoding="utf-8")
                break
        else:
            raise Blocked(f"нет шаблона шага {step}.md", "добавьте autopilot/steps/<шаг>.md")
        norms = self.root / self.cfg.project["norms"]
        common = {"norms": norms.read_text(encoding="utf-8") if norms.exists() else "(норм проекта нет)",
                  "spec": self.cfg.project["spec"], "main": self.main,
                  "open_questions": self.cfg.project["open_questions"]}
        return string.Template(text).safe_substitute({k: "" if v is None else str(v)
                                                      for k, v in {**common, **values}.items()})

    def answers(self, plan: str) -> str:
        path = self.state / "answers" / f"{plan}.md"
        if path.exists() and path.read_text(encoding="utf-8").strip():
            return "## Ответы владельца (обязательны к исполнению)\n" + path.read_text(encoding="utf-8").strip()
        return ""

    def archive_answers(self, plan: str) -> None:
        path = self.state / "answers" / f"{plan}.md"
        if path.exists():
            arch = self.state / "answers" / "archive"
            arch.mkdir(parents=True, exist_ok=True)
            path.rename(arch / f"{plan}-{datetime.datetime.now():%Y%m%d-%H%M%S}.md")

    # --- git-факты -------------------------------------------------------------------------------
    def branch(self, plan: str) -> str:
        return f"plan/{plan}"

    def done_plans(self) -> set:
        return set(gitx.trailers(self.root, self.main, "Plan-Done"))

    def plan_text(self, plan: str) -> str | None:
        p = subprocess.run(["git", "show", f"{self.branch(plan)}:{self.cfg.plan_file(plan)}"], cwd=self.root,
                           capture_output=True, text=True)
        return p.stdout if p.returncode == 0 else None

    def plan_errors(self, plan: str, text: str) -> list:
        lim = self.cfg.limits
        return planmod.check(plan, text, lim["plan_max_tasks"], lim["plan_max_kb"])

    def done_tasks(self, plan: str) -> set:
        return set(gitx.trailers(self.root, f"{self.main}..{self.branch(plan)}", "Task"))

    def head(self, plan: str) -> str | None:
        return gitx.sha(self.root, self.branch(plan))

    # --- ревью: состояние вида ------------------------------------------------------------------
    def stage_status(self, plan: str, stage: str) -> tuple[str, int, dict | None]:
        """review | fix | passed | stuck, номер последнего раунда, последняя запись ревью."""
        r = self.ledger.last("review", plan=plan, stage=stage)
        if not r:
            return "review", 0, None
        if r["verdict"] == "passed":
            return "passed", r["round"], r
        reopened = self.ledger.last("reopen", plan=plan, stage=stage, round=r["round"])
        rv = self.cfg.review
        if not reopened and (r["round"] >= rv["max_rounds"] + self._extra(plan, stage)
                             or self.repeat_streak(plan, stage) >= rv["max_repeats"]):
            return "stuck", r["round"], r
        if not self.ledger.last("fixed", plan=plan, stage=stage, round=r["round"]):
            return "fix", r["round"], r
        return "review", r["round"], r

    def repeat_streak(self, plan: str, stage: str) -> int:
        """Раунды подряд (с конца), где ревьюер повторил неснятый блокер [repeat]."""
        n = 0
        for r in reversed(self.ledger.all("review", plan=plan, stage=stage)):
            if not r.get("repeats"):
                break
            n += 1
        return n

    def _extra(self, plan: str, stage: str) -> int:
        return sum(int(x.get("extra", 0)) for x in self.ledger.all("reopen", plan=plan, stage=stage))

    def ci_red_in_row(self, plan: str) -> int:
        n = 0
        for rec in reversed(self.ledger.all("ci", plan=plan)):
            if rec.get("ok"):
                break
            n += 1
        return n

    # --- вычисление состояния -------------------------------------------------------------------
    def compute(self) -> State:
        if (self.state / "BLOCKED").exists():
            info = read_kv(self.state / "BLOCKED")
            return State("blocked", info.get("plan", ""), reason=info.get("reason", ""), need=info.get("need", ""))
        if (self.state / "STOP").exists():
            return State("stop", reason="файл STOP")
        done = self.done_plans()
        for m in self.cfg.milestones:
            if gitx.tag_exists(self.root, f"{m.id}-done"):
                continue
            if m.interactive:
                return State("owner", milestone=m.id, kind="interactive",
                             reason=f"{m.id} «{m.title}» — интерактивный milestone",
                             need=f"сделайте его вручную и поставьте тег: git tag -a {m.id}-done -m '{m.title}'")
            for p in m.plans:
                if p.id not in done:
                    return self.plan_state(p.id, m.id)
            return State("tag", milestone=m.id)
        return State("done")

    def plan_state(self, plan: str, milestone: str) -> State:
        S = lambda step, **kw: State(step, plan=plan, milestone=milestone, **kw)  # noqa: E731
        if not gitx.branch_exists(self.root, self.branch(plan)):
            return S("start")
        text = self.plan_text(plan)
        if text is None or self.plan_errors(plan, text):
            return S("plan")
        if self.cfg.review["plan"]:
            st, rnd, _ = self.stage_status(plan, "plan")
            if st == "stuck":
                return self.stuck(plan, milestone, "plan", rnd)
            if st == "fix":
                return S("fix-plan", stages=("plan",))
            if st == "review":
                return S("review-plan", stages=("plan",))
        p = planmod.parse(plan, text)
        done, parked = self.done_tasks(plan), self.ledger.parked(plan)
        for c in p.cards:
            if c.id not in done and c.id not in parked and all(d in done for d in c.depends):
                return S("task", task=c.id)
        left = [c.id for c in p.cards if c.id not in done]
        if left:
            return S("owner", kind="parked", reason=f"задачи в парковке: {', '.join(sorted(parked))}; "
                                                    f"не сделаны: {', '.join(left)}",
                     need=f"разберите ветки parked/<задача>, затем python3 autopilot/drive.py unpark {plan} <задача> "
                          f"--reason '…' и make resume")
        head = self.head(plan)
        ci = self.ledger.ci(head)
        if self.cfg.ci["mode"] != "none" and not ci:
            return S("ci")
        if ci and not ci.get("ok"):
            if self.ci_red_in_row(plan) >= self.cfg.ci["red_in_row"]:
                return S("owner", kind="verify_red", reason=f"CI красный {self.ci_red_in_row(plan)} раза подряд "
                                                            f"на plan/{plan}; лог: {ci.get('log', '')}",
                         need="почините интерактивно в worktree плана, закоммитьте, затем make resume")
            return S("fix-ci")
        need_fix, need_review = [], []
        for kind in self.cfg.review["kinds"]:
            st, rnd, _ = self.stage_status(plan, kind)
            if st == "stuck":
                return self.stuck(plan, milestone, kind, rnd)
            if st == "fix":
                need_fix.append(kind)
            elif st == "review":
                need_review.append(kind)
        if need_fix:
            return S("fix", stages=tuple(need_fix))
        if need_review:
            return S("review", stages=tuple(need_review))
        if not gitx.is_ancestor(self.root, self.main, self.branch(plan)):
            return S("sync")
        return S("merge")

    def stuck(self, plan: str, milestone: str, stage: str, rnd: int) -> State:
        return State("owner", plan=plan, milestone=milestone, kind="review_stuck",
                     reason=f"ревью «{stage}» плана {plan} не сошлось за {rnd} раунд(а); отчёт — "
                            f"{(self.ledger.last('review', plan=plan, stage=stage) or {}).get('file', '')}",
                     need=f"решение — в .autopilot/answers/{plan}.md (что делать с блокерами), затем "
                          f"python3 autopilot/drive.py reopen {plan} {stage} --reason '…' и make resume; "
                          f"неверную находку — python3 autopilot/drive.py reject {plan} <ID> --reason '…'")

    # --- цикл -------------------------------------------------------------------------------------
    def run(self, once: bool = False, max_steps: int = 500) -> int:
        proc.stop_recorded(self.state)
        for _ in range(max_steps):
            st = self.compute()
            if st.step == "done":
                self.log("Всё закрыто")
                self.notify("Автопилот", "все milestones закрыты")
                return DONE
            if st.step == "stop":
                self.log("STOP: остановка по просьбе владельца")
                return DONE
            if st.step == "blocked":
                self.log(f"BLOCKED: {st.reason} | {st.need}")
                return OWNER
            if st.step == "owner":
                self.block(Blocked(st.reason, st.need, st.kind), st)
                return OWNER
            self.log(f"шаг: {st.label()}")
            try:
                self.execute(st)
            except Blocked as b:
                self.block(b, st)
                return OWNER
            except gitx.GitError as e:
                self.block(Blocked(f"git: {e}", "разберитесь с деревом вручную, затем make resume"), st)
                return OWNER
            if once:
                return ONE_STEP
        self.log(f"достигнут предел шагов {max_steps}")
        return DONE

    def block(self, b: Blocked, st: State) -> None:
        text = (f"kind: {b.kind}\nplan: {st.plan or st.milestone}\nstep: {st.step}\nreason: {one_line(b.reason)}\n"
                f"need: {one_line(b.need)}\ntime: {datetime.datetime.now():%Y-%m-%d %H:%M:%S}\n")
        proc.write_atomic(self.state / "BLOCKED", text)
        self.ledger.add("blocked", plan=st.plan, step=st.step, reason=b.reason, need=b.need, what=b.kind)
        self.history(st.plan, st.step, "blocked")
        self.log(f"BLOCKED ({b.kind}): {b.reason} | {b.need}")
        self.notify("Автопилот ждёт владельца", f"{st.plan or st.milestone}: {b.reason}")

    def execute(self, st: State) -> None:
        fn = {"start": self.do_start, "plan": self.do_plan, "review-plan": self.do_review, "fix-plan": self.do_fix,
              "task": self.do_task, "ci": self.do_ci, "fix-ci": self.do_fix_ci, "review": self.do_review,
              "fix": self.do_fix, "sync": self.do_sync, "merge": self.do_merge, "tag": self.do_tag}[st.step]
        fn(st)

    # --- сессии Claude: бюджеты, лимиты, прогресс --------------------------------------------------
    def session(self, st: State, role: str, prompt: str, budget_key: str, budget: int) -> agents.Session | None:
        """Сессия Claude в worktree плана. None — сессия не дала результата (сбой, лимит, нет ответа)."""
        n = self.bump(f"session:{budget_key}")
        if n > budget:
            raise Blocked(f"{budget_key}: исчерпано {budget} сессий без принятого результата",
                          "посмотрите логи .autopilot/log/, ответ — в .autopilot/answers/<план>.md, затем make resume")
        tidied = gitx.tidy(self.wt, role)
        if tidied:
            self.log(f"подготовка worktree: {tidied}")
        before = self.checkpoint(st.plan)
        sess = agents.run_claude(self.cfg, role, self.wt, prompt, plan=st.plan, task=st.task)
        self.ledger.add("session", agent="claude", step=role, plan=st.plan, task=st.task, outcome=sess.outcome,
                        cost=sess.cost, seconds=round(sess.seconds), log=sess.log, reason=sess.reason)
        self.history(st.plan, role + (f" {st.task}" if st.task else ""), sess.outcome, sess.seconds)
        if sess.outcome == "limit":
            self.bump(f"session:{budget_key}", -1)
            self.wait_limit(sess.reason)
            return None
        self.reset_limit()
        if sess.outcome == "fail":
            fails = self.bump("fails_in_row")
            self.log(f"сбой сессии {role}: {sess.reason}")
            if fails >= self.cfg.limits["fails_in_row"]:
                raise Blocked(f"{fails} сбоя сессий подряд: {sess.reason}", f"лог: {sess.log}; затем make resume")
            time.sleep(retry_pause())
            return None
        c = self.counters()
        c.setdefault("n", {})["fails_in_row"] = 0
        self.save_counters(c)
        question = agents.owner_line(sess.text)
        if question:
            raise Blocked(f"вопрос сессии {role}: {question}",
                          f"ответ — в .autopilot/answers/{st.plan}.md, затем make resume", "owner_question")
        if self.checkpoint(st.plan) == before and role != "task":   # у задачи без коммита — парковка
            np = self.bump("no_progress")
            if np >= self.cfg.limits["no_progress"]:
                raise Blocked(f"{np} сессии подряд без прогресса ({role})", f"лог: {sess.log}; затем make resume")
        elif role != "task":
            c = self.counters()
            c["n"]["no_progress"] = 0
            self.save_counters(c)
        return sess

    def checkpoint(self, plan: str) -> str:
        return f"{self.head(plan) if plan else ''}|{len(self.ledger.all('reject'))}"

    def wait_limit(self, reason: str) -> None:
        c = self.counters()
        waited = c.get("limit_waited", 0)
        step = int(os.environ.get("AUTOPILOT_LIMIT_WAIT_SEC", self.cfg.limits["limit_wait_min"] * 60))
        if waited + step > self.cfg.limits["limit_wait_max_h"] * 3600:
            raise Blocked(f"usage limit дольше {self.cfg.limits['limit_wait_max_h']} ч: {reason}", "make resume")
        c["limit_waited"] = waited + step
        self.save_counters(c)
        proc.write_atomic(self.state / "LIMIT", f"{reason}\nждём {step} с\n")
        self.log(f"usage limit — ждём {step} с ({reason[:120]})")
        time.sleep(step)

    def reset_limit(self) -> None:
        (self.state / "LIMIT").unlink(missing_ok=True)
        c = self.counters()
        if c.pop("limit_waited", None) is not None:
            self.save_counters(c)

    def accepted(self, st: State, role: str) -> None:
        self.archive_answers(st.plan)
        self.history(st.plan, role + (f" {st.task}" if st.task else ""), "accepted")

    def clean_or_stash(self, what: str) -> bool:
        if gitx.dirty(self.wt):
            gitx.tidy(self.wt, what)
            self.log(f"{what}: сессия оставила незакоммиченные изменения — убраны в stash, попытка не принята")
            return False
        return True

    # --- шаги ------------------------------------------------------------------------------------
    def sync_main(self) -> None:
        """В режиме push: main = remote/main (только fast-forward)."""
        if not self.push:
            return
        gitx.git(self.root, "fetch", self.remote, "--prune")
        remote_main = f"{self.remote}/{self.main}"
        if gitx.sha(self.root, remote_main) and not gitx.is_ancestor(self.root, remote_main, self.main):
            cur = gitx.git(self.root, "rev-parse", "--abbrev-ref", "HEAD")
            if cur != self.main or gitx.dirty(self.root):
                raise Blocked("основной каталог не на чистом main", f"git checkout {self.main} и чистое дерево")
            if not gitx.ok(self.root, "merge", "--ff-only", remote_main):
                raise Blocked(f"{self.main} разошёлся с {remote_main}", "сведите ветки вручную")

    def do_start(self, st: State) -> None:
        self.sync_main()
        gitx.ensure_worktree(self.root, self.wt, self.branch(st.plan), self.main)
        self.ledger.add("start", plan=st.plan, sha=self.head(st.plan))
        self.history(st.plan, "start", "ok")

    def do_plan(self, st: State) -> None:
        gitx.ensure_worktree(self.root, self.wt, self.branch(st.plan), self.main)
        p = self.cfg.plan(st.plan)
        text = self.plan_text(st.plan)
        errors = self.plan_errors(st.plan, text) if text is not None else []
        prompt = self.render("plan", plan=st.plan, title=p.title, milestone=p.milestone, goal=p.goal,
                             criteria="\n".join(f"- {c}" for c in p.criteria) or "(не заданы)", spec_ref=p.spec,
                             plan_file=self.cfg.plan_file(st.plan),
                             errors="\n".join(f"- {e}" for e in errors) if errors else "",
                             answers=self.answers(st.plan), max_tasks=self.cfg.limits["plan_max_tasks"])
        sess = self.session(st, "plan", prompt, f"plan:{st.plan}", self.cfg.limits["sessions_per_step"])
        if not sess or not self.clean_or_stash("plan"):
            return
        text = self.plan_text(st.plan)
        if text is None:
            self.log("план не закоммичен в ветку плана")
            return
        errs = self.plan_errors(st.plan, text)
        if errs:
            self.log("план не прошёл проверку: " + "; ".join(errs))
            return
        self.accepted(st, "plan")

    def do_task(self, st: State) -> None:
        gitx.ensure_worktree(self.root, self.wt, self.branch(st.plan), self.main)
        c = self.counters()
        base = c.setdefault("task_base", {}).setdefault(st.task, gitx.sha(self.wt))
        self.save_counters(c)
        key = f"task:{st.task}"
        if c.get("n", {}).get(f"session:{key}", 0) >= self.cfg.limits["sessions_per_task"]:
            return self.park(st, base, "исчерпаны попытки")
        p = planmod.parse(st.plan, self.plan_text(st.plan))
        prompt = self.render("task", plan=st.plan, task=st.task, brief=planmod.brief(p, st.task),
                             verify=self.cfg.ci["local_command"], answers=self.answers(st.plan))
        sess = self.session(st, "task", prompt, key, self.cfg.limits["sessions_per_task"] + 1)
        if not sess or not self.clean_or_stash(st.task):
            return
        if st.task not in gitx.trailers(self.wt, f"{base}..HEAD", "Task"):
            self.log(f"{st.task}: нет коммита с трейлером «Task: {st.task}»")
            return
        c = self.counters()
        c.get("task_base", {}).pop(st.task, None)
        self.save_counters(c)
        self.accepted(st, "task")

    def park(self, st: State, base: str, why: str) -> None:
        head = gitx.sha(self.wt)
        gitx.tidy(self.wt, f"park-{st.task}")
        parked = f"parked/{st.task}"
        if head != base:
            gitx.git(self.root, "branch", "-f", parked, head)
            gitx.git(self.wt, "reset", "--hard", base)
        self.ledger.add("park", plan=st.plan, task=st.task, branch=parked if head != base else "", reason=why)
        c = self.counters()
        c.get("task_base", {}).pop(st.task, None)
        self.save_counters(c)
        self.history(st.plan, f"park {st.task}", why)
        self.log(f"{st.task} припаркована ({why}); независимые задачи продолжаются")

    def do_review(self, st: State) -> None:
        """Ревью Codex: все виды из st.stages на одном HEAD, параллельно."""
        gitx.ensure_worktree(self.root, self.wt, self.branch(st.plan), self.main)
        head = self.head(st.plan)
        with concurrent.futures.ThreadPoolExecutor(max_workers=len(st.stages)) as ex:
            list(ex.map(lambda stage: self.review_one(st, stage, head), st.stages))

    def review_one(self, st: State, stage: str, head: str) -> None:
        _, last_round, last = self.stage_status(st.plan, stage)
        rnd = last_round + 1
        base = last["sha"] if last else gitx.git(self.root, "merge-base", self.main, head)
        p = self.cfg.plan(st.plan)
        prefix = f"{st.plan}-{stage}-r{rnd}"
        previous = (Path(last["file"]).read_text(encoding="utf-8") if last and Path(last["file"]).exists()
                    else "(первый раунд)")
        decisions = "\n".join(f"- {r['id']}: {r['reason']}" for r in self.ledger.rejects(st.plan)) or "(нет)"
        template = "review-plan" if stage == "plan" else stage
        prompt = self.render(template, plan=st.plan, title=p.title, goal=p.goal, round=rnd, prefix=prefix,
                             range=f"{base}..{head}", base=base, head=head, previous=previous, decisions=decisions,
                             criteria="\n".join(f"- {c}" for c in p.criteria) or "(не заданы)", spec_ref=p.spec,
                             plan_file=self.cfg.plan_file(st.plan), answers=self.answers(st.plan))
        out = self.state / "reviews" / f"{prefix}-{head[:8]}.md"
        for attempt in (1, 2):
            sess = agents.run_codex(self.cfg, f"review-{stage}", self.wt, prompt, out, plan=st.plan)
            self.ledger.add("session", agent="codex", step=f"review-{stage}", plan=st.plan, outcome=sess.outcome,
                            seconds=round(sess.seconds), log=sess.log, reason=sess.reason)
            if sess.outcome == "limit":
                self.wait_limit(sess.reason)
                continue
            v = agents.verdict(sess.text) if sess.outcome == "ok" else None
            if v:
                ids = agents.blockers(sess.text)
                self.ledger.add("review", plan=st.plan, stage=stage, round=rnd, sha=head, base=base, verdict=v,
                                blockers=ids, repeats=agents.repeats(sess.text), file=str(out))
                self.history(st.plan, f"review-{stage} r{rnd}", f"{v} ({len(ids)})", sess.seconds)
                self.log(f"ревью {stage} r{rnd}: {v}, блокеров {len(ids)}")
                return
            self.log(f"ревью {stage}: нет валидного VERDICT ({sess.reason or 'формат'}), попытка {attempt}")
            time.sleep(retry_pause())
        fails = self.bump("fails_in_row")
        if fails >= self.cfg.limits["fails_in_row"]:
            raise Blocked(f"Codex не дал валидного ревью {stage} {fails} раз подряд",
                          f"проверьте codex login и {out}.err, затем make resume")

    def do_fix(self, st: State) -> None:
        gitx.ensure_worktree(self.root, self.wt, self.branch(st.plan), self.main)
        reports, ids, rnd = [], [], {}
        for stage in st.stages:
            _, r, rec = self.stage_status(st.plan, stage)
            rnd[stage] = r
            ids += rec.get("blockers", [])
            text = Path(rec["file"]).read_text(encoding="utf-8") if Path(rec["file"]).exists() else ""
            reports.append(f"### Ревью «{stage}», раунд {r}\n\n{text}")
        role = "fix-plan" if st.stages == ("plan",) else "fix"
        key = f"{role}:{st.plan}:" + ",".join(f"{s}{r}" for s, r in rnd.items())
        c = self.counters()
        base = c.setdefault("fix_base", {}).setdefault(key, gitx.sha(self.wt))
        self.save_counters(c)
        rejected = {r["id"] for r in self.ledger.rejects(st.plan)}
        prompt = self.render(role, plan=st.plan, report="\n\n".join(reports), ids=", ".join(ids) or "(нет)",
                             plan_file=self.cfg.plan_file(st.plan), verify=self.cfg.ci["local_command"],
                             answers=self.answers(st.plan))
        if ids and set(ids) <= rejected | set(gitx.trailers(self.wt, f"{base}..HEAD", "Fix")):
            sess = True   # прошлая сессия всё закрыла, но приёмку не дождалась
        else:
            sess = self.session(st, role, prompt, key, self.cfg.limits["sessions_per_step"])
        if not sess or not self.clean_or_stash(role):
            return
        fixed = set(gitx.trailers(self.wt, f"{base}..HEAD", "Fix"))
        rejected = {r["id"] for r in self.ledger.rejects(st.plan)}
        missing = [i for i in ids if i not in fixed and i not in rejected]
        if missing:
            self.log(f"{role}: без Fix и без отказа: {', '.join(missing)}")
            return
        if not ids and gitx.sha(self.wt) == base:
            self.log(f"{role}: в отчёте нет строк BLOCKER и нет коммитов — считаем раунд закрытым")
        for stage, r in rnd.items():
            self.ledger.add("fixed", plan=st.plan, stage=stage, round=r, sha=gitx.sha(self.wt))
        c = self.counters()
        c.get("fix_base", {}).pop(key, None)
        self.save_counters(c)
        self.accepted(st, role)

    def do_ci(self, st: State) -> None:
        head = self.head(st.plan)
        mode = self.cfg.ci["mode"]
        logdir = self.state / "ci"
        logdir.mkdir(parents=True, exist_ok=True)
        log = logdir / f"{st.plan}-{head[:8]}.log"
        start = time.time()
        if mode == "local":
            gitx.ensure_worktree(self.root, self.wt, self.branch(st.plan), self.main)
            gitx.tidy(self.wt, "ci")
            with open(log, "w", encoding="utf-8") as fh:
                try:
                    rc = subprocess.run(self.cfg.ci["local_command"], shell=True, cwd=self.wt, stdout=fh,
                                        stderr=subprocess.STDOUT, timeout=self.cfg.ci["timeout_min"] * 60,
                                        start_new_session=True).returncode
                except subprocess.TimeoutExpired:
                    rc = 124
            ok = rc == 0
        else:
            ok = self.github_ci(st, head, log)
        self.ledger.add("ci", plan=st.plan, sha=head, ok=ok, log=str(log), mode=mode)
        self.history(st.plan, "ci", "green" if ok else "red", time.time() - start)
        self.log(f"CI {head[:8]}: {'зелёный' if ok else 'красный'} ({log})")

    def github_ci(self, st: State, head: str, log: Path) -> bool:
        if not self.push:
            raise Blocked("ci.mode=github, но git.push выключен или нет remote", "включите git.push и remote")
        gitx.git(self.root, "push", "--force-with-lease", self.remote, f"{self.branch(st.plan)}")
        wf = self.cfg.ci["workflow"]
        start = time.time()
        rerun_done = False
        poll = int(os.environ.get("AUTOPILOT_CI_POLL_SEC", "30"))
        while True:
            cmd = ["gh", "run", "list", "--commit", head, "--json", "databaseId,status,conclusion,name", "-L", "20"]
            if wf:
                cmd += ["-w", wf]
            p = subprocess.run(cmd, cwd=self.root, capture_output=True, text=True)
            runs = json.loads(p.stdout or "[]") if p.returncode == 0 else []
            elapsed = time.time() - start
            if not runs and elapsed > self.cfg.ci["start_timeout_min"] * 60:
                raise Blocked(f"CI не стартовал на {head[:8]} за {self.cfg.ci['start_timeout_min']} мин",
                              "проверьте раннеры и триггеры workflow, затем make resume")
            if runs and all(r["status"] == "completed" for r in runs):
                bad = [r for r in runs if r.get("conclusion") not in ("success", "skipped", "neutral")]
                if not bad:
                    log.write_text("\n".join(f"{r['name']}: {r['conclusion']}" for r in runs) + "\n", encoding="utf-8")
                    return True
                if not rerun_done:
                    for r in bad:
                        subprocess.run(["gh", "run", "rerun", str(r["databaseId"]), "--failed"], cwd=self.root,
                                       capture_output=True)
                    rerun_done = True
                    self.log(f"CI красный — перезапуск упавших job один раз: {[r['name'] for r in bad]}")
                    time.sleep(poll)
                    continue
                parts = []
                for r in bad:
                    v = subprocess.run(["gh", "run", "view", str(r["databaseId"]), "--log-failed"], cwd=self.root,
                                       capture_output=True, text=True)
                    parts.append(f"=== {r['name']} ({r['conclusion']})\n" + "\n".join(v.stdout.splitlines()[-200:]))
                log.write_text("\n".join(parts) + "\n", encoding="utf-8")
                return False
            if elapsed > self.cfg.ci["timeout_min"] * 60:
                raise Blocked(f"CI на {head[:8]} не закончился за {self.cfg.ci['timeout_min']} мин",
                              "проверьте раннеры (Mac не спит?), затем make resume")
            time.sleep(poll)

    def do_fix_ci(self, st: State) -> None:
        gitx.ensure_worktree(self.root, self.wt, self.branch(st.plan), self.main)
        head = self.head(st.plan)
        ci = self.ledger.ci(head)
        tail = ""
        if ci and Path(ci.get("log", "")).exists():
            tail = "\n".join(Path(ci["log"]).read_text(encoding="utf-8", errors="replace").splitlines()[-200:])
        prompt = self.render("fix-ci", plan=st.plan, sha=head, log=tail, verify=self.cfg.ci["local_command"],
                             answers=self.answers(st.plan))
        sess = self.session(st, "fix-ci", prompt, f"fix-ci:{head[:12]}", self.cfg.limits["sessions_per_step"])
        if not sess or not self.clean_or_stash("fix-ci"):
            return
        if self.head(st.plan) == head:
            self.log("fix-ci: нет нового коммита")
            return
        self.accepted(st, "fix-ci")

    def do_sync(self, st: State) -> None:
        self.sync_main()
        gitx.ensure_worktree(self.root, self.wt, self.branch(st.plan), self.main)
        gitx.tidy(self.wt, "sync")
        if not gitx.ok(self.wt, "merge", "--no-edit", self.main):
            gitx.git(self.wt, "merge", "--abort", check=False)
            raise Blocked(f"конфликт при вливании {self.main} в plan/{st.plan}",
                          f"влейте {self.main} в ветку плана вручную в {self.wt}, затем make resume")
        self.history(st.plan, "sync", "ok")

    def do_merge(self, st: State) -> None:
        self.sync_main()
        if not gitx.is_ancestor(self.root, self.main, self.branch(st.plan)):
            return   # main ушёл вперёд — следующий проход сделает sync
        cur = gitx.git(self.root, "rev-parse", "--abbrev-ref", "HEAD")
        if cur != self.main or gitx.dirty(self.root):
            raise Blocked(f"основной каталог {self.root} не на чистом {self.main}",
                          f"git checkout {self.main}, уберите правки, затем make resume")
        p = self.cfg.plan(st.plan)
        gitx.git(self.root, "merge", "--no-ff", "--no-commit", self.branch(st.plan))
        if self.cfg.project["remove_plan_on_merge"]:
            gitx.git(self.root, "rm", "-q", "-f", "--ignore-unmatch", self.cfg.plan_file(st.plan))
        rejects = self.ledger.rejects(st.plan)
        if rejects:
            path = self.root / self.cfg.project["review_exceptions"]
            path.parent.mkdir(parents=True, exist_ok=True)
            head = "" if path.exists() else "# Отклонённые находки ревью\n\n| План | Находка | Причина |\n|---|---|---|\n"
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(head + "".join(f"| {st.plan} | {r['id']} | {one_line(r['reason'])} |\n" for r in rejects))
            gitx.git(self.root, "add", str(path.relative_to(self.root)))
        gitx.git(self.root, "commit", "-q", "-m", f"{st.plan}: план исполнен", "-m", p.title, "-m",
                 f"Plan-Done: {st.plan}")
        if self.push:
            gitx.git(self.root, "push", self.remote, self.main)
            gitx.git(self.root, "push", self.remote, "--delete", self.branch(st.plan), check=False)
        gitx.git(self.wt, "checkout", "-q", "--detach", check=False)
        gitx.git(self.root, "branch", "-D", self.branch(st.plan), check=False)
        self.ledger.add("merged", plan=st.plan, sha=gitx.sha(self.root))
        self.history(st.plan, "merge", "ok")
        self.log(f"план {st.plan} влит в {self.main}")
        self.notify("Автопилот", f"{st.plan} влит в {self.main}")

    def do_tag(self, st: State) -> None:
        m = next(m for m in self.cfg.milestones if m.id == st.milestone)
        gitx.git(self.root, "tag", "-a", f"{m.id}-done", "-m", f"{m.id}: {m.title}", self.main)
        if self.push:
            gitx.git(self.root, "push", self.remote, f"{m.id}-done")
        self.ledger.add("milestone_done", milestone=m.id)
        self.history(m.id, "tag", "ok")
        self.log(f"milestone {m.id} закрыт тегом {m.id}-done")
        self.notify("Автопилот", f"milestone {m.id} закрыт")


def one_line(s: str) -> str:
    return " ".join(str(s).split())


def read_kv(path: Path) -> dict:
    out = {}
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            k, sep, v = line.partition(":")
            if sep:
                out[k.strip()] = v.strip()
    return out


def retry_pause() -> int:
    return int(os.environ.get("AUTOPILOT_RETRY_SEC", "60"))
