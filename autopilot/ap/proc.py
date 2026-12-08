"""Процессы: команды в своей группе с таймаутом, lock драйвера, уведомления, атомарная запись."""
from __future__ import annotations

import contextlib
import fcntl
import os
import shlex
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

_running: dict[int, str] = {}
_lock = threading.Lock()


class LockBusy(Exception):
    pass


def _start_time(pid: int) -> str:
    return subprocess.run(("ps", "-o", "lstart=", "-p", str(pid)), capture_output=True, text=True).stdout.strip()


def _write_pgids(state: Path) -> None:
    with _lock:
        lines = "".join(f"{pg}\t{st}\n" for pg, st in _running.items())
    path = state / "session.pgid"
    if lines:
        path.write_text(lines, encoding="utf-8")
    else:
        path.unlink(missing_ok=True)


def stop_group(pgid: int, grace: float = 30) -> bool:
    """TERM группе процессов, ожидание, KILL; True — группы больше нет."""
    for sig, wait in ((signal.SIGTERM, grace), (signal.SIGKILL, 5)):
        try:
            os.killpg(pgid, sig)
        except (ProcessLookupError, PermissionError):
            return True
        end = time.time() + wait
        while time.time() < end:
            try:
                os.killpg(pgid, 0)
            except (ProcessLookupError, PermissionError):
                return True
            time.sleep(0.2)
    return False


def stop_running(state: Path) -> None:
    with _lock:
        groups = list(_running)
    for pg in groups:
        stop_group(pg, grace=10)
    with _lock:
        _running.clear()
    _write_pgids(state)


def stop_recorded(state: Path) -> None:
    """Группы сессий прошлого (упавшего) драйвера из session.pgid — остановить, если PID не переиспользован."""
    path = state / "session.pgid"
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        pg, _, started = line.partition("\t")
        if pg.isdigit() and int(pg) > 1 and _start_time(int(pg)) == started.strip():
            stop_group(int(pg), grace=10)
    path.unlink(missing_ok=True)


def run_group(cmd: list, cwd, stdin_text: str | None, out_path: Path, err_path: Path, timeout: int, env: dict,
              state: Path) -> tuple[int, bool]:
    """Команда в своей группе процессов; (код, таймаут?). Потомки, пережившие лидера, останавливаются."""
    with open(out_path, "w", encoding="utf-8") as out, open(err_path, "w", encoding="utf-8") as err:
        p = subprocess.Popen(cmd, cwd=cwd, stdin=subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
                             stdout=out, stderr=err, text=True, env=env, start_new_session=True)
        with _lock:
            _running[p.pid] = _start_time(p.pid)
        _write_pgids(state)
        timed = False
        try:
            p.communicate(input=stdin_text, timeout=timeout)
        except subprocess.TimeoutExpired:
            timed = True
            stop_group(p.pid)
            p.wait()
        finally:
            stop_group(p.pid, grace=5)
            with _lock:
                _running.pop(p.pid, None)
            _write_pgids(state)
    return (124 if timed else p.returncode), timed


@contextlib.contextmanager
def single(lock: Path):
    """Один драйвер на репозиторий: flock, внутри PID (его читают status и панель)."""
    lock.parent.mkdir(parents=True, exist_ok=True)
    with open(lock, "a+", encoding="utf-8") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            fh.seek(0)
            raise LockBusy(f"драйвер уже запущен (PID {fh.read().strip() or '?'})")
        fh.seek(0)
        fh.truncate()
        fh.write(f"{os.getpid()}\n")
        fh.flush()
        try:
            yield
        finally:
            fh.seek(0)
            fh.truncate()
            fcntl.flock(fh, fcntl.LOCK_UN)


def lock_holder(lock: Path) -> str | None:
    if not lock.exists():
        return None
    with open(lock, "a+", encoding="utf-8") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            fh.seek(0)
            return fh.read().strip() or "?"
        fcntl.flock(fh, fcntl.LOCK_UN)
    return None


def write_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def notify(command: str, title: str, text: str) -> None:
    cmd = command or os.environ.get("AUTOPILOT_NOTIFY_CMD", "")
    try:
        if cmd:
            subprocess.run([*shlex.split(cmd), title, text], capture_output=True, timeout=30)
        elif sys.platform == "darwin" and not os.environ.get("AUTOPILOT_NO_NOTIFY"):
            safe = lambda s: s.replace('"', "'").replace("\\", "/")[:180]  # noqa: E731
            subprocess.run(["osascript", "-e", f'display notification "{safe(text)}" with title "{safe(title)}"'],
                           capture_output=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        pass
