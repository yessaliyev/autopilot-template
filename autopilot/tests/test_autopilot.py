"""Самотесты автопилота: разбор плана, ревью и конфига; сквозные сценарии на временном репозитории
с фейковыми claude / codex / gh; установка install.sh. Запуск: make ap-test."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
ENGINE = HERE.parent
TEMPLATE = ENGINE.parent            # корень шаблона (есть install.sh) или корень проекта (его нет)
sys.path.insert(0, str(ENGINE))

from ap import agents, config, plan as planmod, proc  # noqa: E402

PLAN = """# M1-P1 — тест
Цель: x

## Interfaces
def f() -> int

## Tasks
### M1-P1-T01 — Первая
Depends: —
Files:
- create a.py
Accept: `make verify`

### M1-P1-T02 — Вторая
Depends: M1-P1-T01
Files:
- create b.py
Accept: `make verify`
"""

GIT_ENV = {"GIT_AUTHOR_NAME": "Test", "GIT_AUTHOR_EMAIL": "test@example.invalid",
           "GIT_COMMITTER_NAME": "Test", "GIT_COMMITTER_EMAIL": "test@example.invalid"}


class Units(unittest.TestCase):
    def test_plan_ok(self):
        self.assertEqual(planmod.check("M1-P1", PLAN), [])
        p = planmod.parse("M1-P1", PLAN)
        self.assertEqual([c.id for c in p.cards], ["M1-P1-T01", "M1-P1-T02"])
        self.assertEqual(p.card("M1-P1-T02").depends, ["M1-P1-T01"])
        self.assertIn("def f() -> int", planmod.brief(p, "M1-P1-T02"))

    def test_plan_errors(self):
        bad = PLAN.replace("Accept: `make verify`\n\n###", "\n###").replace("Depends: M1-P1-T01", "Depends: M1-P1-T09")
        errs = planmod.check("M1-P1", bad)
        self.assertTrue(any("Accept" in e for e in errs), errs)
        self.assertTrue(any("T09" in e for e in errs), errs)
        cyc = PLAN.replace("### M1-P1-T01 — Первая\nDepends: —", "### M1-P1-T01 — Первая\nDepends: M1-P1-T02")
        self.assertIn("зависимости карточек образуют цикл", planmod.check("M1-P1", cyc))
        self.assertTrue(planmod.check("M1-P1", "# M1-P1 — x\n"))

    def test_plan_field_values(self):
        typo = PLAN.replace("Depends: M1-P1-T01", "Depends: M1-P1-T0l")
        self.assertTrue(any("Depends" in e for e in planmod.check("M1-P1", typo)))
        empty = PLAN.replace("Files:\n- create a.py\nAccept: `make verify`", "Files:\nAccept: ``")
        errs = planmod.check("M1-P1", empty)
        self.assertTrue(any("Files" in e for e in errs), errs)
        self.assertTrue(any("Accept" in e for e in errs), errs)
        # «-» без операции и пути; пустой Accept не захватывает следующее поле
        dash = PLAN.replace("Files:\n- create a.py\nAccept: `make verify`", "Files:\n-\nAccept:\nDecisions: x")
        errs = planmod.check("M1-P1", dash)
        self.assertTrue(any("Files" in e for e in errs), errs)
        self.assertTrue(any("Accept" in e for e in errs), errs)

    def test_verdict(self):
        self.assertEqual(agents.verdict("VERDICT: passed"), "passed")
        self.assertEqual(agents.verdict("вступление\n**VERDICT: blockers**\nBLOCKER A-1: x — f:1"), "blockers")
        self.assertEqual(agents.verdict("BLOCKER A-1: x — f:1"), "blockers")
        self.assertIsNone(agents.verdict("Looks good"))
        self.assertIsNone(agents.verdict("VERDICT: maybe"))
        self.assertIsNone(agents.verdict("VERDICT: passed\nBLOCKER A-1: x — f:1"), "passed с блокером — невалидно")
        self.assertIsNone(agents.verdict("VERDICT: blockers\nNOTE: x"), "blockers без id — невалидно")
        self.assertIsNone(agents.verdict("VERDICT: blockers\nBLOCKER A-1: x\nBLOCKER A-1: y"), "повтор id")
        text = "VERDICT: blockers\nBLOCKER P-r2-1 [repeat]: x — f:1\nBLOCKER P-r2-2: y — f:2\nNOTE: z"
        self.assertEqual(agents.blockers(text), ["P-r2-1", "P-r2-2"])
        self.assertEqual(agents.repeats(text), 1)
        self.assertEqual(agents.owner_line("работал\nOWNER: что делать?"), "что делать?")
        self.assertIsNone(agents.owner_line("OWNER: старое\nпотом ещё строка"))

    def test_config_kinds(self):
        for kinds in (["plan"], ["review", "review"], [], ["Review!"]):
            with self.assertRaises(config.ConfigError, msg=kinds):
                config.Config(Path("/tmp"), {"review": {"kinds": kinds}})
        with self.assertRaises(config.ConfigError):
            config.Config(Path("/tmp"), {"ci": {"mode": "github"}, "git": {"push": False}})
        config.Config(Path("/tmp"), {"review": {"kinds": ["review", "review-arch"]}})
        with self.assertRaises(config.ConfigError, msg="устаревший ci.workflow не теряется молча"):
            config.Config(Path("/tmp"), {"ci": {"workflow": "release.yml"}})


class Groups(unittest.TestCase):
    """stop_recorded: своя группа (метка AUTOPILOT_GROUP) гасится, чужая с тем же видом записи — нет."""

    def test_own_group_stopped_foreign_kept(self):
        state = Path(tempfile.mkdtemp(prefix="ap-pg-"))
        try:
            (state / "pgids").mkdir()
            code = "import time; time.sleep(60)"
            own = subprocess.Popen([sys.executable, "-c", code], start_new_session=True,
                                   env={**os.environ, "AUTOPILOT_GROUP": "tok-own"})
            foreign = subprocess.Popen([sys.executable, "-c", code], start_new_session=True,
                                       env={k: v for k, v in os.environ.items() if k != "AUTOPILOT_GROUP"})
            time.sleep(0.5)
            (state / "pgids" / str(own.pid)).write_text("tok-own")
            (state / "pgids" / str(foreign.pid)).write_text("tok-lost")   # PGID достался чужой группе
            notes = proc.stop_recorded(state)
            self.assertIsNotNone(own.wait(timeout=20))
            self.assertIsNone(foreign.poll(), "чужая группа не тронута")
            self.assertTrue(any(str(foreign.pid) in n for n in notes), notes)
            self.assertEqual(list((state / "pgids").iterdir()), [])
            # метка в argv, а не в окружении, — не подтверждение
            fake = subprocess.Popen([sys.executable, "-c", code, "AUTOPILOT_GROUP=tok-argv"], start_new_session=True,
                                    env={k: v for k, v in os.environ.items() if k != "AUTOPILOT_GROUP"})
            time.sleep(0.5)
            self.assertFalse(proc._has_token(fake.pid, "tok-argv"))
            fake.kill()
            fake.wait()
        finally:
            for p in (own, foreign):
                p.kill()
                p.wait()
            shutil.rmtree(state, ignore_errors=True)


TOML = """
[project]
name = "toy"
main_branch = "main"

