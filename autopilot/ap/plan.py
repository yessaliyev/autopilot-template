"""План: разбор карточек, проверка формата, бриф одной задачи.

Формат docs/plans/<PLAN>.md:

    # <PLAN> — <название>
    Цель: ...
    ## Interfaces
    <точные сигнатуры, DTO, миграции>
    ## Tasks
    ### <PLAN>-T01 — <название>
    Depends: — | <PLAN>-T01, <PLAN>-T02
    Files:
    - create path/to/file
    Tests: <таблица случаев или код теста>
    Accept: `<команда приёмки>`
    Decisions: <неочевидные решения>
"""
from __future__ import annotations

import dataclasses
import re

CARD_RE = re.compile(r"^###\s+(?P<id>\S+-T\d+)\s+[—-]+\s+(?P<title>.+?)\s*$", re.M)
FIELD_RE = re.compile(r"^(Depends|Files|Tests|Accept|Decisions):", re.M)
REQUIRED = ("Depends", "Files", "Accept")
NO_DEPS = ("—", "-", "–", "none", "нет")


@dataclasses.dataclass
class Card:
    id: str
    title: str
    body: str
    depends: list


@dataclasses.dataclass
class Plan:
    id: str
    header: str
    interfaces: str
    cards: list

    def card(self, cid: str) -> Card | None:
        return next((c for c in self.cards if c.id == cid), None)


def _section(text: str, name: str) -> str:
    m = re.search(rf"^##\s+{name}\s*$(.*?)(?=^##\s+\S|\Z)", text, re.M | re.S)
    return m.group(1).strip() if m else ""


def parse(plan_id: str, text: str) -> Plan:
    header = text.split("\n## ", 1)[0].strip()
    interfaces = _section(text, "Interfaces")
    tasks = _section(text, "Tasks")
    cards = []
    matches = list(CARD_RE.finditer(tasks))
    for i, m in enumerate(matches):
        body = tasks[m.end(): matches[i + 1].start() if i + 1 < len(matches) else len(tasks)].strip()
        dep = re.search(r"^Depends:\s*(.*)$", body, re.M)
        deps = [d for d in re.split(r"[,\s]+", dep.group(1)) if re.match(r"\S+-T\d+$", d)] if dep else []
        cards.append(Card(m.group("id"), m.group("title"), body, deps))
    return Plan(plan_id, header, interfaces, cards)


def _field_lines(body: str, field: str) -> list[str]:
    """Непустые строки поля-списка: от «<field>:» до следующего поля карточки (пустые строки не обрывают список)."""
    out, inside = [], False
    for line in body.splitlines():
        if inside and FIELD_RE.match(line):
            break
        if inside and line.strip():
            out.append(line.strip())
        if line.startswith(f"{field}:"):
            inside = True
    return out


def check(plan_id: str, text: str, max_tasks: int = 15, max_kb: int = 60) -> list[str]:
    """Ошибки формата; пусто — план годен."""
    errs = []
    if len(text.encode()) > max_kb * 1024:
        errs.append(f"план больше {max_kb} КБ")
    if not re.search(rf"^#\s+{re.escape(plan_id)}\b", text, re.M):
        errs.append(f"первая строка — «# {plan_id} — <название>»")
    p = parse(plan_id, text)
    if not p.interfaces:
        errs.append("нет раздела «## Interfaces»")
    if not p.cards:
        errs.append("нет карточек «### <PLAN>-T01 — …» в разделе «## Tasks»")
    if len(p.cards) > max_tasks:
        errs.append(f"карточек {len(p.cards)} > {max_tasks}: разбейте план")
    ids = [c.id for c in p.cards]
    if len(set(ids)) != len(ids):
        errs.append("повторяются id карточек")
    for c in p.cards:
        if not c.id.startswith(plan_id + "-T"):
            errs.append(f"{c.id}: id карточки начинается с «{plan_id}-T»")
        fields = set(FIELD_RE.findall(c.body))
        for f in REQUIRED:
            if f not in fields:
                errs.append(f"{c.id}: нет поля «{f}:»")
        dep = re.search(r"^Depends:\s*(.*)$", c.body, re.M)
        if dep:
            raw = dep.group(1).strip()
            if raw not in NO_DEPS:
                toks = [t for t in re.split(r"[,\s]+", raw) if t]
                bad = [t for t in toks if not re.fullmatch(r"\S+-T\d+", t)]
                if bad or not toks:
                    errs.append(f"{c.id}: «Depends:» — id карточек через запятую или «—», а не {', '.join(bad) or raw!r}")
        items = _field_lines(c.body, "Files")
        bad_files = [ln for ln in items if not re.fullmatch(r"-\s+(create|modify|delete)\s+\S.*", ln)]
        if "Files" in fields and (not items or bad_files):
            errs.append(f"{c.id}: «Files:» — список строк «- create|modify|delete <путь>»"
                        + (f", а не {bad_files[0]!r}" if bad_files else ""))
        acc = re.search(r"^Accept:[ \t]*(.*)$", c.body, re.M)
        if acc and not acc.group(1).strip().strip("`").strip():
            errs.append(f"{c.id}: «Accept:» — пустая команда приёмки")
        for d in c.depends:
            if d not in ids:
                errs.append(f"{c.id}: зависит от неизвестной карточки {d}")
    if not errs and _cycle(p):
        errs.append("зависимости карточек образуют цикл")
    return errs


def _cycle(p: Plan) -> bool:
    deps = {c.id: c.depends for c in p.cards}
    state: dict[str, int] = {}

    def visit(n: str) -> bool:
        if state.get(n) == 1:
            return True
        if state.get(n) == 2:
            return False
        state[n] = 1
        if any(visit(d) for d in deps.get(n, [])):
            return True
        state[n] = 2
        return False

    return any(visit(n) for n in deps)


def brief(p: Plan, cid: str) -> str:
    c = p.card(cid)
    if not c:
        raise KeyError(cid)
    return f"{p.header}\n\n## Interfaces\n{p.interfaces}\n\n## Карточка\n### {c.id} — {c.title}\n{c.body}\n"
