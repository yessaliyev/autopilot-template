# Работа с автопилотом: запуск, остановки, ответы

Для владельца проекта. Агенты этот файл не читают: их вход — промпт шага, который собирает драйвер.

## Запуск и остановка

| Команда | Что делает |
|---|---|
| `make drive` | автопилот в фоне (отдельная сессия процессов, `caffeinate`); журнал `.autopilot/console.log` |
| `make drive STEP=1` | ровно один шаг на переднем плане |
| `make stop` | остановиться после текущего шага (файл `.autopilot/STOP`) |
| `make stop NOW=1` | сразу: SIGTERM драйверу, сессия останавливается всей группой процессов |
| `make resume` | после остановки: BLOCKED → `.autopilot/history/`, счётчики с нуля, запуск в фоне |
| `make status` | что происходит и что делать |

Коды `autopilot/drive.py run`: 0 — всё закрыто или STOP, 10 — ход владельца, 11 — сделан один шаг, 1 — ошибка.
Второй драйвер не стартует: `flock` на `.autopilot/drive.lock`.

## Остановки (BLOCKED) и что делать

Любая остановка — файл `.autopilot/BLOCKED` с полями `kind`, `reason`, `need`; уведомление macOS
(или `notify.command`); в `make status` и на панели — «что делать».

| `kind` | Когда | Что сделать |
|---|---|---|
| `owner_question` | сессия закончила ответ строкой `OWNER: …` | `python3 autopilot/drive.py answer <план> "<ответ>"` → `make resume`. Ответ уйдёт в промпт следующей сессии плана и в ревью |
| `review_stuck` | ревью не сошлось: `max_rounds` раундов или `max_repeats` раундов подряд с `[repeat]` | прочитать отчёт (путь в `reason`). Решение — `drive.py answer`; дать ещё раунды — `drive.py reopen <план> <вид> --reason "…"`; находка неверна — `drive.py reject <план> <ID> --reason "…"`. Затем `make resume` |
| `parked` | у задачи кончились попытки, зависимые задачи стоят | черновик — ветка `parked/<задача>`, логи — `.autopilot/log/`. Уточнить карточку или ответить (`drive.py answer`), вернуть — `drive.py unpark <план> <задача> --reason "…"`, `make resume` |
| `verify_red` | CI красный `ci.red_in_row` раз подряд | лог — в `reason`. Починить руками в worktree плана (`../<проект>-plan`), закоммитить, `make resume` |
| `interactive` | milestone с `interactive = true` | сделать руками, `git tag -a <M>-done -m "…"`, `make resume` |
| `blocked` | сбои сессий подряд, нет прогресса, исчерпан бюджет шага, git-конфликт, CI не стартовал, usage limit > 24 ч | `reason` и `need` говорят что; лог сессии — `.autopilot/log/`. Устранить, `make resume` |

Ожидание usage limit — не остановка: драйвер ждёт сам (по `limit_wait_min`, до `limit_wait_max_h`),
на панели «ждёт usage limit».

## Как отвечать

- `.autopilot/answers/<план>.md` (или `drive.py answer`) — свободный текст; уходит во все промпты плана
  до первой успешной сессии, затем архивируется в `answers/archive/`.
- Бизнес-решение, которое должно жить дольше плана, — в `docs/open-questions.md` или спеку,
  коммитом в `main`.
- Отказ по находке ревью — `drive.py reject <план> <ID> --reason "…"`: ревьюер больше её не поднимет,
  при слиянии отказ попадёт в `docs/review-exceptions.md`.

## Ручные правки во время работы

- В основном каталоге (`main`) ничего не правьте, пока драйвер работает: он сливает туда планы.
- Нужна правка в `main` — `make stop`, правка и коммит в `main`, `make drive`: драйвер вольёт `main`
  в ветку плана перед слиянием (шаг `sync`).
- Нужна правка в ветке плана — `make stop`, коммит в `../<проект>-plan`, `make drive`.
- Правки `autopilot/` — только при остановленном драйвере и с `make autopilot-test`.

## Что где лежит (`.autopilot/`, в git не попадает)

| Путь | Что |
|---|---|
| `drive.lock` | PID драйвера |
| `BLOCKED`, `STOP`, `LIMIT` | остановка, просьба остановиться, ожидание usage limit |
| `answers/<план>.md`, `answers/archive/` | ответы владельца |
| `ledger.jsonl` | всё, что было: сессии (стоимость, лог), ревью (вердикт, блокеры, SHA), отказы, парковки, CI |
| `history.tsv` | время, план, шаг, исход, секунды |
| `log/<время>-<план>-<роль>.jsonl` | stream-json каждой сессии Claude |
| `reviews/<план>-<вид>-r<N>-<sha8>.md` | ответы Codex |
| `ci/<план>-<sha8>.log` | логи CI |
| `customer/` | ответы «заказчика» (Codex) |
| `counters.json`, `session.pgid` | счётчики попыток, группы процессов сессий |
| `history/BLOCKED-*.md` | снятые остановки |
| `autopilot.log`, `console.log` | журнал драйвера, вывод фонового запуска |

## Стоимость

`make status` показывает сумму по сессиям Claude из `ledger.jsonl` (`total_cost_usd` stream-json).
Codex стоимость не сообщает. Ориентир: задача — 1–5 $ (Opus, xhigh), план из 8 задач с ревью — 20–60 $.
Дешевле — `effort` ниже для `task`/`fix` в `[claude]`.
