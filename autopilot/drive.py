#!/usr/bin/env python3
"""Автопилот: Claude пишет код, Codex ревьюит. Команды — python3 autopilot/drive.py --help."""
from __future__ import annotations

import argparse
import datetime
import json
import os
import shutil
import signal
import subprocess
import sys
from pathlib import Path

sys.dont_write_bytecode = True   # без __pycache__ в рабочем дереве: грязное дерево ломает приёмку
sys.path.insert(0, str(Path(__file__).resolve().parent))

from ap import agents, gitx, plan as planmod, proc  # noqa: E402
from ap.config import ConfigError, load  # noqa: E402
from ap.driver import ERROR, OWNER, Blocked, Driver, read_kv  # noqa: E402
from ap.ledger import Ledger  # noqa: E402

ORCA_DEFAULT = "/Applications/Orca.app/Contents/Resources/bin/orca"


def main_root() -> Path:
    """Основной каталог репозитория (а не worktree дорожки): там autopilot.toml и .autopilot/."""
    if os.environ.get("AUTOPILOT_ROOT"):
        return Path(os.environ["AUTOPILOT_ROOT"]).resolve()
    common = gitx.git(Path.cwd(), "rev-parse", "--path-format=absolute", "--git-common-dir")
    return Path(common).parent


def driver() -> Driver:
    return Driver(load(main_root()))


# --- запуск и остановка ---------------------------------------------------------------------------
def cmd_run(args) -> int:
    d = driver()

    def on_signal(signum, _frame):
        # только событие: сессии гасит поток-сторож, ожидания и run_group выходят по событию сами,
        # а исключение из обработчика могло бы прервать регистрацию только что запущенной группы
        proc.STOP_EVENT.set()

    try:
        with proc.single(d.state / "drive.lock"):
            proc.stop_on_event(grace=5, hard_exit_after=float(os.environ.get("AUTOPILOT_HARD_EXIT_SEC", "60")),
                               on_hard_exit=lambda: d.log("остановка: драйвер не вышел сам (git/сеть) — аварийный выход"))
            signal.signal(signal.SIGTERM, on_signal)
            signal.signal(signal.SIGHUP, on_signal)
            caff = None
            if sys.platform == "darwin" and shutil.which("caffeinate") and not os.environ.get("AUTOPILOT_NO_CAFFEINATE"):
                caff = subprocess.Popen(["caffeinate", "-dims", "-w", str(os.getpid())], stdout=subprocess.DEVNULL,
                                        stderr=subprocess.DEVNULL)
            (d.state / "STOP").unlink(missing_ok=True)   # запуск владельцем отменяет прошлую просьбу остановиться
            try:
                d.log(f"драйвер запущен (PID {os.getpid()})")
                return d.run(once=args.once, max_steps=args.max_steps)
            except SystemExit:
                d.log("получен сигнал — драйвер остановлен, сессия прервана")
                return ERROR
            finally:   # уборка — только владельцем lock и до его освобождения
                proc.stop_running()
                (d.state / "LIMIT").unlink(missing_ok=True)
                if caff:
                    caff.terminate()
    except proc.LockBusy as e:
        print(e, file=sys.stderr)
        return ERROR


def cmd_start(args) -> int:
    d = driver()
    holder = proc.lock_holder(d.state / "drive.lock")
    if holder:
        print(f"драйвер уже запущен (PID {holder})")
        return 0
    (d.state / "STOP").unlink(missing_ok=True)
    with open(d.state / "console.log", "a", encoding="utf-8") as console:
        p = subprocess.Popen([sys.executable, str(Path(__file__).resolve()), "run", "--max-steps", str(args.max_steps)],
                             cwd=d.root, stdin=subprocess.DEVNULL, stdout=console, stderr=subprocess.STDOUT,
                             start_new_session=True)
    print(f"драйвер запущен в фоне: PID {p.pid}; журнал {d.state / 'console.log'}; панель — make ap-dashboard; "
          f"остановить после шага — make ap-stop")
    return 0


def cmd_stop(args) -> int:
    d = driver()
    (d.state / "STOP").touch()
    holder = proc.lock_holder(d.state / "drive.lock")
    if args.now and holder and holder.isdigit():
        os.kill(int(holder), signal.SIGTERM)
        print(f"драйверу PID {holder} отправлен SIGTERM: сессия остановлена группой процессов")
    else:
        print(f"STOP записан: драйвер (PID {holder}) остановится после текущего шага; до правок дождитесь, пока "
              f"make ap-status покажет «не запущен»" if holder else "драйвер не запущен")
    return 0