[ci]
mode = "{ci}"
local_command = "test ! -e RED"
workflows = {workflows}

[git]
push = {push}

[review]
max_rounds = {rounds}
max_repeats = 2
kinds = {kinds}

[[milestones]]
id = "M0"
title = "Фундамент"
interactive = true

[[milestones]]
id = "M1"
title = "Первая"
[[milestones.plans]]
id = "M1-P1"
title = "План один"
goal = "сделать раз"
criteria = ["M1-01: раз"]

[[milestones]]
id = "M2"
title = "Вторая"
[[milestones.plans]]
id = "M2-P1"
title = "План два"
goal = "сделать два"
"""


def sh(cwd, *cmd, check=True, env=None):
    return subprocess.run(cmd, cwd=cwd, check=check, capture_output=True, text=True,
                          env={**os.environ, **GIT_ENV, **(env or {})})


class E2E(unittest.TestCase):
    """Полный цикл драйвера на временном репозитории (worktree рядом, в том же tmp)."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="ap-e2e-"))
        self.proj = self.tmp / "toy"
        self.fake_state = self.tmp / "fake"

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def make(self, scenario: dict, ci="local", push=False, rounds=3, kinds=("review",), workflows=()):
        p = self.proj
        p.mkdir()
        shutil.copytree(ENGINE, p / "autopilot", ignore=shutil.ignore_patterns("__pycache__"))
        (p / "autopilot.toml").write_text(TOML.format(ci=ci, push=str(push).lower(), rounds=rounds,
                                                      kinds=json.dumps(list(kinds)),
                                                      workflows=json.dumps(list(workflows))))
        (p / "docs" / "autopilot" / "steps").mkdir(parents=True)
        (p / "docs" / "spec.md").write_text("# Спека\n")
        (p / "docs" / "autopilot" / "norms.md").write_text("- тесты обязательны\n")
        for k in kinds:
            if k != "review":
                shutil.copy(ENGINE / "steps" / "review.md", p / "docs" / "autopilot" / "steps" / f"{k}.md")
        (p / ".gitignore").write_text(".autopilot/\n")
        sh(p, "git", "init", "-q", "-b", "main")
        sh(p, "git", "add", "-A")
        sh(p, "git", "commit", "-q", "-m", "init")
        sh(p, "git", "tag", "-a", "M0-done", "-m", "M0")
        if push:
            origin = self.tmp / "origin.git"
            sh(self.tmp, "git", "init", "-q", "--bare", "-b", "main", str(origin))
            sh(p, "git", "remote", "add", "origin", str(origin))
            sh(p, "git", "push", "-q", "origin", "main", "M0-done")
        self.scenario = self.tmp / "scenario.json"
        self.scenario.write_text(json.dumps(scenario))

    def env(self):
        e = dict(os.environ)
        e.update({"PATH": f"{HERE / 'fakes'}:{e['PATH']}", "FAKE_STATE": str(self.fake_state),
                  "FAKE_SCENARIO": str(self.scenario), "AUTOPILOT_NO_CAFFEINATE": "1", "AUTOPILOT_NO_NOTIFY": "1",
                  "AUTOPILOT_RETRY_SEC": "0", "AUTOPILOT_LIMIT_WAIT_SEC": "0", "AUTOPILOT_CI_POLL_SEC": "0",
                  "AUTOPILOT_CI_SETTLE_SEC": "0", **GIT_ENV})
        for k in ("AUTOPILOT_ROOT", "AUTOPILOT", "AUTOPILOT_STEP", "CLAUDE_CONFIG_DIR"):
            e.pop(k, None)
        return e

    def drive(self, *args) -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, "autopilot/drive.py", *args], cwd=self.proj, env=self.env(),
                              capture_output=True, text=True, timeout=300)

    def run_all(self, expect=0, cmd=("run", "--max-steps", "150")):
        r = self.drive(*cmd)
        self.assertEqual(r.returncode, expect, r.stdout[-3000:] + r.stderr[-2000:])
        return r

    def resume(self):
        return self.run_all(cmd=("resume", "--fg", "--max-steps", "150"))

    def ledger(self, kind=None):
        path = self.proj / ".autopilot" / "ledger.jsonl"
        recs = [json.loads(x) for x in path.read_text().splitlines()] if path.exists() else []
        return [r for r in recs if kind is None or r["kind"] == kind]

    def blocked(self) -> dict:
        path = self.proj / ".autopilot" / "BLOCKED"
        self.assertTrue(path.exists(), "ожидался BLOCKED")
        return dict(line.split(": ", 1) for line in path.read_text().splitlines() if ": " in line)

    def log(self, ref="main", cwd=None):
        return sh(cwd or self.proj, "git", "log", "--format=%B", ref).stdout

    def assert_all_done(self):
        log = self.log()
        self.assertIn("Plan-Done: M1-P1", log)
        self.assertIn("Plan-Done: M2-P1", log)
        tags = sh(self.proj, "git", "tag").stdout.split()
        self.assertIn("M1-done", tags)
        self.assertIn("M2-done", tags)
        self.assertTrue((self.proj / "docs" / "plans" / "M1-P1.md").exists(), "план остаётся в main историей")
        for t in ("M1-P1-T01", "M1-P1-T02", "M2-P1-T01", "M2-P1-T02"):
            self.assertIn(f"Task: {t}", log)
        self.assertEqual(sh(self.proj, "git", "status", "--porcelain").stdout, "", "основной каталог чистый")

    # --- основные сценарии ---------------------------------------------------------------------------
    def test_happy_path_with_review_round(self):
        self.make({"codex": {"review-review": ["blockers", "passed"]}})
        self.run_all()
        self.assert_all_done()
        reviews = [r for r in self.ledger("review") if r["plan"] == "M1-P1" and r["stage"] == "review"]
        self.assertEqual([r["verdict"] for r in reviews], ["blockers", "passed"])
        self.assertEqual(reviews[0]["blockers"], ["M1-P1-review-r1-1"])
        # Fix в отдельном абзаце перед Co-Authored-By — всё равно засчитан
        self.assertIn("Fix: M1-P1-review-r1-1", self.log())
        self.assertEqual(reviews[1]["base"], reviews[0]["sha"], "раунд 2 — инкрементальный")
        # дерево слияния = проверенное дерево ветки плана
        merge = sh(self.proj, "git", "log", "--grep", "Plan-Done: M1-P1", "--format=%H", "main").stdout.strip()
        self.assertEqual(sh(self.proj, "git", "rev-parse", f"{merge}^{{tree}}").stdout,
                         sh(self.proj, "git", "rev-parse", f"{merge}^2^{{tree}}").stdout)
        self.assertEqual(reviews[-1]["sha"], sh(self.proj, "git", "rev-parse", f"{merge}^2").stdout.strip(),
                         "passed — на SHA, который влит")
        argv = [json.loads(x) for x in (self.fake_state / "claude-argv.log").read_text().splitlines()]
        self.assertTrue(all("-p" in a and "Bash(git push:*)" in a and "Bash(gh:*)" in a for a in argv))
        self.assertTrue(all("bypassPermissions" in a and "--no-session-persistence" in a for a in argv))
        cargv = [json.loads(x) for x in (self.fake_state / "codex-argv.log").read_text().splitlines()]
        self.assertTrue(all(a[a.index("-m") + 1] == "gpt-6.1-sol" for a in cargv))
        self.assertEqual(json.loads(self.drive("status", "--json").stdout)["state"], "done")

    def test_plan_edit_after_tasks_not_rereviewed(self):
        self.make({"codex": {"review-review": ["blockers", "passed"]}, "claude": {"fix": ["plan"]}})
        self.run_all()
        self.assert_all_done()
        plan_reviews = [r for r in self.ledger("review") if r["plan"] == "M1-P1" and r["stage"] == "plan"]
        self.assertEqual(len(plan_reviews), 1, "правка плана в fix не запускает ревью плана заново")

    def test_red_ci_then_fix_ci(self):
        self.make({"claude": {"task:M1-P1-T01": ["red"]}})
        self.run_all()
        self.assert_all_done()
        ci = [r["ok"] for r in self.ledger("ci") if r["plan"] == "M1-P1"]
        self.assertEqual(ci[:2], [False, True])

    def test_review_stuck_then_reopen(self):
        self.make({"codex": {"review-review": ["blockers", "repeat", "repeat", "passed"]}}, rounds=5)
        self.run_all(expect=10)
        self.assertEqual(self.blocked()["kind"], "review_stuck")
        self.drive("reopen", "M1-P1", "review", "--reason", "попробуй иначе")
        self.drive("answer", "M1-P1", "чини через вариант b")
        self.resume()
        self.assert_all_done()
        self.assertTrue(list((self.proj / ".autopilot" / "answers" / "archive").glob("M1-P1-*.md")))

    def test_rounds_after_passed_counted_afresh(self):
        """passed → новый дифф (sync main) → блокер: обычная починка, а не review_stuck по старым раундам."""
        self.make({"codex": {"review-review": ["blockers", "blockers", "passed", "blockers", "passed"]}}, rounds=3)
        passed = lambda: any(x["verdict"] == "passed" and x["stage"] == "review" and x["plan"] == "M1-P1"  # noqa
                             for x in self.ledger("review"))
        for _ in range(40):
            if passed():
                break
            self.drive("run", "--once")
        self.assertTrue(passed())
        (self.proj / "NEWS.md").write_text("правка владельца\n")
        sh(self.proj, "git", "add", "NEWS.md")
        sh(self.proj, "git", "commit", "-q", "-m", "правка в main")
        self.run_all()
        self.assert_all_done()
        verdicts = [x["verdict"] for x in self.ledger("review") if x["plan"] == "M1-P1" and x["stage"] == "review"]
        self.assertEqual(verdicts, ["blockers", "blockers", "passed", "blockers", "passed"])

    def test_owner_question_then_answer(self):
        self.make({"claude": {"plan": ["owner"]}})
        self.run_all(expect=10)
        self.assertEqual(self.blocked()["kind"], "owner_question")
        self.drive("answer", "M1-P1", "формат: Привет, <имя>")
        self.resume()
        self.assert_all_done()

    def test_task_park_unpark_and_repark_keeps_refs(self):
        self.make({"claude": {"task:M1-P1-T01": ["noop", "noop", "noop", "noop", "noop", "noop"]}})
        self.run_all(expect=10)
        self.assertEqual(self.blocked()["kind"], "parked")
        self.drive("unpark", "M1-P1", "M1-P1-T01", "--reason", "повтор")
        self.run_all(expect=10, cmd=("resume", "--fg", "--max-steps", "150"))
        self.assertEqual(len(self.ledger("park")), 2)
        self.drive("unpark", "M1-P1", "M1-P1-T01", "--reason", "ещё раз")
        self.resume()
        self.assert_all_done()

    def test_partial_task_not_counted(self):
        self.make({"claude": {"task:M1-P1-T01": ["dirty"]}})
        self.run_all()
        self.assert_all_done()
        att = self.ledger("attempt")
        self.assertEqual([a["task"] for a in att], ["M1-P1-T01"])
        self.assertTrue(sh(self.proj, "git", "rev-parse", "--verify", att[0]["ref"]).stdout.strip())
        tasks = [r for r in self.ledger("session") if r.get("task") == "M1-P1-T01"]
        self.assertEqual(len(tasks), 2, "грязная попытка не засчитана — вторая сессия")

    def test_interrupted_dirty_task_not_accepted(self):
        """Авария посреди задачи: коммит с Task: есть, но в дереве недоделанное — попытка не принимается."""
        self.make({"claude": {"task:M1-P1-T01": ["noop"]}})
        for _ in range(10):
            if json.loads(self.drive("status", "--json").stdout)["state"] == "task":
                break
            self.drive("run", "--once")
        wt = self.tmp / "toy-plan"
        base = sh(wt, "git", "rev-parse", "HEAD").stdout.strip()
        counters = self.proj / ".autopilot" / "counters.json"
        c = json.loads(counters.read_text()) if counters.exists() else {}
        c.setdefault("task_base", {})["M1-P1-T01"] = base
        counters.write_text(json.dumps(c))
        (wt / "half.py").write_text("x = 1\n")
        with open(wt / "docs" / "plans" / "M1-P1.md", "a") as fh:
            fh.write("\nDecisions-note: правка плана задачей\n")
        sh(wt, "git", "add", "half.py", "docs/plans/M1-P1.md")
        sh(wt, "git", "commit", "-q", "-m", "половина", "-m", "Task: M1-P1-T01")
        (wt / "half.py").write_text("x = 2  # недописано\n")
        self.run_all()
        self.assert_all_done()
        att = self.ledger("attempt")
        self.assertEqual(att[0]["reason"], "грязное дерево прерванной попытки")
        sessions = [r for r in self.ledger("session") if r.get("task") == "M1-P1-T01"]
        self.assertEqual(len(sessions), 2, "noop не принят по старому Task:, понадобилась вторая сессия")

    def test_interrupted_rollback_finished(self):
        """Авария между stash и reset отката: дерево чистое, «Task:» на месте — откат всё равно доводится."""
        self.make({"claude": {"task:M1-P1-T01": ["noop"]}})
        for _ in range(10):
            if json.loads(self.drive("status", "--json").stdout)["state"] == "task":
                break
            self.drive("run", "--once")
        wt = self.tmp / "toy-plan"
        base = sh(wt, "git", "rev-parse", "HEAD").stdout.strip()
        (wt / "half.py").write_text("x = 1\n")
        sh(wt, "git", "add", "half.py")
        sh(wt, "git", "commit", "-q", "-m", "половина", "-m", "Task: M1-P1-T01")
        counters = self.proj / ".autopilot" / "counters.json"
        c = json.loads(counters.read_text()) if counters.exists() else {}
        c.setdefault("task_base", {})["M1-P1-T01"] = base
        c.setdefault("rollback", {})["M1-P1-T01"] = {"plan": "M1-P1", "base": base, "why": "тест",
                                                     "ref": "refs/autopilot/attempts/M1-P1-T01-1"}
        counters.write_text(json.dumps(c))
        self.run_all()
        self.assert_all_done()
        sessions = [r for r in self.ledger("session") if r.get("task") == "M1-P1-T01"]
        self.assertEqual(len(sessions), 2, "коммит прерванного отката не принят")

    def test_rollback_refuses_foreign_branch(self):
        """Незавершённый откат, а worktree переключён на другую ветку: не сбрасываем её — BLOCKED."""
        self.make({})
        for _ in range(10):
            if json.loads(self.drive("status", "--json").stdout)["state"] == "task":
                break
            self.drive("run", "--once")
        wt = self.tmp / "toy-plan"
        base = sh(wt, "git", "rev-parse", "HEAD").stdout.strip()
        sh(wt, "git", "switch", "-q", "-c", "owner-work")
        (wt / "mine.txt").write_text("моё\n")
        sh(wt, "git", "add", "mine.txt")
        sh(wt, "git", "commit", "-q", "-m", "работа владельца")
        mine = sh(wt, "git", "rev-parse", "HEAD").stdout.strip()
        counters = self.proj / ".autopilot" / "counters.json"
        c = json.loads(counters.read_text()) if counters.exists() else {}
        c.setdefault("rollback", {})["M1-P1-T01"] = {"plan": "M1-P1", "base": base, "why": "тест",
                                                     "ref": "refs/autopilot/attempts/M1-P1-T01-1"}
        counters.write_text(json.dumps(c))
        self.run_all(expect=10)
        self.assertEqual(self.blocked()["kind"], "git")
        self.assertEqual(sh(wt, "git", "rev-parse", "owner-work").stdout.strip(), mine, "чужая ветка не сброшена")

    def test_protected_files_reverted(self):
        self.make({"claude": {"task:M1-P1-T01": ["protect"]}})
        self.run_all()
        self.assert_all_done()
        self.assertEqual(len(self.ledger("protected")), 1)
        self.assertNotIn("взлом", (self.proj / "autopilot" / "steps" / "task.md").read_text())

    def test_limit_wait_and_session_failure(self):
        self.make({"claude": {"plan": ["limit", "fail", "ok"]}})
        self.run_all()
        self.assert_all_done()
        self.assertFalse((self.proj / ".autopilot" / "LIMIT").exists())
        outcomes = [r["outcome"] for r in self.ledger("session") if r["step"] == "plan"][:3]
        self.assertEqual(outcomes, ["limit", "fail", "ok"])

    def test_three_failures_block(self):
        self.make({"claude": {"plan": ["fail", "fail", "fail"]}})
        self.run_all(expect=10)
        self.assertIn("сбоя сессий подряд", self.blocked()["reason"])

    def test_codex_garbage_and_limits_retried(self):
        self.make({"codex": {"review-plan": ["garbage", "passed"], "review-review": ["limit", "limit", "passed"]}})
        self.run_all()
        self.assert_all_done()
        self.assertFalse((self.proj / ".autopilot" / "LIMIT").exists())

    def test_two_review_kinds_parallel(self):
        self.make({"codex": {"review-review": ["fail", "blockers", "passed"],
                             "review-review-arch": ["limit", "blockers", "passed", "passed"]}},
                  kinds=("review", "review-arch"))
        self.run_all()
        self.assert_all_done()
        stages = {r["stage"] for r in self.ledger("review")}
        self.assertEqual(stages, {"plan", "review", "review-arch"})
        json.loads((self.proj / ".autopilot" / "counters.json").read_text())

    def test_plan_review_fix_plan(self):
        self.make({"codex": {"review-plan": ["blockers", "passed"]}})
        self.run_all()
        self.assert_all_done()
        self.assertIn("Fix: M1-P1-plan-r1-1", self.log())

    def test_fix_by_reject_recorded_before_ci(self):
        self.make({"codex": {"review-review": ["blockers", "passed"]}, "claude": {"fix": ["reject"]}})
        self.run_all()
        self.assert_all_done()
        exc = (self.proj / "docs" / "review-exceptions.md").read_text()
        self.assertIn("M1-P1-review-r1-1", exc)
        rec = sh(self.proj, "git", "log", "--grep", "Autopilot: review-exceptions", "--format=%H", "main").stdout
        self.assertTrue(rec.strip(), "отказы записаны коммитом в ветке плана")

    def test_stop_file(self):
        self.make({})
        (self.proj / ".autopilot").mkdir()
        (self.proj / ".autopilot" / "STOP").touch()
        sys_env = self.env()
        r = subprocess.run([sys.executable, "-c", "import sys; sys.path.insert(0,'autopilot'); "
                            "from ap.config import load; from ap.driver import Driver; from pathlib import Path; "
                            "print(Driver(load(Path.cwd())).compute().step)"], cwd=self.proj, env=sys_env,
                           capture_output=True, text=True)
        self.assertEqual(r.stdout.strip(), "stop")
        self.run_all()   # запуск владельцем снимает STOP
        self.assert_all_done()

    def test_interactive_milestone_and_tag_off_main(self):
        self.make({})
        sh(self.proj, "git", "tag", "-d", "M0-done")
        self.run_all(expect=10)
        self.assertEqual(self.blocked()["kind"], "interactive")
        sh(self.proj, "git", "checkout", "-q", "-b", "side")
        sh(self.proj, "git", "commit", "-q", "--allow-empty", "-m", "side")
        sh(self.proj, "git", "tag", "-a", "M0-done", "-m", "M0")
        sh(self.proj, "git", "checkout", "-q", "main")
        self.run_all(expect=10, cmd=("resume", "--fg"))
        self.assertEqual(self.blocked()["kind"], "tag_off_main")

    def test_foreign_dir_at_worktree_path(self):
        self.make({})
        foreign = self.tmp / "toy-plan"
        foreign.mkdir()
        sh(foreign, "git", "init", "-q")
        (foreign / "precious.txt").write_text("не трогать")
        self.run_all(expect=10)
        self.assertEqual(self.blocked()["kind"], "git")
        self.assertEqual((foreign / "precious.txt").read_text(), "не трогать")
        self.assertEqual(sh(foreign, "git", "stash", "list").stdout, "")

    def test_push_without_remote_blocks(self):
        self.make({})
        toml = (self.proj / "autopilot.toml").read_text().replace("push = false", "push = true")
        (self.proj / "autopilot.toml").write_text(toml)
        self.run_all(expect=10)
        self.assertEqual(self.blocked()["kind"], "config")

    # --- публикация и GitHub CI ------------------------------------------------------------------
    def test_github_ci_waits_required_workflow_and_new_attempt(self):
        docs = {"databaseId": 50, "status": "completed", "conclusion": "success", "name": "docs",
                "workflowName": "docs", "attempt": 1}
        v = lambda st, concl, att: {"databaseId": 60, "status": st, "conclusion": concl, "name": "verify",  # noqa
                                    "workflowName": "verify", "attempt": att}
        lists = [[], [docs], [docs, v("in_progress", "", 1)], [docs, v("completed", "failure", 1)],
                 [docs, v("completed", "failure", 1)], [docs, v("in_progress", "", 2)],
                 [docs, v("completed", "success", 2)]]
        self.make({"gh": {"lists": lists}}, ci="github", push=True, workflows=("verify",))
        self.run_all()
        self.assert_all_done()
        calls = [json.loads(x) for x in (self.fake_state / "gh-argv.log").read_text().splitlines()]
        self.assertEqual(sum(1 for c in calls if c[:2] == ["run", "rerun"]), 1)
        ci = [r for r in self.ledger("ci") if r["plan"] == "M1-P1"]
        self.assertTrue(ci[0]["ok"], "старая красная попытка после rerun не засчитана")
        origin_log = sh(self.tmp / "origin.git", "git", "log", "--format=%B", "main").stdout
        self.assertIn("Plan-Done: M2-P1", origin_log)
        remote_tags = sh(self.tmp / "origin.git", "git", "tag").stdout.split()
        self.assertIn("M2-done", remote_tags)

    def test_github_ci_same_name_workflows_not_merged(self):
        """Два workflow с одним name: упавший с меньшим databaseId не скрыт зелёным."""
        run = lambda i, wf, concl, att=1: {"databaseId": i, "workflowDatabaseId": wf, "status": "completed",  # noqa
                                           "conclusion": concl, "name": "ci", "workflowName": "ci", "attempt": att}
        lists = [[run(80, 1, "failure"), run(81, 2, "success")], [run(80, 1, "failure", 2), run(81, 2, "success")]]
        self.make({"gh": {"lists": lists}}, ci="github", push=True)
        self.run_all()
        self.assert_all_done()
        ci = [r["ok"] for r in self.ledger("ci") if r["plan"] == "M1-P1"]
        self.assertEqual(ci[:2], [False, True])

    def test_unpublished_tag_found_without_ledger(self):
        self.make({}, push=True)
        sh(self.proj, "git", "push", "-q", "origin", ":refs/tags/M0-done")   # тег владельца не дошёл до remote
        self.run_all()
        self.assert_all_done()
        remote_tags = sh(self.tmp / "origin.git", "git", "tag").stdout.split()
        self.assertEqual(sorted(remote_tags), ["M0-done", "M1-done", "M2-done"])
        sh(self.proj, "git", "push", "-q", "origin", ":refs/tags/M1-done")
        self.assertEqual(json.loads(self.drive("status", "--json").stdout)["state"], "publish",
                         "status видит неопубликованный тег, а не done")

    def test_github_ci_red_after_rerun(self):
        red = [{"databaseId": 70, "status": "completed", "conclusion": "failure", "name": "verify",
                "workflowName": "verify", "attempt": a} for a in (1, 1, 2)]
        self.make({"gh": {"lists": [[red[0]], [red[1]], [red[2]]]}}, ci="github", push=True)
        self.run_all()
        self.assert_all_done()
        ci = [r["ok"] for r in self.ledger("ci") if r["plan"] == "M1-P1"]
        self.assertEqual(ci[:2], [False, True])

    def test_publish_after_failed_push(self):
        self.make({}, push=True)
        sh(self.proj, "git", "commit", "-q", "--allow-empty", "-m", "локальный коммит", "-m", "Plan-Done: X")
        self.run_all()
        self.assert_all_done()
        origin_log = sh(self.tmp / "origin.git", "git", "log", "--format=%s", "main").stdout
        self.assertIn("локальный коммит", origin_log)
        self.assertEqual(sh(self.proj, "git", "rev-parse", "main").stdout,
                         sh(self.tmp / "origin.git", "git", "rev-parse", "main").stdout)


