"""Драйвер: состояние → следующий шаг → исполнение → проверка. Маршрут — код, модель делает один шаг.

Цикл плана P (ветка plan/P в соседнем worktree):
  start → plan (Claude) → review-plan (Codex) ⇄ fix-plan (Claude)
  → task* (Claude, по зависимостям) → record (отказы ревью) → ci ⇄ fix-ci
  → review (Codex, виды review.kinds, passed — на текущем SHA) ⇄ fix (Claude)
  → sync → merge (чистый --no-ff, «Plan-Done: P») → publish → … → tag <M>-done → publish
"""
from __future__ import annotations

import concurrent.futures
import dataclasses
import datetime
import json
import os
import string
import subprocess
import threading
import time
from pathlib import Path

from . import agents, gitx, plan as planmod, proc
from .config import Config
from .ledger import Ledger

OWNER, ERROR, DONE, ONE_STEP, MAX_STEPS = 10, 1, 0, 11, 12
PROTECTED = ("autopilot", "autopilot.toml", "docs/autopilot/steps")
CI_OK = ("success", "skipped", "neutral")


class Blocked(Exception):
    """Нужен владелец: причина и что сделать."""

    def __init__(self, reason: str, need: str, kind: str = "blocked"):
        super().__init__(reason)
        self.reason, self.need, self.kind = reason, need, kind


