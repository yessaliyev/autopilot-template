#!/usr/bin/env python3
"""Панель автопилота для терминала (вкладка Orca): только читает. python3 autopilot/dashboard.py [сек] [--once]."""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

sys.dont_write_bytecode = True   # без __pycache__ в рабочем дереве: грязное дерево ломает приёмку
sys.path.insert(0, str(Path(__file__).resolve().parent))

from ap import gitx, plan as planmod, proc  # noqa: E402
from ap.config import load  # noqa: E402
from ap.driver import Driver, read_kv  # noqa: E402

BOLD, DIM, RED, GREEN, YELLOW, RESET = "\033[1m", "\033[2m", "\033[31m", "\033[32m", "\033[33m", "\033[0m"


def root() -> Path:
    common = gitx.git(Path.cwd(), "rev-parse", "--path-format=absolute", "--git-common-dir")
    return Path(os.environ.get("AUTOPILOT_ROOT") or Path(common).parent)


def last_actions(state: Path, n: int = 8) -> tuple[str, list[str]]:
    logs = sorted((state / "log").glob("*.jsonl"), key=lambda p: p.stat().st_mtime) if (state / "log").exists() else []
    if not logs:
        return "", []
    log = logs[-1]
    acts = []
    for line in log.read_text(encoding="utf-8", errors="replace").splitlines()[-400:]:
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        msg = rec.get("message") or {}
        for part in msg.get("content") or [] if isinstance(msg, dict) else []:
            if isinstance(part, dict) and part.get("type") == "tool_use":
                inp = part.get("input") or {}
                what = inp.get("command") or inp.get("file_path") or inp.get("pattern") or inp.get("description") or ""
                acts.append(f"{part.get('name')}: {' '.join(str(what).split())[:110]}")
    age = int(time.time() - log.stat().st_mtime)
    return f"{log.name} (обновлён {age // 60} мин {age % 60} с назад)", acts[-n:]


def frame() -> str:
    cfg = load(root())
    d = Driver(cfg)
    note = ""
    if d.push and not (d.state / "remote-tags.json").exists():
        try:
            d.fetch_remote_tags()
        except Exception:   # noqa: BLE001 — панель не падает из-за сети
            note = "remote недоступен: публикация тегов не проверена"
    st = d.compute()
    out = [f"{BOLD}Автопилот · {cfg.project['name'] or cfg.root.name}{RESET}   {time.strftime('%H:%M:%S')}"]
    pid = proc.lock_holder(d.state / "drive.lock")
    out.append(f"Драйвер: {GREEN + 'PID ' + pid + RESET if pid else DIM + 'не запущен' + RESET}"
               + (f"  {YELLOW}ждёт usage limit{RESET}" if (d.state / 'LIMIT').exists() else ""))
    color = RED if st.step in ("blocked", "owner") else GREEN
    out.append(f"Состояние: {color}{st.label()}{RESET}")
    if note:
        out.append(f"{YELLOW}{note}{RESET}")
    if (d.state / "BLOCKED").exists():
        b = read_kv(d.state / "BLOCKED")
        out.append(f"{RED}BLOCKED{RESET} {b.get('reason', '')}")
        out.append(f"  что делать: {b.get('need', '')}")
    elif st.need:
        out.append(f"  что делать: {st.need}")
    if st.plan and gitx.branch_exists(d.root, d.branch(st.plan)):
        text = d.plan_text(st.plan)
        if text:
            cards = planmod.parse(st.plan, text).cards
            done, parked = d.done_tasks(st.plan), d.ledger.parked(st.plan)
            marks = " ".join((GREEN + "✓" if c.id in done else YELLOW + "P" if c.id in parked else DIM + "·")
                             + RESET + c.id.rsplit("-", 1)[-1] for c in cards)
            out.append(f"План {st.plan}: {marks}")
    done = d.done_plans()
    out.append("")
    for m in cfg.milestones:
        tag = gitx.tag_exists(d.root, f"{m.id}-done")
        n = sum(1 for p in m.plans if p.id in done)
        out.append(f"  {GREEN + '✓' + RESET if tag else ' '} {m.id:<5} {m.title[:40]:<40} {n}/{len(m.plans)}")
    name, acts = last_actions(d.state)
    if name:
        out.append(f"\n{BOLD}Сессия{RESET} {DIM}{name}{RESET}")
        out += [f"  {a}" for a in acts]
    hist = d.state / "history.tsv"
    if hist.exists():
        out.append(f"\n{BOLD}История{RESET}")
        out += [f"  {DIM}{x.replace(chr(9), '  ')}{RESET}" for x in hist.read_text(encoding="utf-8").splitlines()[-8:]]
    out.append(f"\nСтоимость Claude: ${d.ledger.cost():.2f}")
    return "\n".join(out)


def main() -> int:
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    interval = int(args[0]) if args else 10
    once = "--once" in sys.argv
    me = Path(__file__)
    mtime = me.stat().st_mtime
    while True:
        try:
            text = frame()
        except Exception as e:  # noqa: BLE001 — панель не должна падать
            text = f"панель: {e}"
        print(text if once else "\033[2J\033[H" + text, flush=True)
        if once:
            return 0
        time.sleep(interval)
        if me.stat().st_mtime != mtime:   # правка панели — перезапуск на лету
            os.execv(sys.executable, [sys.executable, *sys.argv])


if __name__ == "__main__":
    sys.exit(main())