def cmd_resume(args) -> int:
    d = driver()
    blocked = d.state / "BLOCKED"
    if blocked.exists():
        info = read_kv(blocked)
        hist = d.state / "history"
        hist.mkdir(parents=True, exist_ok=True)
        blocked.rename(hist / f"BLOCKED-{datetime.datetime.now():%Y%m%d-%H%M%S}.md")
        c = d.counters()          # попытки — с нуля; базы задач и починок (task_base, fix_base) — сохранить
        c.pop("n", None)
        c.pop("limit_waited", None)
        d.save_counters(c)
        print(f"блокер снят ({info.get('reason', '')[:150]}), счётчики попыток сброшены")
    (d.state / "STOP").unlink(missing_ok=True)
    if args.fg:
        return cmd_run(argparse.Namespace(once=False, max_steps=args.max_steps))
    return cmd_start(args)


# --- состояние --------------------------------------------------------------------------------------
def cmd_status(args) -> int:
    d = driver()
    remote_note = ""
    if d.push:
        try:
            d.fetch_remote_tags()   # без сети — последнее известное состояние remote
        except gitx.GitError:
            remote_note = "remote недоступен: публикация тегов не проверена"
    st = d.compute()
    led = d.ledger
    info = {"state": st.step, "plan": st.plan, "task": st.task, "milestone": st.milestone, "stages": list(st.stages),
            "reason": st.reason, "need": st.need, "driver_pid": proc.lock_holder(d.state / "drive.lock"),
            "limit": (d.state / "LIMIT").exists(), "cost_usd": round(led.cost(), 2), "progress": None,
            "remote_note": remote_note}
    if st.plan and gitx.branch_exists(d.root, d.branch(st.plan)):
        text = d.plan_text(st.plan)
        if text:
            cards = [c.id for c in planmod.parse(st.plan, text).cards]
            done = d.done_tasks(st.plan)
            info["progress"] = {"done": sorted(x for x in cards if x in done), "total": len(cards),
                                "parked": sorted(led.parked(st.plan))}
    if args.json:
        print(json.dumps(info, ensure_ascii=False, indent=1))
        return 0
    print(f"Состояние: {st.label()}")
    if remote_note:
        print(f"Внимание:  {remote_note}")
    print(f"Драйвер:   {'PID ' + info['driver_pid'] if info['driver_pid'] else 'не запущен'}"
          f"{'  (ждёт usage limit)' if info['limit'] else ''}")
    if st.reason:
        print(f"Причина:   {st.reason}")
    if st.need:
        print(f"Что делать: {st.need}")
    if info["progress"]:
        pr = info["progress"]
        print(f"План:      задач {len(pr['done'])}/{pr['total']}" + (f", в парковке: {', '.join(pr['parked'])}"
                                                                     if pr["parked"] else ""))
    done = d.done_plans()
    for m in d.cfg.milestones:
        tag = gitx.tag_exists(d.root, f"{m.id}-done")
        plans = " ".join(("✓" if p.id in done else "·") + p.id for p in m.plans)
        print(f"  {'✓' if tag else ' '} {m.id} {m.title}: {plans}")
    hist = d.state / "history.tsv"
    if hist.exists():
        print("История:")
        for line in hist.read_text(encoding="utf-8").splitlines()[-10:]:
            print("  " + line.replace("\t", "  "))
    print(f"Стоимость Claude: ${info['cost_usd']}")
    return 0


# --- ответы владельца и сессий ------------------------------------------------------------------------
def cmd_reject(args) -> int:
    d = driver()
    d.ledger.add("reject", plan=args.plan, id=args.id, reason=args.reason, by=os.environ.get("AUTOPILOT_STEP", "owner"))
    print(f"отказ по {args.id} записан")
    return 0


def cmd_reopen(args) -> int:
    d = driver()
    _, rnd, _ = d.stage_status(args.plan, args.stage)
    d.ledger.add("reopen", plan=args.plan, stage=args.stage, round=rnd, extra=args.rounds, reason=args.reason)
    print(f"ревью {args.stage} плана {args.plan}: ещё {args.rounds} раунда после r{rnd}")
    return 0


def cmd_unpark(args) -> int:
    d = driver()
    d.ledger.add("unpark", plan=args.plan, task=args.task, reason=args.reason)
    c = d.counters()
    c.get("n", {}).pop(f"session:task:{args.task}", None)
    d.save_counters(c)
    print(f"{args.task} возвращена в работу; черновик (если был) — ветка parked/{args.task}")
    return 0


def cmd_answer(args) -> int:
    d = driver()
    path = d.state / "answers" / f"{args.plan}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(args.text.strip() + "\n")
    print(f"ответ записан в {path}; дальше — make ap-resume")
    return 0


