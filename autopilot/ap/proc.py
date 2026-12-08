"""Процессы: команды в своей группе с таймаутом и учётом групп, lock драйвера, уведомления, атомарная запись."""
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
import uuid
from pathlib import Path

STOP_EVENT = threading.Event()   # SIGTERM драйвера: прервать ожидания и не начинать новое
_running: dict[int, Path] = {}
_lock = threading.Lock()


class LockBusy(Exception):
    pass


def _pg_dir(state: Path) -> Path:
    d = state / "pgids"
    d.mkdir(parents=True, exist_ok=True)
    return d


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


def stop_on_event(grace: float = 5, hard_exit_after: float = 60, on_hard_exit=None) -> threading.Thread:
    """Поток-сторож: по STOP_EVENT гасит запущенные группы. Обработчик сигнала только ставит событие —
    так он не берёт _lock, который может держать прерванный им же поток. Если драйвер не вышел сам
    за hard_exit_after секунд (завис на git/сети вне run_group) — аварийный выход; lock снимет ОС."""
    def watch():
        STOP_EVENT.wait()
        stop_running(grace=grace)
        time.sleep(hard_exit_after)
        if on_hard_exit:
            with contextlib.suppress(Exception):
                on_hard_exit()
        os._exit(1)
    t = threading.Thread(target=watch, name="stop-watch", daemon=True)
    t.start()
    return t


def stop_running(grace: float = 10) -> None:
    """Остановить группы, запущенные этим процессом (все потоки)."""
    with _lock:
        groups = list(_running.items())
    for pg, rec in groups:
        stop_group(pg, grace=grace)
        rec.unlink(missing_ok=True)
    with _lock:
        for pg, _ in groups:
            _running.pop(pg, None)


def stop_recorded(state: Path) -> list[str]:
    """Группы сессий прошлого (упавшего) драйвера: state/pgids/<pgid> — остановить, если PID не переиспользован.
    Вызывать только владельцу lock драйвера."""
    d = state / "pgids"
    notes: list[str] = []
    if not d.exists():
        return notes
    for rec in d.iterdir():
        if not (rec.name.isdigit() and int(rec.name) > 1):
            rec.unlink(missing_ok=True)
            continue
        pg = int(rec.name)
        token = rec.read_text(encoding="utf-8").strip()
        members = _members(pg)
        # группа наша, только если хоть один её процесс несёт нашу метку AUTOPILOT_GROUP (наследуется потомками);
        # PGID мог достаться чужой группе — её не трогаем
        if members and token and any(_has_token(pid, token) for pid in members):
            if not stop_group(pg, grace=10):
                notes.append(f"группа процессов {pg} прошлой сессии не остановилась — повторю при следующем запуске")
                continue   # запись остаётся
        elif members:
            notes.append(f"группа процессов {pg} жива, но не подтверждена как наша — не трогаю "
                         f"(проверьте: ps -A -o pid,pgid,command | awk '$2=={pg}')")
        rec.unlink(missing_ok=True)
    return notes


def _members(pgid: int) -> list[int]:
    out = subprocess.run(("ps", "-A", "-o", "pid=,pgid="), capture_output=True, text=True).stdout
    pids = []
    for line in out.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1] == str(pgid):
            pids.append(int(parts[0]))
    return pids


def _has_token(pid: int, token: str) -> bool:
    mark = f"AUTOPILOT_GROUP={token}"
    environ = Path(f"/proc/{pid}/environ")
    if environ.exists():
        try:
            return mark.encode() in environ.read_bytes().split(b"\0")
        except OSError:
            return False
    # macOS: ps -E печатает argv и следом окружение одной строкой — смотрим только хвост после argv
    argv = subprocess.run(("ps", "-ww", "-o", "command=", "-p", str(pid)), capture_output=True, text=True).stdout.strip()
    full = subprocess.run(("ps", "-E", "-ww", "-o", "command=", "-p", str(pid)), capture_output=True,
                          text=True).stdout.strip()
    if not argv or not full.startswith(argv):
        return False
    return mark in full[len(argv):].split()


def run_group(cmd: list, cwd, stdin_text: str | None, out_path: Path, err_path: Path | None, timeout: int, env: dict,
              state: Path) -> tuple[int, bool]:
    """Команда в своей группе процессов; (код, таймаут?). err_path=None — stderr в out. Потомки, пережившие лидера,
    останавливаются. Группа учитывается файлом state/pgids/<pgid> до завершения."""
    if STOP_EVENT.is_set():
        raise SystemExit(130)
    token = uuid.uuid4().hex
    env = {**env, "AUTOPILOT_GROUP": token}   # метка группы: по ней stop_recorded узнаёт своих после аварии
    out = open(out_path, "w", encoding="utf-8")
    err = open(err_path, "w", encoding="utf-8") if err_path else None
    try:
        p = subprocess.Popen(cmd, cwd=cwd, stdin=subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
                             stdout=out, stderr=err if err else subprocess.STDOUT, text=True, env=env,
                             start_new_session=True)
        rec = _pg_dir(state) / str(p.pid)
        rec.write_text(token, encoding="utf-8")
        with _lock:
            _running[p.pid] = rec
            stopping = STOP_EVENT.is_set()   # STOP пришёл между проверкой и регистрацией: stop_running нас не видел
        if stopping:
            stop_group(p.pid, grace=5)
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
            rec.unlink(missing_ok=True)
    finally:
        out.close()
        if err:
            err.close()
    if STOP_EVENT.is_set():
        raise SystemExit(130)
    return (124 if timed else p.returncode), timed


def pause(seconds: float) -> None:
    """Сон, который прерывает остановка драйвера."""
    if STOP_EVENT.wait(seconds):
        raise SystemExit(130)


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
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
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