@dataclasses.dataclass
class State:
    step: str                # start | plan | review-plan | fix-plan | task | record | ci | fix-ci | review | fix | sync
                             # | merge | publish | tag | owner | blocked | stop | done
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
        self.remote = cfg.git["remote"]
        self.push = bool(cfg.git["push"])
        self._clock = threading.RLock()
        self.remote_tags: set | None = None   # теги на remote (ls-remote), когда git.push

    # --- служебное -------------------------------------------------------------------------------
    def log(self, msg: str) -> None:
        line = f"{datetime.datetime.now():%Y-%m-%d %H:%M:%S} {msg}"
        print(line, flush=True)
        with self._clock, open(self.state / "autopilot.log", "a", encoding="utf-8") as fh:
            fh.write(line + "\n")

    def history(self, plan: str, step: str, outcome: str, seconds: float = 0) -> None:
        with self._clock, open(self.state / "history.tsv", "a", encoding="utf-8") as fh:
            fh.write(f"{datetime.datetime.now():%Y-%m-%d %H:%M:%S}\t{plan or '-'}\t{step}\t{outcome}\t{int(seconds)}\n")

    def counters(self) -> dict:
        path = self.state / "counters.json"
        with self._clock:
            try:
                return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
            except json.JSONDecodeError:
                return {}

    def save_counters(self, data: dict) -> None:
        with self._clock:
            proc.write_atomic(self.state / "counters.json", json.dumps(data, ensure_ascii=False, indent=1))

    def update_counters(self, fn) -> object:
        """Чтение–изменение–запись counters.json под одним lock; fn(c) меняет c и возвращает результат."""
        with self._clock:
            c = self.counters()
            out = fn(c)
            self.save_counters(c)
            return out

    def bump(self, key: str, by: int = 1) -> int:
        def f(c):
            n = c.setdefault("n", {})
            n[key] = n.get(key, 0) + by
            return n[key]
        return self.update_counters(f)

    def zero(self, key: str) -> None:
        self.update_counters(lambda c: c.setdefault("n", {}).__setitem__(key, 0))

    def base(self, kind: str, key: str, value: str | None = None, pop: bool = False) -> str | None:
        """Базы попыток (task_base, fix_base): setdefault значением value, чтение или удаление."""
        def f(c):
            d = c.setdefault(kind, {})
            if pop:
                return d.pop(key, None)
            if value is not None:
                return d.setdefault(key, value)
            return d.get(key)
        return self.update_counters(f)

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
            raise Blocked(f"нет шаблона шага {step}.md", f"добавьте docs/autopilot/steps/{step}.md")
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
        return set(gitx.keys(self.root, self.main, "Plan-Done"))

    def plan_text(self, plan: str) -> str | None:
        p = subprocess.run(["git", "show", f"{self.branch(plan)}:{self.cfg.plan_file(plan)}"], cwd=self.root,
                           capture_output=True, text=True)
        return p.stdout if p.returncode == 0 else None

    def plan_errors(self, plan: str, text: str) -> list:
        lim = self.cfg.limits
        return planmod.check(plan, text, lim["plan_max_tasks"], lim["plan_max_kb"])

    def done_tasks(self, plan: str) -> set:
        """Задачи с принятым коммитом «Task: <id>»; задача с незавершённой попыткой (task_base) не считается."""
        pending = set(self.counters().get("task_base", {}))
        return set(gitx.keys(self.root, f"{self.main}..{self.branch(plan)}", "Task")) - pending

    def head(self, plan: str) -> str | None:
        return gitx.sha(self.root, self.branch(plan))

    def ident(self, plan: str, stage: str) -> str | None:
        """Что именно проверено ревью: для плана — версия файла плана, для кода — SHA ветки."""
        if stage == "plan":
            return gitx.blob(self.root, self.branch(plan), self.cfg.plan_file(plan))
        return self.head(plan)

    # --- ревью: состояние вида ------------------------------------------------------------------
    def stage_status(self, plan: str, stage: str) -> tuple[str, int, dict | None]:
        """review | fix | passed | stuck, номер последнего раунда, последняя запись ревью.
        passed действует только для текущей версии (ident); иначе — следующий, инкрементальный раунд."""
        recs = self.ledger.all("review", plan=plan, stage=stage)
        if not recs:
            return "review", 0, None
        r = recs[-1]
        if r["verdict"] == "passed":
            return ("passed" if r.get("ident") == self.ident(plan, stage) else "review"), r["round"], r
        reopens = self.ledger.all("reopen", plan=plan, stage=stage)
        reopened_round = max((x["round"] for x in reopens), default=0)
        rv = self.cfg.review
        last_pass = max((i for i, x in enumerate(recs) if x["verdict"] == "passed"), default=-1)
        since = recs[last_pass + 1:]   # после passed (новый дифф: sync, record, ручная правка) счёт раундов заново
        blocker_rounds = sum(1 for x in since if x["verdict"] == "blockers")
        streak = 0
        for x in reversed(since):
            if x["round"] <= reopened_round or not x.get("repeats"):
                break
            streak += 1
        allowed = rv["max_rounds"] + sum(int(x.get("extra", 0)) for x in reopens)
        rejected = {x["id"] for x in self.ledger.rejects(plan)}
        all_rejected = bool(r.get("blockers")) and set(r["blockers"]) <= rejected
        if r["round"] != reopened_round and not all_rejected and (blocker_rounds >= allowed or
                                                                   streak >= rv["max_repeats"]):
            return "stuck", r["round"], r
        if not self.ledger.last("fixed", plan=plan, stage=stage, round=r["round"]):
            return "fix", r["round"], r
        return "review", r["round"], r

    def ci_red_in_row(self, plan: str) -> int:
        n = 0
        for rec in reversed(self.ledger.all("ci", plan=plan)):
            if rec.get("ok"):
                break
            n += 1
        return n

    def exceptions_pending(self, plan: str) -> list[dict]:
        """Отказы по находкам, ещё не записанные в docs/review-exceptions.md ветки плана."""
        rejects = self.ledger.rejects(plan)
        if not rejects:
            return []
        p = subprocess.run(["git", "show", f"{self.branch(plan)}:{self.cfg.project['review_exceptions']}"],
                           cwd=self.root, capture_output=True, text=True)
        text = p.stdout if p.returncode == 0 else ""
        return [r for r in rejects if f"| {r['id']} |" not in text]

    # --- публикация -------------------------------------------------------------------------------
    def publish_state(self) -> State | None:
        """push: локальный main впереди remote или тег не опубликован → publish; разошлись → владелец."""
        if not self.push:
            return None
        if self.remote_tags is None:
            self.cached_remote_tags()
        local, remote = gitx.sha(self.root, self.main), gitx.sha(self.root, f"{self.remote}/{self.main}")
        if remote is None or (local != remote and gitx.is_ancestor(self.root, remote, local)):
            return State("publish")
        if local != remote and not gitx.is_ancestor(self.root, local, remote):
            return State("owner", kind="diverged", reason=f"{self.main} и {self.remote}/{self.main} разошлись",
                         need=f"сведите {self.main} с {self.remote}/{self.main} вручную, затем make ap-resume")
        for tag in self.unpublished_tags():
            return State("publish", milestone=tag.removesuffix("-done"))
        return None

    def unpublished_tags(self) -> list[str]:
        """Теги <M>-done на main, которых нет на remote (по ls-remote в preflight/publish, не по журналу)."""
        if self.remote_tags is None:
            return []
        return [f"{m.id}-done" for m in self.cfg.milestones
                if gitx.tag_exists(self.root, f"{m.id}-done") and f"{m.id}-done" not in self.remote_tags
                and gitx.is_ancestor(self.root, f"{m.id}-done^{{commit}}", self.main)]

    def fetch_remote_tags(self) -> None:
        out = gitx.git(self.root, "ls-remote", "--tags", self.remote)
        self.remote_tags = {ln.split("refs/tags/", 1)[1].removesuffix("^{}") for ln in out.splitlines()
                            if "refs/tags/" in ln}
        self.save_remote_tags()

    def save_remote_tags(self) -> None:
        proc.write_atomic(self.state / "remote-tags.json", json.dumps(sorted(self.remote_tags or [])))

    def cached_remote_tags(self) -> None:
        """status/панель без сети: последнее известное состояние remote (пишут preflight, publish, status)."""
        try:
            self.remote_tags = set(json.loads((self.state / "remote-tags.json").read_text(encoding="utf-8")))
        except (OSError, ValueError):
            self.remote_tags = None

    # --- вычисление состояния -------------------------------------------------------------------
    def compute(self) -> State:
        if (self.state / "BLOCKED").exists():
            info = read_kv(self.state / "BLOCKED")
            return State("blocked", info.get("plan", ""), reason=info.get("reason", ""), need=info.get("need", ""))
        if (self.state / "STOP").exists():
            return State("stop", reason="файл STOP")
        pub = self.publish_state()
        if pub:
            return pub
        done = self.done_plans()
        for m in self.cfg.milestones:
            tag = f"{m.id}-done"
            if gitx.tag_exists(self.root, tag):
                if not gitx.is_ancestor(self.root, f"{tag}^{{commit}}", self.main):
                    return State("owner", milestone=m.id, kind="tag_off_main",
                                 reason=f"тег {tag} стоит на коммите вне истории {self.main}",
                                 need=f"git tag -d {tag}; git tag -a {tag} -m '{m.title}' {self.main}; make ap-resume")
                continue
            if m.interactive:
                return State("owner", milestone=m.id, kind="interactive",
                             reason=f"{m.id} «{m.title}» — интерактивный milestone",
                             need=f"сделайте его вручную в {self.main} и поставьте тег на {self.main}: "
                                  f"git tag -a {tag} -m '{m.title}' {self.main}; затем make ap-resume")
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
        if self.cfg.review["plan"] and not self.done_tasks(plan):
            # ревью плана — ворота до первой принятой задачи; дальше правки плана идут в дифф ревью кода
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
            refs = [r.get("branch") for r in self.ledger.all("park", plan=plan) if r.get("branch")]
            return S("owner", kind="parked", reason=f"задачи в парковке: {', '.join(sorted(parked))}; "
                                                    f"не сделаны: {', '.join(left)}",
                     need=f"черновики — {', '.join(refs) or 'нет'}; уточните карточку или ответьте "
                          f"(drive.py answer), затем python3 autopilot/drive.py unpark {plan} <задача> --reason '…' "
                          f"и make ap-resume")
        if self.exceptions_pending(plan):
            return S("record")
        head = self.head(plan)
        ci = self.ledger.ci(head)
        if self.cfg.ci["mode"] != "none" and not ci:
            return S("ci")
        if ci and not ci.get("ok"):
            if self.ci_red_in_row(plan) >= self.cfg.ci["red_in_row"]:
                return S("owner", kind="verify_red", reason=f"CI красный {self.ci_red_in_row(plan)} раза подряд "
                                                            f"на plan/{plan}; лог: {ci.get('log', '')}",
                         need=f"почините в {self.wt}, закоммитьте, затем make ap-resume")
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
        touched = gitx.changed(self.root, f"{self.main}...{self.branch(plan)}", PROTECTED)
        if touched:
            return S("owner", kind="protected_changed",
                     reason=f"ветка plan/{plan} меняет файлы автопилота: {', '.join(touched[:5])}",
                     need=f"откатите эти изменения в {self.wt} коммитом (или примите их вручную слиянием), "
                          f"затем make ap-resume")
        return S("merge")

    def stuck(self, plan: str, milestone: str, stage: str, rnd: int) -> State:
        last = self.ledger.last("review", plan=plan, stage=stage) or {}
        return State("owner", plan=plan, milestone=milestone, kind="review_stuck",
                     reason=f"ревью «{stage}» плана {plan} не сошлось (раунд {rnd}); отчёт — {last.get('file', '')}",
                     need=f"решение — python3 autopilot/drive.py answer {plan} '…', затем "
                          f"python3 autopilot/drive.py reopen {plan} {stage} --reason '…' и make ap-resume; "
                          f"неверную находку — python3 autopilot/drive.py reject {plan} <ID> --reason '…'")

    # --- цикл -------------------------------------------------------------------------------------
    def preflight(self) -> None:
        if self.push and not gitx.has_remote(self.root, self.remote):
            raise Blocked(f"git.push = true, но remote «{self.remote}» не настроен",
                          f"git remote add {self.remote} <url> или git.push = false; затем make ap-resume", "config")
        if self.push:
            gitx.git(self.root, "fetch", self.remote, "--prune", "--tags")
            self.fetch_remote_tags()

    def run(self, once: bool = False, max_steps: int = 500) -> int:
        for note in proc.stop_recorded(self.state):
            self.log(note)
        try:
            self.preflight()
        except (Blocked, gitx.GitError) as e:
            b = e if isinstance(e, Blocked) else Blocked(f"git: {e}", "проверьте доступ к remote, затем make ap-resume")
            self.block(b, State("preflight"))
            return OWNER
        for _ in range(max_steps):
            if proc.STOP_EVENT.is_set():
                raise SystemExit(130)
            if not (self.state / "BLOCKED").exists():
                try:
                    self.recover_attempts()   # до compute: шаг выбирается по уже откатанной ветке
                except Blocked as b:
                    self.block(b, State("recover"))
                    return OWNER
                except (gitx.GitError, gitx.NotOurWorktree) as e:
                    self.block(Blocked(f"git: {e}", "разберитесь с деревом вручную, затем make ap-resume", "git"),
                               State("recover"))
                    return OWNER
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
            except (gitx.GitError, gitx.NotOurWorktree) as e:
                self.block(Blocked(f"git: {e}", "разберитесь с деревом вручную, затем make ap-resume", "git"), st)
                return OWNER
            if once:
                return ONE_STEP
        self.log(f"достигнут предел шагов {max_steps}: работа осталась")
        self.notify("Автопилот остановился", f"предел {max_steps} шагов; продолжить — make ap-drive")
        return MAX_STEPS

    def block(self, b: Blocked, st: State) -> None:
        text = (f"kind: {b.kind}\nplan: {st.plan or st.milestone}\nstep: {st.step}\nreason: {one_line(b.reason)}\n"
                f"need: {one_line(b.need)}\ntime: {datetime.datetime.now():%Y-%m-%d %H:%M:%S}\n")
        proc.write_atomic(self.state / "BLOCKED", text)
        self.ledger.add("blocked", plan=st.plan, step=st.step, reason=b.reason, need=b.need, what=b.kind)
        self.history(st.plan, st.step, "blocked")
        self.log(f"BLOCKED ({b.kind}): {b.reason} | {b.need}")
        self.notify("Автопилот ждёт владельца", f"{st.plan or st.milestone}: {b.reason}")

    def recover_attempts(self) -> None:
        """До любого шага (а не только task: review-plan/fix чистят дерево раньше): прерванный откат доводится,
        незавершённая попытка с грязным деревом откатывается — её «Task:» не засчитывается."""
        c = self.counters()
        for task, rec in list(c.get("rollback", {}).items()):
            st = State("task", plan=rec["plan"], task=task)
            self.finish_rollback(st, rec["base"], rec["ref"], rec["why"])
        if not self.wt.exists() or not gitx.dirty(self.wt):
            return
        for task, base in list(c.get("task_base", {}).items()):
            plan = task.rsplit("-T", 1)[0]
            if gitx.git(self.wt, "symbolic-ref", "-q", "--short", "HEAD", check=False) == self.branch(plan):
                self.drop_attempt(State("task", plan=plan, task=task), base, "грязное дерево прерванной попытки")
                return

    def execute(self, st: State) -> None:
        fn = {"start": self.do_start, "plan": self.do_plan, "review-plan": self.do_review, "fix-plan": self.do_fix,
              "task": self.do_task, "record": self.do_record, "ci": self.do_ci, "fix-ci": self.do_fix_ci,
              "review": self.do_review, "fix": self.do_fix, "sync": self.do_sync, "merge": self.do_merge,
              "publish": self.do_publish, "tag": self.do_tag}[st.step]
        fn(st)

    # --- сессии Claude: бюджеты, лимиты, прогресс, защита автопилота --------------------------------
    def session(self, st: State, role: str, prompt: str, budget_key: str, budget: int) -> agents.Session | None:
        """Сессия Claude в worktree плана. None — нет результата (сбой, лимит, правка автопилота)."""
        n = self.bump(f"session:{budget_key}")
        if n > budget:
            raise Blocked(f"{budget_key}: исчерпано {budget} сессий без принятого результата",
                          f"логи — .autopilot/log/; ответ — drive.py answer {st.plan} '…'; затем make ap-resume")
        tidied = gitx.tidy(self.wt, role)
        if tidied:
            self.log(f"подготовка worktree: {tidied}")
        before_head = gitx.sha(self.wt)
        before = self.checkpoint(st.plan)
        sess = agents.run_claude(self.cfg, role, self.wt, prompt, plan=st.plan, task=st.task)
        self.ledger.add("session", agent="claude", step=role, plan=st.plan, task=st.task, outcome=sess.outcome,
                        cost=sess.cost, seconds=round(sess.seconds), log=sess.log, reason=sess.reason)
        self.history(st.plan, role + (f" {st.task}" if st.task else ""), sess.outcome, sess.seconds)
        if self.revert_protected(before_head, role):
            return None
        if sess.outcome == "limit":
            self.bump(f"session:{budget_key}", -1)
            self.wait_limit(sess.reason)
            return None
        self.reset_limit()
        if sess.outcome == "fail":
            fails = self.bump("fails_in_row")
            self.log(f"сбой сессии {role}: {sess.reason}")
            if fails >= self.cfg.limits["fails_in_row"]:
                raise Blocked(f"{fails} сбоя сессий подряд: {sess.reason}", f"лог: {sess.log}; затем make ap-resume")
            proc.pause(retry_pause())
            return None
        self.zero("fails_in_row")
        question = agents.owner_line(sess.text)
        if question:
            raise Blocked(f"вопрос сессии {role}: {question}",
                          f"python3 autopilot/drive.py answer {st.plan} '<ответ>', затем make ap-resume",
                          "owner_question")
        if role != "task":   # задача без коммита ведёт к парковке, а не к BLOCKED
            if self.checkpoint(st.plan) == before:
                np = self.bump("no_progress")
                if np >= self.cfg.limits["no_progress"]:
                    raise Blocked(f"{np} сессии подряд без прогресса ({role})", f"лог: {sess.log}; make ap-resume")
            else:
                self.zero("no_progress")
        return sess

    def revert_protected(self, before_head: str, role: str) -> bool:
        """Сессия тронула автопилот (autopilot/, autopilot.toml, docs/autopilot/steps/) — откат попытки."""
        touched = gitx.changed(self.wt, f"{before_head}..HEAD", PROTECTED)
        dirty = gitx.dirty(self.wt, PROTECTED)
        if not touched and not dirty:
            return False
        head = gitx.sha(self.wt)
        ref = f"refs/autopilot/rejected/{role}-{datetime.datetime.now():%Y%m%d-%H%M%S}"
        gitx.git(self.root, "update-ref", ref, head)
        gitx.tidy(self.wt, f"protected-{role}")
        gitx.git(self.wt, "reset", "-q", "--hard", before_head)
        self.ledger.add("protected", step=role, files=touched, ref=ref)
        self.log(f"{role}: сессия изменила файлы автопилота ({', '.join(touched) or 'рабочее дерево'}) — "
                 f"попытка откатана, сохранена в {ref}")
        return True

    def checkpoint(self, plan: str) -> str:
        return f"{self.head(plan) if plan else ''}|{len(self.ledger.all('reject'))}"

    def wait_limit(self, reason: str) -> None:
        step = int(os.environ.get("AUTOPILOT_LIMIT_WAIT_SEC", self.cfg.limits["limit_wait_min"] * 60))

        def f(c):
            waited = c.get("limit_waited", 0)
            if waited + step > self.cfg.limits["limit_wait_max_h"] * 3600:
                return None
            c["limit_waited"] = waited + step
            return c["limit_waited"]
        if self.update_counters(f) is None:
            raise Blocked(f"usage limit дольше {self.cfg.limits['limit_wait_max_h']} ч: {reason}", "make ap-resume")
        proc.write_atomic(self.state / "LIMIT", f"{reason}\nждём {step} с\n")
        self.log(f"usage limit — ждём {step} с ({reason[:120]})")
        proc.pause(step)

    def reset_limit(self) -> None:
        (self.state / "LIMIT").unlink(missing_ok=True)
        self.update_counters(lambda c: c.pop("limit_waited", None))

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
        """push: main догоняет remote/main (только fast-forward)."""
        if not self.push:
            return
        gitx.git(self.root, "fetch", self.remote, "--prune")
        remote_main = f"{self.remote}/{self.main}"
        if gitx.sha(self.root, remote_main) and not gitx.is_ancestor(self.root, remote_main, self.main):
            self.require_clean_main()
            if not gitx.ok(self.root, "merge", "--ff-only", remote_main):
                raise Blocked(f"{self.main} разошёлся с {remote_main}", "сведите ветки вручную, затем make ap-resume")

    def require_clean_main(self) -> None:
        cur = gitx.git(self.root, "rev-parse", "--abbrev-ref", "HEAD")
        if cur != self.main or gitx.dirty(self.root):
            raise Blocked(f"основной каталог {self.root} не на чистом {self.main}",
                          f"git checkout {self.main}, уберите правки (работайте в другом worktree), make ap-resume")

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
                             errors=("План уже закоммичен, но не проходит проверку — исправь:\n" +
                                     "\n".join(f"- {e}" for e in errors)) if errors else "",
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
        base = self.base("task_base", st.task, gitx.sha(self.wt))
        key = f"task:{st.task}"
        # приёмка после аварии: прошлая сессия закоммитила задачу, а драйвер не успел её принять
        if not gitx.dirty(self.wt) and st.task in gitx.keys(self.wt, f"{base}..HEAD", "Task"):
            self.base("task_base", st.task, pop=True)
            self.accepted(st, "task")
            return
        if self.counters().get("n", {}).get(f"session:{key}", 0) >= self.cfg.limits["sessions_per_task"]:
            return self.park(st, base, "исчерпаны попытки")
        p = planmod.parse(st.plan, self.plan_text(st.plan))
        prev = ""
        if gitx.sha(self.wt) != base:
            prev = (f"Прошлая попытка оставила коммиты {base[:8]}..HEAD без принятого результата: проверь их, "
                    f"доведи задачу до конца; последний коммит задачи — с «Task: {st.task}».")
        prompt = self.render("task", plan=st.plan, task=st.task, brief=planmod.brief(p, st.task),
                             verify=self.cfg.ci["local_command"], answers=self.answers(st.plan), previous=prev)
        sess = self.session(st, "task", prompt, key, self.cfg.limits["sessions_per_task"] + 1)
        if not sess:
            return
        if gitx.dirty(self.wt):
            self.drop_attempt(st, base, "грязное дерево после сессии")
            return
        if st.task not in gitx.keys(self.wt, f"{base}..HEAD", "Task"):
            self.log(f"{st.task}: нет коммита с «Task: {st.task}»")
            return
        self.base("task_base", st.task, pop=True)
        self.accepted(st, "task")

    def drop_attempt(self, st: State, base: str, why: str) -> None:
        """Недоделанная задача: коммиты попытки — в ref, остатки — в stash, ветка — к базе, чтобы «Task:» не засчитался."""
        head = gitx.sha(self.wt)
        n = len(self.ledger.all("attempt", task=st.task)) + 1
        ref = f"refs/autopilot/attempts/{st.task}-{n}"
        gitx.git(self.root, "update-ref", ref, head)
        rec = {"plan": st.plan, "base": base, "ref": ref, "why": why}
        self.update_counters(lambda c: c.setdefault("rollback", {}).__setitem__(st.task, rec))   # до stash
        self.finish_rollback(st, base, ref, why)

    def finish_rollback(self, st: State, base: str, ref: str, why: str) -> None:
        """Идемпотентно: остатки — в stash, ветка — к базе, запись попытки, снятие пометки отката.
        Только в зарегистрированном worktree на ветке плана: чужую ветку не сбрасываем."""
        gitx.check_worktree(self.root, self.wt)
        cur = gitx.git(self.wt, "symbolic-ref", "-q", "--short", "HEAD", check=False) if self.wt.exists() else ""
        if cur != self.branch(st.plan):
            raise Blocked(f"незавершённый откат попытки {st.task}, но {self.wt} на ветке «{cur or 'detached'}», "
                          f"а не {self.branch(st.plan)}",
                          f"верните worktree на {self.branch(st.plan)} (git -C {self.wt} switch {self.branch(st.plan)}),"
                          f" затем make ap-resume; коммиты попытки — {ref}", "git")
        gitx.tidy(self.wt, st.task)
        gitx.git(self.wt, "reset", "-q", "--hard", base)
        if not self.ledger.last("attempt", task=st.task, ref=ref):
            self.ledger.add("attempt", plan=st.plan, task=st.task, ref=ref, reason=why)
        self.update_counters(lambda c: c.setdefault("rollback", {}).pop(st.task, None))
        self.log(f"{st.task}: {why} — попытка откатана к базе, коммиты — {ref}, остатки — stash")

    def park(self, st: State, base: str, why: str) -> None:
        head = gitx.sha(self.wt)
        gitx.tidy(self.wt, f"park-{st.task}")
        n = len(self.ledger.all("park", task=st.task)) + 1
        parked = f"parked/{st.task}-{n}"
        if head != base:
            gitx.git(self.root, "branch", "-f", parked, head)
            gitx.git(self.wt, "reset", "-q", "--hard", base)
        self.ledger.add("park", plan=st.plan, task=st.task, branch=parked if head != base else "", reason=why)
        self.base("task_base", st.task, pop=True)
        self.history(st.plan, f"park {st.task}", why)
        self.log(f"{st.task} припаркована ({why}); независимые задачи продолжаются")

    def do_record(self, st: State) -> None:
        """Отказы по находкам ревью — в docs/review-exceptions.md ветки плана до CI (дерево слияния = проверенное)."""
        gitx.ensure_worktree(self.root, self.wt, self.branch(st.plan), self.main)
        gitx.tidy(self.wt, "record")
        rel = self.cfg.project["review_exceptions"]
        path = self.wt / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        head = "" if path.exists() else "# Отклонённые находки ревью\n\n| План | Находка | Причина |\n|---|---|---|\n"
        text = path.read_text(encoding="utf-8") if path.exists() else ""
        if text and not text.endswith("\n"):
            head = "\n"
        rows = "".join(f"| {st.plan} | {r['id']} | {one_line(r['reason']).replace('|', '/')} |\n"
                       for r in self.exceptions_pending(st.plan))
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(head + rows)
        gitx.git(self.wt, "add", rel)
        gitx.git(self.wt, "commit", "-q", "-m", f"{st.plan}: отклонённые находки ревью", "-m",
                 "Autopilot: review-exceptions")
        self.history(st.plan, "record", "ok")

    def do_review(self, st: State) -> None:
        """Ревью Codex: все виды из st.stages на одном зафиксированном HEAD, параллельно."""
        gitx.ensure_worktree(self.root, self.wt, self.branch(st.plan), self.main)
        tidied = gitx.tidy(self.wt, "review")   # ревьюер читает ровно зафиксированный SHA
        if tidied:
            self.log(f"подготовка worktree к ревью: {tidied}")
        head = self.head(st.plan)
        with concurrent.futures.ThreadPoolExecutor(max_workers=len(st.stages)) as ex:
            futures = [ex.submit(self.review_one, st, stage, head) for stage in st.stages]
            errors = [f.exception() for f in futures]
        failed = [e for e in errors if e]
        for e in failed:
            if isinstance(e, (Blocked, SystemExit)):
                raise e
        if failed:
            raise failed[0]

    def review_one(self, st: State, stage: str, head: str) -> None:
        _, last_round, last = self.stage_status(st.plan, stage)
        rnd = last_round + 1
        base = last["sha"] if last else gitx.git(self.root, "merge-base", self.main, head)
        p = self.cfg.plan(st.plan)
        prefix = f"{st.plan}-{stage}-r{rnd}"
        previous = (Path(last["file"]).read_text(encoding="utf-8") if last and Path(last["file"]).exists()
                    else "(первый раунд)")
        if last and last["verdict"] == "passed":
            previous = "(прошлый раунд — passed; проверь только изменения после него)"
        decisions = "\n".join(f"- {r['id']}: {r['reason']}" for r in self.ledger.rejects(st.plan)) or "(нет)"
        template = "review-plan" if stage == "plan" else stage
        prompt = self.render(template, plan=st.plan, title=p.title, goal=p.goal, round=rnd, prefix=prefix,
                             range=f"{base}..{head}", base=base, head=head, previous=previous, decisions=decisions,
                             criteria="\n".join(f"- {c}" for c in p.criteria) or "(не заданы)", spec_ref=p.spec,
                             plan_file=self.cfg.plan_file(st.plan), answers=self.answers(st.plan))
        out = self.state / "reviews" / f"{prefix}-{head[:8]}.md"
        ident = self.ident(st.plan, stage)
        bad = 0
        while True:
            sess = agents.run_codex(self.cfg, f"review-{stage}", self.wt, prompt, out, plan=st.plan)
            self.ledger.add("session", agent="codex", step=f"review-{stage}", plan=st.plan, outcome=sess.outcome,
                            seconds=round(sess.seconds), log=sess.log, reason=sess.reason)
            if sess.outcome == "limit":
                self.wait_limit(sess.reason)      # ожидание квоты не тратит попытки
                continue
            v = agents.verdict(sess.text) if sess.outcome == "ok" else None
            if v:
                self.reset_limit()
                self.zero("fails_in_row")
                ids = agents.blockers(sess.text)
                self.ledger.add("review", plan=st.plan, stage=stage, round=rnd, sha=head, ident=ident, base=base,
                                verdict=v, blockers=ids, repeats=agents.repeats(sess.text), file=str(out))
                self.history(st.plan, f"review-{stage} r{rnd}", f"{v} ({len(ids)})", sess.seconds)
                self.log(f"ревью {stage} r{rnd}: {v}, блокеров {len(ids)}")
                return
            bad += 1
            self.log(f"ревью {stage}: нет валидного ответа ({sess.reason or 'VERDICT и BLOCKER не согласованы'}), "
                     f"попытка {bad}")
            if bad >= 2:
                break
            proc.pause(retry_pause())
        fails = self.bump("fails_in_row")
        if fails >= self.cfg.limits["fails_in_row"]:
            raise Blocked(f"Codex не дал валидного ревью {stage} {fails} раз подряд",
                          f"проверьте codex login и {out.with_suffix('.err')}, затем make ap-resume")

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
        base = self.base("fix_base", key, gitx.sha(self.wt))

        def closed() -> list:
            fixed = set(gitx.keys(self.wt, f"{base}..HEAD", "Fix"))
            rejected = {r["id"] for r in self.ledger.rejects(st.plan)}
            return [i for i in ids if i not in fixed and i not in rejected]

        if not (closed() == [] and not gitx.dirty(self.wt)):   # иначе прошлая сессия всё закрыла до аварии
            prompt = self.render(role, plan=st.plan, report="\n\n".join(reports), ids=", ".join(ids),
                                 plan_file=self.cfg.plan_file(st.plan), verify=self.cfg.ci["local_command"],
                                 answers=self.answers(st.plan))
            sess = self.session(st, role, prompt, key, self.cfg.limits["sessions_per_step"])
            if not sess or not self.clean_or_stash(role):
                return
        missing = closed()
        if missing:
            self.log(f"{role}: без «Fix: <ID>» и без отказа: {', '.join(missing)}")
            return
        for stage, r in rnd.items():
            self.ledger.add("fixed", plan=st.plan, stage=stage, round=r, sha=gitx.sha(self.wt))
        self.base("fix_base", key, pop=True)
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
            env = {**os.environ, "AUTOPILOT": "1", "AUTOPILOT_STEP": "ci", "AUTOPILOT_PLAN": st.plan}
            rc, _ = proc.run_group(["/bin/sh", "-c", self.cfg.ci["local_command"]], self.wt, None, log, None,
                                   int(self.cfg.ci["timeout_min"]) * 60, env, self.state)
            ok = rc == 0
            if gitx.dirty(self.wt):
                gitx.tidy(self.wt, "ci-leftovers")
        else:
            ok = self.github_ci(st, head, log)
        self.ledger.add("ci", plan=st.plan, sha=head, ok=ok, log=str(log), mode=mode)
        self.history(st.plan, "ci", "green" if ok else "red", time.time() - start)
        self.log(f"CI {head[:8]}: {'зелёный' if ok else 'красный'} ({log})")

    def gh_runs(self, head: str, branch: str) -> list | None:
        cmd = ["gh", "run", "list", "--commit", head, "--branch", branch, "-L", "100", "--json",
               "databaseId,status,conclusion,name,workflowName,workflowDatabaseId,attempt"]
        p = subprocess.run(cmd, cwd=self.root, capture_output=True, text=True)
        if p.returncode != 0:
            self.log(f"gh run list: {p.stderr.strip()[-200:]}")
            return None
        try:
            return json.loads(p.stdout or "[]")
        except json.JSONDecodeError:
            return None

    def github_ci(self, st: State, head: str, log: Path) -> bool:
        branch = self.branch(st.plan)
        gitx.git(self.root, "push", "--force-with-lease", self.remote, f"{branch}:{branch}")
        required = list(self.cfg.ci["workflows"])
        poll = int(os.environ.get("AUTOPILOT_CI_POLL_SEC", "30"))
        settle = int(os.environ.get("AUTOPILOT_CI_SETTLE_SEC", self.cfg.ci["settle_sec"]))
        start, first_seen = time.time(), None
        reran: dict[int, int | None] = {}   # id прогона → попытка, после которой перезапущен; None — перезапуск не удался
        attempt = lambda r: int(r.get("attempt") or 1)  # noqa: E731
        while True:
            elapsed = time.time() - start
            if elapsed > self.cfg.ci["timeout_min"] * 60:
                raise Blocked(f"CI на {head[:8]} не закончился за {self.cfg.ci['timeout_min']} мин",
                              "проверьте раннеры (машина не спит?) и workflow, затем make ap-resume")
            runs = self.gh_runs(head, branch)
            if runs is None:
                proc.pause(poll)
                continue
            latest: dict = {}   # workflow (id, иначе имя) → последний прогон; одноимённые workflow не сливаются
            for r in runs:
                wid = r.get("workflowDatabaseId") or r.get("workflowName") or r.get("name")
                if wid not in latest or r["databaseId"] > latest[wid]["databaseId"]:
                    latest[wid] = r
            wname = lambda r: r.get("workflowName") or r.get("name")  # noqa: E731
            if required:
                missing = [w for w in required if not any(wname(r) == w for r in latest.values())]
                if missing:
                    if elapsed > self.cfg.ci["start_timeout_min"] * 60:
                        raise Blocked(f"workflow {', '.join(missing)} не стартовал на {head[:8]}",
                                      f"проверьте триггеры на push в {branch} и раннеры, затем make ap-resume")
                    proc.pause(poll)
                    continue
                first_seen = first_seen or time.time()
                watch = [r for r in latest.values() if wname(r) in required]   # все workflow с этим именем
            else:
                if not latest:
                    if elapsed > self.cfg.ci["start_timeout_min"] * 60:
                        raise Blocked(f"CI не стартовал на {head[:8]} за {self.cfg.ci['start_timeout_min']} мин",
                                      "проверьте раннеры и триггеры workflow, затем make ap-resume")
                    proc.pause(poll)
                    continue
                first_seen = first_seen or time.time()
                watch = list(latest.values())
            stale = [r for r in watch if reran.get(r["databaseId"]) is not None and attempt(r) <= reran[r["databaseId"]]]
            if stale or any(r["status"] != "completed" for r in watch):
                proc.pause(poll)
                continue
            if time.time() - first_seen < settle:   # одноимённый или поздний workflow ещё может стартовать
                proc.pause(min(poll, settle))
                continue
            bad = [r for r in watch if r.get("conclusion") not in CI_OK]
            if not bad:
                log.write_text("\n".join(f"{r.get('workflowName') or r['name']}: {r['conclusion']} "
                                         f"(попытка {r.get('attempt', 1)})" for r in watch) + "\n", encoding="utf-8")
                return True
            fresh = [r for r in bad if r["databaseId"] not in reran]
            if fresh:   # каждый упавший прогон перезапускаем один раз и ждём именно новую попытку
                for r in fresh:
                    p = subprocess.run(["gh", "run", "rerun", str(r["databaseId"]), "--failed"], cwd=self.root,
                                       capture_output=True, text=True)
                    if p.returncode == 0:
                        reran[r["databaseId"]] = attempt(r)
                        self.log(f"CI: перезапуск упавших job прогона {r['databaseId']} ({r.get('workflowName')})")
                    else:
                        reran[r["databaseId"]] = None
                        self.log(f"CI: перезапуск {r['databaseId']} не удался: {p.stderr.strip()[-200:]}")
                if any(reran[r["databaseId"]] is not None for r in fresh):
                    proc.pause(poll)
                    continue
            parts = []
            for r in bad:
                v = subprocess.run(["gh", "run", "view", str(r["databaseId"]), "--log-failed"], cwd=self.root,
                                   capture_output=True, text=True)
                parts.append(f"=== {r.get('workflowName') or r['name']} ({r['conclusion']})\n" +
                             "\n".join(v.stdout.splitlines()[-200:]))
            log.write_text("\n".join(parts) + "\n", encoding="utf-8")
            return False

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
                          f"влейте {self.main} в ветку плана вручную в {self.wt}, затем make ap-resume", "conflict")
        self.history(st.plan, "sync", "ok")

    def do_merge(self, st: State) -> None:
        """Чистый --no-ff: дерево коммита слияния = дерево HEAD плана, прошедшее CI и ревью."""
        mh = gitx.merge_head(self.root)
        if mh:
            if mh == self.head(st.plan):
                gitx.git(self.root, "merge", "--abort")
                self.log("прерванное слияние плана в основном каталоге отменено, повторяю")
            else:
                raise Blocked(f"в {self.root} незавершённое чужое слияние ({mh[:8]})",
                              "завершите или отмените его (git merge --abort), затем make ap-resume", "git")
        self.sync_main()
        if not gitx.is_ancestor(self.root, self.main, self.branch(st.plan)):
            return   # main ушёл вперёд — следующий проход сделает sync
        self.require_clean_main()
        if self.wt.exists():
            gitx.check_worktree(self.root, self.wt)   # чужой каталог на месте worktree → NotOurWorktree → BLOCKED
        p = self.cfg.plan(st.plan)
        gitx.git(self.root, "merge", "--no-ff", "-q", "-m", f"{st.plan}: план исполнен", "-m", p.title,
                 "-m", f"Plan-Done: {st.plan}", self.branch(st.plan))
        if gitx.git(self.root, "rev-parse", "HEAD^{tree}") != gitx.git(self.root, "rev-parse",
                                                                         f"{self.branch(st.plan)}^{{tree}}"):
            raise Blocked("дерево слияния отличается от проверенного дерева плана", "разберитесь вручную", "git")
        if self.wt.exists() and gitx.git(self.wt, "symbolic-ref", "-q", "--short", "HEAD",
                                         check=False) == self.branch(st.plan):
            gitx.git(self.wt, "checkout", "-q", "--detach")
        gitx.git(self.root, "branch", "-D", self.branch(st.plan), check=False)
        self.ledger.add("merged", plan=st.plan, sha=gitx.sha(self.root))
        self.history(st.plan, "merge", "ok")
        self.log(f"план {st.plan} влит в {self.main}")
        self.notify("Автопилот", f"{st.plan} влит в {self.main}")
        # публикация — отдельным шагом publish: если push упадёт, compute его повторит

    def do_publish(self, st: State) -> None:
        local = gitx.sha(self.root, self.main)
        remote = gitx.sha(self.root, f"{self.remote}/{self.main}")
        if remote is None or (local != remote and gitx.is_ancestor(self.root, remote, local)):   # только вперёд
            gitx.git(self.root, "push", self.remote, f"{self.main}:{self.main}")
            self.log(f"{self.main} опубликован в {self.remote}")
            for rec in self.ledger.all("merged"):
                ref = f"{self.remote}/{self.branch(rec['plan'])}"
                if gitx.sha(self.root, ref) and gitx.is_ancestor(self.root, ref, self.main):
                    gitx.git(self.root, "push", self.remote, "--delete", self.branch(rec["plan"]), check=False)
        if self.remote_tags is None:
            self.fetch_remote_tags()
        for tag in self.unpublished_tags():
            gitx.git(self.root, "push", self.remote, f"refs/tags/{tag}")
            self.remote_tags.add(tag)
            self.save_remote_tags()
            self.ledger.add("tag_pushed", tag=tag)
            self.log(f"тег {tag} опубликован")
        self.history(st.plan or st.milestone, "publish", "ok")

    def do_tag(self, st: State) -> None:
        m = next(m for m in self.cfg.milestones if m.id == st.milestone)
        gitx.git(self.root, "tag", "-a", f"{m.id}-done", "-m", f"{m.id}: {m.title}", self.main)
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