def cmd_ask(args) -> int:
    """Вопрос «заказчику» (Codex): сессия зовёт сама, когда бизнес-ответа нет в документах."""
    d = driver()
    prompt = d.render("customer", plan=args.plan, question=args.question)
    out = d.state / "customer" / f"{args.plan}-{datetime.datetime.now():%Y%m%d-%H%M%S}.md"
    # читать там, откуда спрашивают (worktree плана видит решения, уже записанные в ветке), если это наш worktree
    cwd = Path.cwd()
    try:
        same = gitx.common_dir(cwd) == gitx.common_dir(d.root)
    except gitx.GitError:
        same = False
    sess = agents.run_codex(d.cfg, "customer", cwd if same else d.root, prompt, out, plan=args.plan)
    d.ledger.add("session", agent="codex", step="customer", plan=args.plan, outcome=sess.outcome, log=sess.log,
                 question=args.question)
    if sess.outcome != "ok":
        print(f"OWNER: заказчик недоступен ({sess.reason}); вопрос: {args.question}")
        return 1
    print(sess.text.strip())
    return 0


def cmd_plan_check(args) -> int:
    d = driver()
    path = Path(args.file) if args.file else (Path.cwd() / d.cfg.plan_file(args.plan))
    errs = d.plan_errors(args.plan, path.read_text(encoding="utf-8"))
    for e in errs:
        print(f"- {e}")
    print("план годен" if not errs else f"ошибок: {len(errs)}")
    return 0 if not errs else 1


def cmd_brief(args) -> int:
    d = driver()
    text = d.plan_text(args.plan) or (Path.cwd() / d.cfg.plan_file(args.plan)).read_text(encoding="utf-8")
    print(planmod.brief(planmod.parse(args.plan, text), args.task))
    return 0


def cmd_orca(args) -> int:
    """Вкладка «Автопилот» с панелью в Orca."""
    d = driver()
    orca = os.environ.get("ORCA", ORCA_DEFAULT)
    if not Path(orca).exists():
        print(f"нет {orca}: установите Orca или задайте ORCA=<путь к orca CLI>")
        return 1
    subprocess.run([orca, "repo", "add", "--path", str(d.root)], capture_output=True)
    cmd = f"python3 {d.root / 'autopilot' / 'dashboard.py'} 10"
    return subprocess.run([orca, "terminal", "create", "--worktree", f"path:{d.root}", "--title", "Автопилот",
                           "--command", cmd, "--focus"]).returncode


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)

    def add(name, fn, help_):
        s = sub.add_parser(name, help=help_)
        s.set_defaults(fn=fn)
        return s

    s = add("run", cmd_run, "цикл на переднем плане (коды: 0 — всё/STOP, 10 — ход владельца, 11 — шаг сделан, "
                             "12 — предел шагов)")
    s.add_argument("--once", action="store_true")
    s.add_argument("--max-steps", type=int, default=500)
    s = add("start", cmd_start, "цикл в фоне (отдельная сессия процессов), журнал .autopilot/console.log")
    s.add_argument("--max-steps", type=int, default=500)
    s = add("stop", cmd_stop, "остановиться после текущего шага; --now — сразу")
    s.add_argument("--now", action="store_true")
    s = add("resume", cmd_resume, "снять BLOCKED, сбросить счётчики, запустить в фоне (--fg — на переднем плане)")
    s.add_argument("--fg", action="store_true")
    s.add_argument("--max-steps", type=int, default=500)
    s = add("status", cmd_status, "состояние, следующий шаг, причина, история, стоимость")
    s.add_argument("--json", action="store_true")
    s = add("reject", cmd_reject, "отказ по находке ревью (сессия fix или владелец)")
    s.add_argument("plan")
    s.add_argument("id")
    s.add_argument("--reason", required=True)
    s = add("reopen", cmd_reopen, "дать ревью ещё раунды после «не сошлось»")
    s.add_argument("plan")
    s.add_argument("stage")
    s.add_argument("--rounds", type=int, default=2)
    s.add_argument("--reason", required=True)
    s = add("unpark", cmd_unpark, "вернуть припаркованную задачу")
    s.add_argument("plan")
    s.add_argument("task")
    s.add_argument("--reason", required=True)
    s = add("answer", cmd_answer, "ответ владельца в .autopilot/answers/<план>.md")
    s.add_argument("plan")
    s.add_argument("text")
    s = add("ask", cmd_ask, "вопрос «заказчику» (Codex) из сессии")
    s.add_argument("--plan", required=True)
    s.add_argument("question")
    s = add("plan-check", cmd_plan_check, "проверить формат плана")
    s.add_argument("plan")
    s.add_argument("--file")
    s = add("brief", cmd_brief, "бриф одной задачи: шапка + Interfaces + карточка")
    s.add_argument("plan")
    s.add_argument("task")
    add("orca", cmd_orca, "открыть вкладку с панелью в Orca")
    args = ap.parse_args()
    try:
        return args.fn(args)
    except ConfigError as e:
        print(f"autopilot.toml: {e}", file=sys.stderr)
        return ERROR
    except Blocked as e:
        print(f"{e.reason}: {e.need}", file=sys.stderr)
        return OWNER


if __name__ == "__main__":
    sys.exit(main())
