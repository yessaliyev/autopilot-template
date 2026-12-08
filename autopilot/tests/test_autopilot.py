"""Самотесты автопилота: разбор плана и ревью + сквозные сценарии на временном репозитории
с фейковыми claude / codex / gh. Запуск: make autopilot-test (python3 -m unittest discover -s autopilot/tests -t .)."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
ENGINE = HERE.parent
sys.path.insert(0, str(ENGINE))

from ap import agents, plan as planmod  # noqa: E402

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

    def test_verdict(self):
        self.assertEqual(agents.verdict("VERDICT: passed"), "passed")
        self.assertEqual(agents.verdict("вступление\n**VERDICT: blockers**\nBLOCKER A-1: x — f:1"), "blockers")
        self.assertEqual(agents.verdict("BLOCKER A-1: x — f:1"), "blockers")
        self.assertIsNone(agents.verdict("Looks good"))
        self.assertIsNone(agents.verdict("VERDICT: maybe"))
        text = "VERDICT: blockers\nBLOCKER P-r2-1 [repeat]: x — f:1\nBLOCKER P-r2-2: y — f:2\nNOTE: z"
        self.assertEqual(agents.blockers(text), ["P-r2-1", "P-r2-2"])
        self.assertEqual(agents.repeats(text), 1)
        self.assertEqual(agents.owner_line("работал\nOWNER: что делать?"), "что делать?")
        self.assertIsNone(agents.owner_line("OWNER: старое\nпотом ещё строка"))


TOML = """
[project]
name = "toy"
main_branch = "main"

[ci]
mode = "{ci}"
local_command = "test ! -e RED"

[git]
push = {push}

[review]
max_rounds = {rounds}
max_repeats = 2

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


def sh(cwd, *cmd, check=True):
    return subprocess.run(cmd, cwd=cwd, check=check, capture_output=True, text=True)


