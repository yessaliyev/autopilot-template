# Как устроен автопилот

## 1. Принципы

1. **Маршрут — код, не модель.** Следующий шаг вычисляет детерминированный драйвер (`ap/driver.py: compute`)
   из git, `ledger.jsonl` и файлов `.autopilot/`. Модель делает ровно один шаг в свежей сессии и выходит:
   не пушит, не сливает, не выбирает следующий шаг.
2. **Crash-only.** Состояние — git (ветки, ключи в сообщениях коммитов, теги) и `.autopilot/` (журнал только
   дописывается). Любой сбой лечится повторным запуском: драйвер прерывает незавершённые merge/rebase,
   убирает остатки в stash, гасит группы процессов прошлых сессий, принимает работу, которую прошлая сессия
   закоммитила, но не успела сдать, и допубликовывает то, что не ушло в remote.
3. **Независимый взгляд.** Ревьюер — другой вендор (Codex) в режиме только чтения, в отдельном процессе.
   Он видит зафиксированный SHA, план, спеку, нормы, прошлый отчёт и отказы, но не рассуждения исполнителя.
4. **Минимальный бриф.** Исполнитель задачи получает шапку плана, `Interfaces` и одну карточку.
5. **Готово = проверено на точном SHA.** В `main` попадает ровно то дерево, которое прошло CI и все
   виды ревью: слияние — чистый `--no-ff`, без правок драйвера поверх.

## 2. Машина состояний

`compute()` возвращает первый незакрытый шаг:

```
BLOCKED? → blocked          STOP? → stop
git.push и main впереди remote / тег не опубликован → publish      (разошлись → owner diverged)
для каждого milestone по порядку:
  тег <M>-done в истории main → дальше        (тег вне main → owner tag_off_main)
  interactive → owner(interactive)
  для каждого плана без «Plan-Done: <P>» в main:
    нет ветки plan/P                            → start       (драйвер: ветка + worktree)
    нет плана или plan-check с ошибками          → plan        (Claude)
    review.plan, задач ещё не принято: ревью    → review-plan (Codex) | fix-plan (Claude) | owner(review_stuck)
    задача не сделана, не в парковке, Depends ✓  → task        (Claude)
    остались несделанные                         → owner(parked)
    отказы ревью не записаны в ветке             → record      (драйвер: docs/review-exceptions.md)
    нет CI на HEAD                               → ci          (драйвер)
    CI красный                                   → fix-ci      (Claude) | owner(verify_red)
    виды review.kinds: passed на текущем HEAD?   → review      (Codex, параллельно) | fix (Claude) | owner(review_stuck)
    main не предок HEAD                          → sync        (драйвер: merge main → plan/P)
    ветка меняет autopilot/, autopilot.toml      → owner(protected_changed)
                                                 → merge       (драйвер: --no-ff, «Plan-Done: P»)
  все планы влиты                                → tag         (драйвер: <M>-done)
→ done
```

После любой правки (fix, fix-ci, record, sync) HEAD меняется: следующий проход снова идёт через `ci`,
затем ревью перепроверяет только новый дифф (`<SHA прошлого ревью>..HEAD`).

## 3. Состояние вида ревью

Каждая запись `review` в ledger хранит `ident` — что именно проверено: для кода — SHA ветки,
для ревью плана — blob файла плана (задачи меняют HEAD, но не план). Ревью плана — ворота до первой
принятой задачи: потом правки плана (например, решения из починок) проверяет ревью кода в общем диффе.

| Последняя запись | Итог |
|---|---|
| нет | ревью, раунд 1 |
| `passed`, `ident` = текущий | пройдено |
| `passed`, `ident` ≠ текущий | ревью следующего раунда (инкрементальное, в лимит раундов не входит) |
| `blockers` и (раундов с blockers после последнего `passed` ≥ `max_rounds` + `reopen` или `[repeat]` в `max_repeats` раундах подряд) | `review_stuck` → владелец |
| `blockers`, нет записи `fixed` этого раунда | `fix` |
| `blockers`, есть `fixed` | ревью следующего раунда |

Ответ ревью валиден, только если вердикт согласован со списком: `passed` — ни одной строки `BLOCKER`;
`blockers` — хотя бы одна, id не повторяются. Невалидный ответ — повтор вызова.

`fix` принят, когда у каждого id есть строка `Fix: <id>` в сообщении коммита после начала починки
(в любом абзаце: Claude Code дописывает `Co-Authored-By` отдельным абзацем) или запись `reject`
(команда `drive.py reject`, её зовёт сама сессия).

## 4. Приёмка шагов

| Шаг | Принят, если |
|---|---|
| plan | в ветке есть `docs/plans/<P>.md`, `plan-check` без ошибок, дерево чистое |
| task | в `<база попытки>..HEAD` есть `Task: <id>`, дерево чистое |
| fix / fix-plan | у каждого блокера `Fix:` или `reject`, дерево чистое |
| fix-ci | новый коммит, дерево чистое |

- Задача, пока её попытка не принята (`task_base` в `counters.json`), не считается сделанной, даже если
  `Task:` уже закоммичен. Грязное дерево после сессии задачи или после аварии (проверяется до любого шага) —
  коммиты попытки сохраняются в `refs/autopilot/attempts/<id>-<n>`, остатки — в stash, ветка откатывается
  к базе попытки. Откат помечается в `counters.json` до начала и доводится следующим запуском, если прерван.
- Сессия, тронувшая `autopilot/`, `autopilot.toml` или `docs/autopilot/steps/`, откатывается целиком
  (сохранена в `refs/autopilot/rejected/…`), попытка не засчитана. `--disallowedTools` — первая линия,
  проверка диффа драйвером — вторая; перед слиянием ещё раз сверяется `main...plan/P`.

