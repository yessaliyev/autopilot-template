# Как устроен автопилот

## 1. Принципы

1. **Маршрут — код, не модель.** Следующий шаг вычисляет детерминированный драйвер (`ap/driver.py: compute`)
   из git, `ledger.jsonl` и файлов `.autopilot/`. Модель делает ровно один шаг в свежей сессии и выходит:
   не пушит, не сливает, не выбирает следующий шаг.
2. **Crash-only.** Состояние — git (ветки, трейлеры, теги) и `.autopilot/` (только дописывается).
   Любой сбой лечится повторным запуском: перед шагом драйвер прерывает незавершённые merge/rebase,
   убирает остатки в stash, гасит группы процессов прошлых сессий.
3. **Независимый взгляд.** Ревьюер — другой вендор (Codex) в режиме только чтения, в отдельном процессе.
   Он видит артефакты (diff, план, спеку, нормы, прошлый отчёт, отказы), но не рассуждения исполнителя.
4. **Минимальный бриф.** Исполнитель задачи получает шапку плана, `Interfaces` и одну карточку,
   а не весь план и не всю спеку.
5. **Готово = проверка зелёная на точном SHA.** Не «модель сказала, что готово».

## 2. Машина состояний

`compute()` идёт по дорожной карте и возвращает первый незакрытый шаг:

```
BLOCKED? → blocked          STOP? → stop
для каждого milestone по порядку:
  тег <M>-done есть → дальше
  interactive → owner(interactive)
  для каждого плана без «Plan-Done: <P>» в main:
    нет ветки plan/P                          → start     (драйвер: ветка + worktree)
    нет плана или plan-check с ошибками        → plan      (Claude)
    review.plan: ревью плана                   → review-plan (Codex) | fix-plan (Claude) | owner(review_stuck)
    есть задача: не сделана, не в парковке,
      все Depends сделаны                      → task      (Claude)
    остались несделанные                       → owner(parked)
    нет CI на HEAD                             → ci        (драйвер)
    CI красный                                 → fix-ci    (Claude) | owner(verify_red)
    ревью видов review.kinds                   → review    (Codex, параллельно) | fix (Claude) | owner(review_stuck)
    main не предок HEAD                        → sync      (драйвер: merge main → plan/P)
                                               → merge     (драйвер: --no-ff, «Plan-Done: P»)
  все планы влиты                              → tag       (драйвер: <M>-done)
→ done
```

После `fix` HEAD меняется, поэтому следующий проход снова проходит через `ci`, затем ревью
следующего раунда. Ревью идёт только после зелёного CI.

## 3. Состояние вида ревью

Для каждого вида (`plan`, `review`, …) по последней записи `review` в ledger:

| Последний вердикт | Есть `fixed` этого раунда | Итог |
|---|---|---|
| нет записей | — | ревью, раунд 1 |
| `passed` | — | пройдено |
| `blockers`, раунд ≥ `max_rounds` (+ `reopen`) или `[repeat]` в `max_repeats` раундах подряд | — | `review_stuck` → владелец |
| `blockers` | нет | `fix` |
| `blockers` | да | ревью, следующий раунд |

Раунд N ≥ 2 инкрементальный: диапазон `<SHA прошлого ревью>..HEAD`, в промпте прошлый отчёт
и все отказы — ревьюер проверяет, сняты ли блокеры, и не поднимает решённое.

`fix` принимается, когда у каждого `BLOCKER`-id есть коммит с трейлером `Fix: <id>` после начала
починки или запись `reject` (команда `drive.py reject`, её зовёт сама сессия).

## 4. Приёмка шагов

| Шаг | Принят, если |
|---|---|
| plan | в ветке есть `docs/plans/<P>.md`, `plan-check` без ошибок, дерево чистое |
| task | в `<база задачи>..HEAD` есть трейлер `Task: <id>`, дерево чистое |
| fix / fix-plan | у каждого блокера `Fix:` или `reject`, дерево чистое |
| fix-ci | новый коммит, дерево чистое |

Не принят — повтор той же роли. Грязное дерево после сессии — в stash, попытка не засчитана.

## 5. Бюджеты и остановки

| Что | По умолчанию | Итог |
|---|---|---|
| сессий на шаг (`sessions_per_step`) | 4 | BLOCKED |
| сессий на задачу (`sessions_per_task`) | 3 | парковка задачи: черновик → `parked/<id>`, ветка плана откатывается к базе задачи |
| сбоев сессий подряд (`fails_in_row`) | 3 | BLOCKED |
| сессий подряд без прогресса (`no_progress`, кроме задач) | 2 | BLOCKED; прогресс = HEAD ветки плана или новые отказы |
| usage limit | ждать по 15 мин до 24 ч | BLOCKED после 24 ч |
| таймаут сессии | task 3 ч, fix 2 ч, остальное 1 ч | сбой (группа процессов TERM → KILL) |
| CI красный подряд (`red_in_row`) | 3 | `verify_red` |
| Codex без валидного `VERDICT` | 2 попытки на вызов, затем счётчик сбоев | BLOCKED |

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

Codex (`run_codex`), cwd — worktree плана, промпт на stdin, ответ — файл:

```
codex exec -s read-only -m <codex.model> -c 'model_reasoning_effort="<codex.effort>"' \
  --skip-git-repo-check -o .autopilot/reviews/<P>-<вид>-r<N>-<sha8>.md -
```

Формат ответа ревью (разбирает `agents.verdict / blockers / repeats`):

```
VERDICT: passed | blockers
BLOCKER <P>-<вид>-r<N>-<n> [repeat]: <одна фраза> — <файл:строка>
  options: a) <рекомендация>; b) <альтернатива> (owner)
NOTE: <замечание>
```

## 7. Git

- Ветки: `main`; `plan/<P>` в worktree `../<проект>-plan` (без PR); `parked/<задача>`.
- Трейлеры: `Plan: <P>` (план), `Task: <id>` (задача), `Fix: <id>` (починка), `Plan-Done: <P>` (слияние, пишет драйвер).
- Слияние — в основном каталоге: `git merge --no-ff --no-commit plan/<P>`, удаление файла плана
  (`remove_plan_on_merge`), отказы — в `docs/review-exceptions.md`, коммит `«<P>: план исполнен»` с `Plan-Done: <P>`;
  при `git.push` — push `main` и удаление удалённой ветки плана.
- Milestone закрывается тегом `<M>-done`.

## 8. Расширения (не входят в шаблон)

То, что было в исходных автопилотах и добавляется по мере надобности:
- **Контрактный гейт**: перед планом — срез OpenAPI, примеры и контрактные тесты отдельным PR
  с одобрением владельца (метка `approved`), клиенты генерируются из контракта.
- **Параллельные задачи**: независимые карточки в нескольких worktree (`task1`, `task2`) со слиянием в ветку плана.
- **Раннее ревью**: Codex смотрит задачу сразу, если она трогает общую зону (миграции, контракт, общие пакеты)
  или от неё зависят ≥ 2 задач.
- **UI-ревью**: стенд, скриншоты по манифесту кадров (Playwright), ревью скриншотов против эталонов
  (`codex exec -i shot.png …`), макеты экранов с утверждением владельцем до вёрстки.
- **Критерии по CI-артефактам**: в реестре у критерия — список проверок (`go:<pkg>:<Test>`, `e2e:<spec>:<test>`),
  критерий закрыт, только если они прошли в отчёте полного прогона на SHA слияния.
- **Арбитраж**: при несходимости ревью — третья свежая сессия read-only сверяет спор со спекой
  до остановки на владельце.
