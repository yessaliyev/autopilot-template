# autopilot-template

Автопилот разработки: **Claude пишет код, Codex ревьюит**, детерминированный драйвер ведёт работу
по дорожной карте от плана до слияния в `main`. Рабочее место — десктоп-приложение Orca
(вкладка с живой панелью), но драйвер от Orca не зависит и работает из любого терминала.

Шаблон — обобщение трёх боевых автопилотов, которые собрали несколько продуктов (Go/Vue/Flutter)
за месяцы непрерывной работы. Взяты механизмы, которые там выжили: маршрут в коде, свежая сессия
на шаг, ревью другим вендором, детектор несходимости, crash-only состояние.

```
autopilot.toml (дорожная карта)                         ┌──────── Codex (только чтение) ────────┐
   M1 → P1, P2 …                                        │  review-plan        review            │
        │                                               └────▲─────────────────────▲────────────┘
        ▼                                                    │ VERDICT/BLOCKER     │
  start ─► plan ──► review-plan ⇄ fix-plan ──► task × N ──► ci ⇄ fix-ci ──► review ⇄ fix ──► merge ──► tag ──► publish
           └───────────── Claude (claude -p, свежая сессия на каждый шаг) ──────────────┘   Plan-Done   M1-done  (git.push)
```

## Быстрый старт

Нужны: macOS или Linux, git, Python 3.11+, jq, [Claude Code](https://claude.ai/code), [Codex CLI](https://github.com/openai/codex).
Подготовка машины и аккаунтов — [docs/SETUP.md](docs/SETUP.md) §1.

```bash
git clone <этот репозиторий> ~/autopilot-template
cd ~/work/my-project                      # ваш git-репозиторий
~/autopilot-template/install.sh .         # движок autopilot/, autopilot.toml, Makefile include, CLAUDE.md
$EDITOR autopilot.toml docs/spec.md docs/autopilot/norms.md
make verify                               # должен быть зелёным
make ap-test                              # самотесты автопилота (фейковые claude/codex/gh)
git add -A && git commit -m "автопилот"
make ap-drive STEP=1                      # один шаг на переднем плане — пилот
make ap-drive                             # дальше в фоне
make ap-orca                              # панель во вкладке Orca (или make ap-dashboard в терминале)
```

Сначала попробуйте на игрушечном проекте: [examples/hello](examples/hello) — два плана, около часа.

## Команды

| Команда | Что делает |
|---|---|
| `make ap-status` | состояние, следующий шаг, причина остановки и что делать, прогресс, история, стоимость |
| `make ap-drive` / `make ap-drive STEP=1` | автопилот в фоне / ровно один шаг на переднем плане |
| `make ap-stop` / `make ap-stop NOW=1` | остановиться после текущего шага / сразу |
| `make ap-resume` | снять остановку (BLOCKED), сбросить счётчики, запустить в фоне |
| `make ap-dashboard` / `make ap-orca` | панель в терминале / во вкладке Orca |
| `make ap-test` | самотесты — после любой правки `autopilot/` |
| `python3 autopilot/drive.py --help` | `reject`, `reopen`, `unpark`, `answer`, `ask`, `plan-check`, `brief` |

Ответы на остановки — [docs/HOW-TO-RUN.md](docs/HOW-TO-RUN.md). Как устроено — [docs/DESIGN.md](docs/DESIGN.md).

## Что в репозитории

| Путь | Что |
|---|---|
| `autopilot/drive.py` | CLI драйвера |
| `autopilot/ap/` | движок: `driver.py` (машина состояний), `agents.py` (claude/codex), `plan.py`, `gitx.py`, `proc.py`, `ledger.py`, `config.py` |
| `autopilot/steps/*.md` | промпты шагов; проект переопределяет их в `docs/autopilot/steps/` |
| `autopilot/hooks/bash-stdin.sh` | хук сессий Claude (без него команды виснут на stdin) |
| `autopilot/dashboard.py` | панель для Orca / терминала |
| `autopilot/tests/` | самотесты с фейковыми `claude`, `codex`, `gh` |
| `autopilot/autopilot.example.toml` | все настройки с комментариями |
| `install.sh` | установка и обновление движка в проекте |
| `templates/` | `CLAUDE.md`-раздел, нормы, спека, open-questions, пример CI |
| `examples/hello` | игрушечный проект для пробного прогона |