## 5. Бюджеты и остановки

| Что | По умолчанию | Итог |
|---|---|---|
| сессий на шаг (`sessions_per_step`) | 4 | BLOCKED |
| сессий на задачу (`sessions_per_task`) | 3 | парковка: черновик → `parked/<id>-<n>`, ветка плана — к базе задачи |
| сбоев сессий подряд (`fails_in_row`) | 3 | BLOCKED |
| сессий подряд без прогресса (`no_progress`, кроме задач) | 2 | BLOCKED; прогресс = HEAD ветки или новые отказы |
| usage limit (Claude и Codex) | ждать по 15 мин до 24 ч, попытки не тратятся | BLOCKED после 24 ч |
| таймаут сессии | task 3 ч, fix 2 ч, остальное 1 ч | сбой (группа процессов TERM → KILL) |
| группы процессов после аварии | `pgids/<pgid>` + метка `AUTOPILOT_GROUP` в окружении | следующий запуск гасит свои; неподтверждённые — только запись в журнал |
| CI красный подряд (`red_in_row`) | 3 | `verify_red` |
| Codex без валидного ответа | 2 вызова, затем счётчик сбоев | BLOCKED |
| шагов за запуск | 500 | выход с кодом 12 и уведомлением |

Сессия может остановить план сама: последней строкой ответа `OWNER: <вопрос>` → BLOCKED `owner_question`.

## 6. Вызовы агентов

Claude (`ap/agents.py: run_claude`), cwd — worktree плана, промпт на stdin:

```
claude -p --model <claude.model> --effort <claude.effort[роль]> \
  --output-format stream-json --verbose --no-session-persistence \
  --permission-mode bypassPermissions \
  --settings '{"hooks":{"PreToolUse":[{"matcher":"Bash","hooks":[{"type":"command","command":"<root>/autopilot/hooks/bash-stdin.sh"}]}]}}' \
  --disallowedTools "Bash(git push:*)" "Bash(gh:*)" AskUserQuestion "Edit(autopilot/**)" "Write(autopilot/**)" \
                    "Edit(autopilot.toml)" "Write(autopilot.toml)" "Edit(docs/autopilot/steps/**)" "Write(docs/autopilot/steps/**)"
```

Окружение: `AUTOPILOT=1`, `AUTOPILOT_STEP/PLAN/TASK/STATE_DIR/ROOT`, `CLAUDE_CODE_DISABLE_BACKGROUND_TASKS=1`,
`BASH_DEFAULT_TIMEOUT_MS=600000`, `BASH_MAX_TIMEOUT_MS=3900000`, `GIT_PAGER=cat`; сняты `CLAUDECODE`
и `CLAUDE_CONFIG_DIR`. Итог — строка `{"type":"result"}` stream-json: `result`, `is_error`, `total_cost_usd`.

Codex (`run_codex`), cwd — worktree плана (перед ревью дерево чистится до зафиксированного SHA), промпт на stdin:

```
codex exec -s read-only -m <codex.model> -c 'model_reasoning_effort="<codex.effort>"' \
  --skip-git-repo-check -o .autopilot/reviews/<P>-<вид>-r<N>-<sha8>.md -
```

Формат ответа ревью:

```
VERDICT: passed | blockers
BLOCKER <P>-<вид>-r<N>-<n> [repeat]: <одна фраза> — <файл:строка>
  options: a) <рекомендация>; b) <альтернатива> (owner)
NOTE: <замечание>
```

«Заказчик» (`drive.py ask`) — Codex read-only в том worktree, откуда спрашивают: видит решения,
уже записанные в ветке плана.

## 7. Git

- Ветки: `main`; `plan/<P>` в worktree `../<проект>-plan` (без PR); `parked/<задача>-<n>`;
  служебные refs `refs/autopilot/attempts/*`, `refs/autopilot/rejected/*`.
- Worktree плана — только зарегистрированный worktree этого репозитория: чужой каталог по этому пути
  драйвер не трогает (BLOCKED).
- Ключи в сообщениях: `Plan: <P>`, `Task: <id>`, `Fix: <id>`, `Autopilot: review-exceptions`,
  `Plan-Done: <P>` (слияние, пишет драйвер).
- Слияние — в основном каталоге: `git merge --no-ff -m "<P>: план исполнен" … plan/<P>`; дерево
  коммита слияния сверяется с деревом ветки плана. План остаётся в `docs/plans/` как история.
- Публикация — отдельный шаг `publish`: push `main`, тегов `<M>-done`, удаление влитых удалённых веток
  планов. Если push не прошёл, следующий запуск начнёт с него.
- Milestone закрывается тегом `<M>-done` на `main`.

## 8. Расширения (не входят в шаблон)

То, что было в исходных автопилотах и добавляется по мере надобности:
- **Контрактный гейт**: перед планом — срез OpenAPI, примеры и контрактные тесты отдельным PR
  с одобрением владельца (метка `approved`), клиенты генерируются из контракта.
- **Параллельные задачи**: независимые карточки в нескольких worktree со слиянием в ветку плана.
- **Раннее ревью**: Codex смотрит задачу сразу, если она трогает общую зону (миграции, контракт, общие пакеты)
  или от неё зависят ≥ 2 задач.
- **UI-ревью**: стенд, скриншоты по манифесту кадров (Playwright), ревью скриншотов против эталонов
  (`codex exec -i shot.png …`), макеты экранов с утверждением владельцем до вёрстки.
- **Критерии по CI-артефактам**: у критерия — список проверок (`go:<pkg>:<Test>`, `e2e:<spec>:<test>`),
  критерий закрыт, только если они прошли в отчёте полного прогона на SHA слияния.
- **Арбитраж**: при несходимости ревью — третья свежая сессия read-only сверяет спор со спекой
  до остановки на владельце.