class E2E(unittest.TestCase):
    """Полный цикл драйвера на временном репозитории (worktree рядом, в том же tmp)."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="ap-e2e-"))
        self.proj = self.tmp / "toy"
        self.fake_state = self.tmp / "fake"

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def make(self, scenario: dict, ci="local", push=False, rounds=3):
        p = self.proj
        p.mkdir()
        shutil.copytree(ENGINE, p / "autopilot", ignore=shutil.ignore_patterns("__pycache__"))
        (p / "autopilot.toml").write_text(TOML.format(ci=ci, push=str(push).lower(), rounds=rounds))
        (p / "docs" / "autopilot").mkdir(parents=True)
        (p / "docs" / "spec.md").write_text("# Спека\n")
        (p / "docs" / "autopilot" / "norms.md").write_text("- тесты обязательны\n")
        (p / ".gitignore").write_text(".autopilot/\n")
        sh(p, "git", "init", "-q", "-b", "main")
        sh(p, "git", "config", "user.name", "Test")
        sh(p, "git", "config", "user.email", "test@example.invalid")
        sh(p, "git", "add", "-A")
        sh(p, "git", "commit", "-q", "-m", "init")
        sh(p, "git", "tag", "-a", "M0-done", "-m", "M0")
        if push:
            origin = self.tmp / "origin.git"
            sh(self.tmp, "git", "init", "-q", "--bare", "-b", "main", str(origin))
            sh(p, "git", "remote", "add", "origin", str(origin))
            sh(p, "git", "push", "-q", "origin", "main")
        self.scenario = self.tmp / "scenario.json"
        self.set_scenario(scenario)

    def set_scenario(self, scenario: dict):
        self.scenario.write_text(json.dumps(scenario))

    def env(self):
        e = dict(os.environ)
        e.update({"PATH": f"{HERE / 'fakes'}:{e['PATH']}", "FAKE_STATE": str(self.fake_state),
                  "FAKE_SCENARIO": str(self.scenario), "AUTOPILOT_NO_CAFFEINATE": "1", "AUTOPILOT_NO_NOTIFY": "1",
                  "AUTOPILOT_RETRY_SEC": "0", "AUTOPILOT_LIMIT_WAIT_SEC": "0", "AUTOPILOT_CI_POLL_SEC": "0",
                  "GIT_AUTHOR_NAME": "Test", "GIT_AUTHOR_EMAIL": "test@example.invalid",
                  "GIT_COMMITTER_NAME": "Test", "GIT_COMMITTER_EMAIL": "test@example.invalid"})
        for k in ("AUTOPILOT_ROOT", "AUTOPILOT", "AUTOPILOT_STEP", "CLAUDE_CONFIG_DIR"):
            e.pop(k, None)
        return e

    def drive(self, *args) -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, "autopilot/drive.py", *args], cwd=self.proj, env=self.env(),
                              capture_output=True, text=True, timeout=300)

    def run_all(self, expect=0):
        r = self.drive("run", "--max-steps", "120")
        self.assertEqual(r.returncode, expect, r.stdout[-3000:] + r.stderr[-2000:])
        return r

    def ledger(self, kind=None):
        path = self.proj / ".autopilot" / "ledger.jsonl"
        recs = [json.loads(x) for x in path.read_text().splitlines()] if path.exists() else []
        return [r for r in recs if kind is None or r["kind"] == kind]

    def blocked(self) -> dict:
        path = self.proj / ".autopilot" / "BLOCKED"
        self.assertTrue(path.exists(), "ожидался BLOCKED")
        return dict(line.split(": ", 1) for line in path.read_text().splitlines() if ": " in line)

    def log(self, ref="main"):
        return sh(self.proj, "git", "log", "--format=%B", ref).stdout

    def assert_all_done(self):
        log = self.log()
        self.assertIn("Plan-Done: M1-P1", log)
        self.assertIn("Plan-Done: M2-P1", log)
        tags = sh(self.proj, "git", "tag").stdout.split()
        self.assertIn("M1-done", tags)
        self.assertIn("M2-done", tags)
        self.assertFalse((self.proj / "docs" / "plans" / "M1-P1.md").exists(), "план удаляется при мерже")
        for t in ("M1-P1-T01", "M1-P1-T02", "M2-P1-T01", "M2-P1-T02"):
            self.assertIn(f"Task: {t}", log)

    # --- сценарии ----------------------------------------------------------------------------------
    def test_happy_path_with_review_round(self):
        self.make({"codex": {"review-review": ["blockers", "passed"]}})
        self.run_all()
        self.assert_all_done()
        reviews = [r for r in self.ledger("review") if r["plan"] == "M1-P1" and r["stage"] == "review"]
        self.assertEqual([r["verdict"] for r in reviews], ["blockers", "passed"])
        self.assertEqual(reviews[0]["blockers"], ["M1-P1-review-r1-1"])
        self.assertIn("Fix: M1-P1-review-r1-1", self.log())
        # раунд 2 — инкрементальный: база = SHA первого ревью
        self.assertEqual(reviews[1]["base"], reviews[0]["sha"])
        argv = [json.loads(x) for x in (self.fake_state / "claude-argv.log").read_text().splitlines()]
        self.assertTrue(all("-p" in a and "Bash(git push:*)" in a and "Bash(gh:*)" in a for a in argv))
        self.assertTrue(all("bypassPermissions" in a and "--no-session-persistence" in a for a in argv))
        self.assertTrue(all(a[a.index("--model") + 1] == "claude-opus-5-5" for a in argv))
        cargv = [json.loads(x) for x in (self.fake_state / "codex-argv.log").read_text().splitlines()]
        self.assertTrue(all(a[a.index("-m") + 1] == "gpt-6.1-sol" for a in cargv))
        st = self.drive("status", "--json")
        self.assertEqual(json.loads(st.stdout)["state"], "done")

    def test_red_ci_then_fix_ci(self):
        self.make({"claude": {"task:M1-P1-T01": ["red"]}})
        self.run_all()
        self.assert_all_done()
        ci = [r["ok"] for r in self.ledger("ci") if r["plan"] == "M1-P1"]
        self.assertEqual(ci[:2], [False, True])

    def test_review_stuck_then_reopen(self):
        self.make({"codex": {"review-review": ["blockers", "repeat", "repeat", "passed"]}}, rounds=5)
        self.run_all(expect=10)
        b = self.blocked()
        self.assertEqual(b["kind"], "review_stuck")
        self.drive("reopen", "M1-P1", "review", "--reason", "попробуй иначе")
        self.drive("answer", "M1-P1", "чини через вариант b")
        r = self.drive("resume", "--fg", "--max-steps", "120")
        self.assertEqual(r.returncode, 0, r.stdout[-3000:] + r.stderr[-2000:])
        self.assert_all_done()
        self.assertTrue(list((self.proj / ".autopilot" / "answers" / "archive").glob("M1-P1-*.md")))

    def test_owner_question_then_answer(self):
        self.make({"claude": {"plan": ["owner"]}})
        self.run_all(expect=10)
        self.assertEqual(self.blocked()["kind"], "owner_question")
        self.drive("answer", "M1-P1", "формат: Привет, <имя>")
        r = self.drive("resume", "--fg", "--max-steps", "120")
        self.assertEqual(r.returncode, 0, r.stdout[-3000:])
        self.assert_all_done()

    def test_task_park_then_unpark(self):
        self.make({"claude": {"task:M1-P1-T01": ["noop", "noop", "noop"]}})
        self.run_all(expect=10)
        self.assertEqual(self.blocked()["kind"], "parked")
        self.assertEqual([r["task"] for r in self.ledger("park")], ["M1-P1-T01"])
        self.drive("unpark", "M1-P1", "M1-P1-T01", "--reason", "повтор")
        r = self.drive("resume", "--fg", "--max-steps", "120")
        self.assertEqual(r.returncode, 0, r.stdout[-3000:])
        self.assert_all_done()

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

    def test_codex_garbage_retried(self):
        self.make({"codex": {"review-plan": ["garbage", "passed"]}})
        self.run_all()
        self.assert_all_done()

    def test_plan_review_fix_plan(self):
        self.make({"codex": {"review-plan": ["blockers", "passed"]}})
        self.run_all()
        self.assert_all_done()
        self.assertIn("Fix: M1-P1-plan-r1-1", self.log())

    def test_fix_by_reject(self):
        self.make({"codex": {"review-review": ["blockers", "passed"]}, "claude": {"fix": ["reject"]}})
        self.run_all()
        self.assert_all_done()
        exc = (self.proj / "docs" / "review-exceptions.md").read_text()
        self.assertIn("M1-P1-review-r1-1", exc)

    def test_stop_file(self):
        self.make({})
        (self.proj / ".autopilot").mkdir()
        (self.proj / ".autopilot" / "STOP").touch()
        self.run_all(expect=0)
        self.assertNotIn("Plan-Done", self.log())

    def test_interactive_milestone_blocks(self):
        self.make({})
        sh(self.proj, "git", "tag", "-d", "M0-done")
        self.run_all(expect=10)
        self.assertEqual(self.blocked()["kind"], "interactive")

    def test_github_ci_with_rerun(self):
        self.make({"gh": {"runs": ["failure", "success"]}}, ci="github", push=True)
        self.run_all()
        self.assert_all_done()
        calls = [json.loads(x) for x in (self.fake_state / "gh-argv.log").read_text().splitlines()]
        self.assertTrue(any(c[:2] == ["run", "rerun"] for c in calls))
        origin_log = sh(self.tmp / "origin.git", "git", "log", "--format=%B", "main").stdout
        self.assertIn("Plan-Done: M2-P1", origin_log)


if __name__ == "__main__":
    unittest.main()
