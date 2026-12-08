# Работа с автопилотом: запуск, остановки, ответы

Для владельца проекта. Агенты этот файл не читают: их вход — промпт шага, который собирает драйвер.

## Запуск и остановка

| Команда | Что делает |
|---|---|
| `make ap-drive` | автопилот в фоне (отдельная сессия процессов, `caffeinate`); журнал `.autopilot/console.log` |
| `make ap-drive STEP=1` | ровно один шаг на переднем плане |
| `make ap-stop` | остановиться после текущего шага (файл `.autopilot/STOP`); команда не ждёт — смотрите `make ap-status` |
| `make ap-stop NOW=1` | сразу: SIGTERM драйверу, сессия останавливается всей группой процессов |
| `make ap-resume` | после остановки: BLOCKED → `.autopilot/history/`, счётчики с нуля, запуск в фоне |
| `make ap-status` | что происходит и что делать |

Коды `autopilot/drive.py run`: 0 — всё закрыто или STOP, 10 — ход владельца, 11 — сделан один шаг,
12 — исчерпан предел шагов за запуск (работа осталась, `make ap-drive`), 1 — ошибка.
`make ap-drive` снимает прошлую просьбу STOP.
Второй драйвер не стартует: `flock` на `.autopilot/drive.lock`.

## Остановки (BLOCKED) и что делать

Любая остановка — файл `.autopilot/BLOCKED` с полями `kind`, `reason`, `need`; уведомление macOS
(или `notify.command`); в `make ap-status` и на панели — «что делать».

| `kind` | Когда | Что сделать |
|---|---|---|
| `owner_question` | сессия закончила ответ строкой `OWNER: …` | `python3 autopilot/drive.py answer <план> "<ответ>"` → `make ap-resume`. Ответ уйдёт в промпт следующей сессии плана и в ревью |
| `review_stuck` | ревью не сошлось: `max_rounds` раундов или `max_repeats` раундов подряд с `[repeat]` | прочитать отчёт (путь в `reason`). Решение — `drive.py answer`; дать ещё раунды — `drive.py reopen <план> <вид> --reason "…"`; находка неверна — `drive.py reject <план> <ID> --reason "…"` (отклонены все находки раунда — план идёт дальше; только часть — нужен ещё `reopen`). Затем `make ap-resume` |
| `parked` | у задачи кончились попытки, зависимые задачи стоят | черновик — ветка `parked/<задача>-<n>`, логи — `.autopilot/log/`. Уточнить карточку или ответить (`drive.py answer`), вернуть — `drive.py unpark <план> <задача> --reason "…"`, `make ap-resume` |
| `verify_red` | CI красный `ci.red_in_row` раз подряд | лог — в `reason`. Починить руками в worktree плана (`../<проект>-plan`), закоммитить, `make ap-resume` |
| `interactive` | milestone с `interactive = true` | сделать руками в `main`, `git tag -a <M>-done -m "…" main`, `make ap-resume` |
| `tag_off_main` | тег `<M>-done` стоит вне истории `main` | переставить тег на `main` (команда в `need`), `make ap-resume` |
| `protected_changed` | ветка плана меняет файлы автопилота | откатить их коммитом в worktree плана, `make ap-resume` |
| `diverged` | `main` и `origin/main` разошлись | свести вручную, `make ap-resume` |
| `config`, `git`, `conflict` | нет remote при `git.push`, чужой каталог на месте worktree, конфликт `sync` | по `need`, `make ap-resume` |
| `blocked` | сбои сессий подряд, нет прогресса, исчерпан бюджет шага, git-конфликт, CI не стартовал, usage limit > 24 ч | `reason` и `need` говорят что; лог сессии — `.autopilot/log/`. Устранить, `make ap-resume` |

Ожидание usage limit — не остановка: драйвер ждёт сам (по `limit_wait_min`, до `limit_wait_max_h`),
на панели «ждёт usage limit».

## Как отвечать

- `.autopilot/answers/<план>.md` (или `drive.py answer`) — свободный текст; уходит во все промпты плана
  до первой успешной сессии, затем архивируется в `answers/archive/`.
- Бизнес-решение, которое должно жить дольше плана, — в `docs/open-questions.md` или спеку,
  коммитом в `main`.
- Отказ по находке ревью — `drive.py reject <план> <ID> --reason "…"`: ревьюер больше её не поднимет,
  отказ попадёт в `docs/review-exceptions.md` ветки плана до CI (шаг `record`).

## Ручные правки во время работы

Сначала остановите драйвер и дождитесь, пока он выйдет: `make ap-stop`, затем `make ap-status` —
«Драйвер: не запущен» (текущий шаг может идти до нескольких часов; сразу — `make ap-stop NOW=1`).

- Правка в `main`: коммит в основном каталоге, затем `make ap-drive` — драйвер вольёт `main` в ветку плана
  перед слиянием (шаг `sync`); при `git.push` сначала запушит ваш коммит (шаг `publish`).
- Правка в ветке плана: коммит в `../<проект>-plan`, затем `make ap-drive` — CI и ревью перепроверят новый дифф.
- Правки `autopilot/`, `autopilot.toml`, `docs/autopilot/steps/` — только в `main` и с `make ap-test`.
  Сессии их менять не могут: такая попытка откатывается, а ветка плана с такими изменениями не сливается
  (`protected_changed`).
- Пока драйвер работает, в основном каталоге ничего не правьте: он сливает туда планы.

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
| `counters.json`, `pgids/` | счётчики и базы попыток, незавершённые откаты; группы процессов сессий (свои гасятся при следующем запуске) |
| `remote-tags.json` | теги на remote по последней проверке (для `make ap-status` и панели) |
| `history/BLOCKED-*.md` | снятые остановки |
| `autopilot.log`, `console.log` | журнал драйвера, вывод фонового запуска |

## Стоимость

`make ap-status` показывает сумму по сессиям Claude из `ledger.jsonl` (`total_cost_usd` stream-json).
Codex стоимость не сообщает. Ориентир: задача — 1–5 $ (Opus, xhigh), план из 8 задач с ревью — 20–60 $.
Дешевле — `effort` ниже для `task`/`fix` в `[claude]`.