@unittest.skipUnless((TEMPLATE / "install.sh").exists(), "install.sh есть только в репозитории шаблона")
class Install(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="ap-inst-"))
        self.proj = self.tmp / "proj"
        self.proj.mkdir()
        sh(self.proj, "git", "init", "-q", "-b", "main")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def install(self, target=None, check=True):
        return sh(self.tmp, "bash", str(TEMPLATE / "install.sh"), str(target or self.proj), check=check)

    def test_first_and_repeat_install(self):
        (self.proj / ".gitignore").write_text("node_modules")             # без перевода строки
        (self.proj / "Makefile").write_text("stop:\n\techo мой stop")        # своя цель stop, без перевода строки
        (self.proj / "CLAUDE.md").write_text("# Проект")
        self.install()
        self.install()
        gi = (self.proj / ".gitignore").read_text().splitlines()
        self.assertEqual(gi, ["node_modules", ".autopilot/", "__pycache__/"])
        mk = (self.proj / "Makefile").read_text()
        self.assertEqual(mk.count("-include autopilot/autopilot.mk"), 1)
        self.assertIn("echo мой stop\n", mk)
        self.assertEqual((self.proj / "CLAUDE.md").read_text().count("## Автопилот"), 1)
        self.assertTrue((self.proj / "autopilot" / "ENGINE").exists())
        self.assertTrue((self.proj / "autopilot.toml").exists())
        r = sh(self.proj, "make", "-n", "stop")
        self.assertIn("мой stop", r.stdout, "цель проекта stop не перекрыта")
        self.assertFalse(list(self.proj.rglob("__pycache__")))

    def test_refuses_foreign_autopilot_dir(self):
        (self.proj / "autopilot").mkdir()
        (self.proj / "autopilot" / "mine.py").write_text("x")
        r = self.install(check=False)
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual((self.proj / "autopilot" / "mine.py").read_text(), "x")

    def test_refuses_self_install(self):
        copy = self.tmp / "tpl"
        shutil.copytree(TEMPLATE, copy, ignore=shutil.ignore_patterns(".git", "__pycache__"))
        sh(copy, "git", "init", "-q", "-b", "main")
        r = sh(copy, "bash", str(copy / "install.sh"), ".", check=False)
        self.assertNotEqual(r.returncode, 0)
        self.assertTrue((copy / "autopilot" / "ENGINE").exists(), "исходник шаблона не удалён")
        if sys.platform == "darwin":   # регистронезависимый том: тот же каталог под другим написанием
            r = sh(self.tmp, "bash", str(copy / "install.sh"), str(self.tmp / "TPL"), check=False)
            self.assertNotEqual(r.returncode, 0)
            self.assertTrue((copy / "autopilot" / "ENGINE").exists())

    def test_refuses_engine_like_dir_without_marker(self):
        self.install()
        (self.proj / "autopilot" / "ENGINE").unlink()
        (self.proj / "autopilot" / "ap" / "config.py").write_text("# своё")
        r = self.install(check=False)
        self.assertNotEqual(r.returncode, 0, "без ENGINE каталог не заменяется, даже если похож на движок")
        self.assertEqual((self.proj / "autopilot" / "ap" / "config.py").read_text(), "# своё")

    def test_refuses_subdir(self):
        (self.proj / "sub").mkdir()
        r = self.install(self.proj / "sub", check=False)
        self.assertNotEqual(r.returncode, 0)
        self.assertFalse((self.proj / "sub" / "autopilot").exists())


if __name__ == "__main__":
    unittest.main()
