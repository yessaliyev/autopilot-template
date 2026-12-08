# Подъём автопилота: машина, аккаунты, проект, Orca

Инструкция ведёт от чистой машины до работающего автопилота. Предполагается macOS (Linux — так же,
без Orca, `caffeinate` и `pmset`).

## 1. Машина

### 1.1. Инструменты

| Что | Как поставить | Проверка |
|---|---|---|
| git, jq, make, Python 3.11+ | `brew install git jq python` (make — из Xcode CLT) | `python3 --version` |
| Claude Code | `curl -fsSL https://claude.ai/install.sh \| bash` | `claude -p "ответь ok"` |
| Codex CLI | `npm i -g @openai/codex` (нужен Node 20+) | `codex exec -s read-only "ответь ok"` |
| gh (для `ci.mode = "github"`) | `brew install gh` | `gh auth status` |
| Orca (по желанию) | приложение Orca | `/Applications/Orca.app/Contents/Resources/bin/orca status` |
| стек проекта | Go / Node / Flutter / … | `make verify` |

Драйвер зовёт `claude`, `codex`, `git`, `gh`, `make` по имени: все должны быть в `PATH` того терминала,
откуда запускается `make ap-drive`, включая терминал Orca.

### 1.2. Входы

```bash
claude                  # войти, выйти
codex login
gh auth login --web     # scopes: repo, workflow — только для ci.mode = "github"
gh auth setup-git
```

### 1.3. Claude: `~/.claude/settings.json`

```json
{ "skipDangerousModePermissionPrompt": true }
```

Без этого `claude -p --permission-mode bypassPermissions` ждёт подтверждения и шаг висит до таймаута.

Плагин, на который опираются промпты шагов (TDD, writing-plans, receiving-code-review):

```bash
claude plugin install superpowers@claude-plugins-official
```

Без него шаги работают, ссылки на skills просто становятся советами.

Аккаунт: драйвер запускает `claude` с аккаунтом обычной команды `claude` (`~/.claude`) и снимает
унаследованную `CLAUDE_CONFIG_DIR`. Другой аккаунт — `claude.config_dir` в `autopilot.toml` или
переменная `AUTOPILOT_CLAUDE_CONFIG_DIR`.

### 1.4. Codex: `~/.codex/config.toml`

```toml
model = "gpt-6.1-sol"
model_reasoning_effort = "medium"
```

Драйвер всё равно передаёт модель и effort флагами из `[codex]` в `autopilot.toml`.

### 1.5. Сон

```bash
sudo pmset -c sleep 0 disksleep 0      # от сети Mac не засыпает
```

Пока драйвер работает, он держит `caffeinate -dims -w <pid>`. Закрытая крышка ноутбука без внешнего
монитора всё равно усыпит машину.

## 2. Проект

### 2.1. Установка движка

```bash
cd ~/work/my-project && git status            # git-репозиторий, чистый, на main
~/autopilot-template/install.sh .
```

`install.sh` перезаписывает только `autopilot/` (движок), остальное создаёт, если файла нет:

| Файл | Что в нём |
|---|---|
| `autopilot.toml` | настройки + дорожная карта (§3) |
| `docs/spec.md` | спека — источник правды; разделы с номерами (§1, §2 …) |
| `docs/autopilot/norms.md` | нормы проекта; подставляются во все шаги, ревьюер блокирует нарушения |
| `docs/open-questions.md` | решения владельца и «заказчика» (Codex) |
| `Makefile` | `-include autopilot/autopilot.mk` (+ цель `verify`, если Makefile не было) |
| `.gitignore` | `.autopilot/`, `__pycache__/` |
| `CLAUDE.md` | раздел «Автопилот»: что сессиям нельзя, правила коммитов |

Обновление движка — тот же `install.sh` из свежего шаблона, при остановленном драйвере
(`make ap-stop`, дождаться «не запущен» в `make ap-status`). Установку без файла `autopilot/ENGINE`
(ранняя версия шаблона) установщик узнаёт по `autopilot/ap/driver.py` и обновляет. После обновления — `make ap-test`;
если драйвер пишет `ConfigError`, поправьте `autopilot.toml` по тексту ошибки (например, `ci.workflow` → `ci.workflows`).

### 2.2. `make verify` — главная проверка

Автопилот считает задачу и план готовыми только при зелёной проверке. `make verify` должен:
- запускать все линтеры и тесты проекта и возвращать 0 только когда всё зелёное;
- быть зелёным на текущем `main` до первого запуска;
- работать из любого worktree (без абсолютных путей к основному каталогу);
- не требовать интерактива.

Без надёжного `make verify` автопилот будет сливать сломанный код: это первое, что стоит сделать
руками (milestone `M0`, `interactive = true`).

### 2.3. Нормы и спека

- Спека — что строим. Чем точнее правила и сообщения, тем меньше вопросов «заказчику» и владельцу.
- Нормы — как строим: архитектурные границы, тесты, обработка ошибок, i18n. Коротко и проверяемо,
  2–3 КБ. Это главный рычаг качества ревью: Codex блокирует нарушения норм.

### 2.4. Самотесты и коммит

```bash
make ap-test        # 28 тестов: полный цикл, ревью, CI, парковка, лимиты, публикация, установка
git add autopilot autopilot.toml Makefile .gitignore CLAUDE.md docs
git commit -m "автопилот"
```

## 3. `autopilot.toml`

Полный пример с комментариями — `autopilot/autopilot.example.toml`. Главное:

```toml
[project]
main_branch = "main"
spec = "docs/spec.md"
norms = "docs/autopilot/norms.md"

[git]
push = false              # true — пушить ветки планов и main в remote

[ci]
mode = "local"            # local | github | none
local_command = "make verify"

[claude]
model = "claude-opus-5-5"
effort = { plan = "xhigh", task = "xhigh", fix = "xhigh", "fix-plan" = "high", "fix-ci" = "xhigh" }

[codex]
model = "gpt-6.1-sol"
effort = "high"

[review]
plan = true               # Codex ревьюит план до задач
kinds = ["review"]        # ревью границы плана; можно несколько: ["review", "review-arch"]
max_rounds = 3
max_repeats = 2

[[milestones]]
id = "M0"
title = "Фундамент"
interactive = true        # делает человек, закрывает тегом M0-done

[[milestones]]
id = "M1"
title = "Каталог"
[[milestones.plans]]
id = "M1-P1"
title = "Домен и API"
spec = "§2, §3"
goal = "Что должно работать по итогам плана"
criteria = ["M1-01: …", "M1-02: …"]
```

Как резать дорожную карту:
- **План** — единица исполнения: 4–15 задач, один-два дня работы автопилота, одна ветка `plan/<id>`.
  Крупнее — контекст и ревью расползаются; мельче — много накладных на ревью и CI.
- **Milestone** — группа планов с общим смыслом, закрывается тегом `<M>-done`.
- **Критерии** — проверяемые утверждения; ревьюер сверяет с ними реализацию.
- Планы исполняются строго по порядку; следующий стартует от `main` после слияния предыдущего.

## 4. CI

| `ci.mode` | Как проверяется HEAD ветки плана | Когда выбирать |
|---|---|---|
| `local` | драйвер запускает `ci.local_command` в worktree плана | старт, личные проекты, нет GitHub |
| `github` | драйвер пушит `plan/<id>`, ждёт прогоны `gh run list --commit <sha>`, красный — один `rerun --failed`, затем `fix-ci` с `--log-failed` | команда, защита `main`, тяжёлые проверки |
| `none` | без проверки | только эксперименты |

Для `github`:
1. `[git] push = true`, remote `origin` настроен, `gh auth status` зелёный.
   В `[ci] workflows = ["ci"]` — обязательные workflow (значение поля `name:` в YAML; одноимённые проверяются все):
   драйвер ждёт успешный прогон каждого на точном SHA (и `settle_sec` после первого прогона — одноимённый
   workflow может стартовать позже)
   ветки плана (упавший перезапускает один раз и ждёт именно новую попытку). Пусто — ждёт все прогоны на SHA
   и ещё `settle_sec` после первого, чтобы не пропустить поздно стартовавший workflow.
2. Workflow на push в `main` и `plan/**` — пример `templates/github/ci.yml`. Шаг job — ровно
   `make verify` (или `make ci-<job>`), без `|| true` и `continue-on-error`.
3. Защита `main`: required checks = имена job; запрет force-push. Обязательные ревью PR не нужны:
   драйвер сливает план локально (`--no-ff`) и пушит `main`, поэтому `enforce_admins` выключите,
   если в защите есть ограничения на прямой push.
4. Свои раннеры (по желанию) — на Mac через `actions-runner` (`./config.sh … --labels self-hosted,macOS,ARM64`,
   `./svc.sh install && ./svc.sh start`). На один проект хватит 1–2 раннеров; несколько автопилотов
   на одной машине одновременно в полную силу не гоняйте.

## 5. Orca

Orca — рабочее место, а не оркестратор. Маршрут, бюджеты и восстановление после сбоев — в драйвере;
Orca показывает репозиторий, worktree планов и вкладку с панелью.

```bash
make ap-orca
```

Это то же, что:

```bash
ORCA=/Applications/Orca.app/Contents/Resources/bin/orca      # другой путь — переменная ORCA
$ORCA repo add --path "$PWD"
$ORCA terminal create --worktree "path:$PWD" --title "Автопилот" \
  --command "python3 $PWD/autopilot/dashboard.py 10" --focus
```

- CLI Orca вызывайте по полному пути: симлинк `/usr/local/bin/orca` бывает битым.
- Worktree плана (`../<проект>-plan`) создаёт драйвер через `git worktree`; чтобы Orca его показывал,
  включите показ не-Orca worktree для репозитория (`$ORCA repo set --help`).
- `make ap-drive` запускает драйвер отдельной сессией процессов: закрытие вкладки, Orca или терминала
  его не останавливает. Остановка — только `make ap-stop`.
- Панель только читает `.autopilot/` и git: состояние, BLOCKED и что делать, прогресс плана,
  последние действия текущей сессии, историю шагов, стоимость. Правка `dashboard.py` подхватывается на лету.

Не отдавайте маршрут автоматизациям Orca или агенту-координатору: многосуточному циклу нужны lock,
бюджеты сессий, детектор несходимости и восстановление из git, а агент-координатор недетерминирован
и копит контекст.

## 6. Первый запуск

Если первый milestone интерактивный (`M0`, `interactive = true`), сначала закройте его тегом на `main`:
`git tag -a M0-done -m "фундамент" main`. Иначе первый шаг остановится с `interactive`.

```bash
make ap-status                # «start M1-P1» — драйвер видит дорожную карту
make ap-drive STEP=1          # start: ветка plan/M1-P1 и worktree ../<проект>-plan
make ap-drive STEP=1          # plan: Claude пишет docs/plans/M1-P1.md
make ap-drive STEP=1          # review-plan: Codex → .autopilot/reviews/M1-P1-plan-r1-*.md
```

После каждого шага смотрите:
- `make ap-status`;
- `.autopilot/log/*.jsonl` — stream-json сессии Claude (что делал, какие команды);
- `.autopilot/reviews/*.md` — ответы Codex: первая строка `VERDICT:`, строки `BLOCKER <id>:`;
- `git -C ../<проект>-plan log --format='%h %s%n%b'` — коммиты с трейлерами `Plan:`, `Task:`, `Fix:`.

Когда план, первая задача и ревью выглядят разумно — `make ap-drive` и панель (`make ap-orca`).

## 7. Свои промпты и виды ревью

- Любой шаг переопределяется файлом `docs/autopilot/steps/<шаг>.md` (берётся вместо
  `autopilot/steps/<шаг>.md`). Шаги: `plan`, `review-plan`, `fix-plan`, `task`, `review`, `fix`, `fix-ci`, `customer`.
- Шаблоны — `string.Template`: `$plan`, `$title`, `$goal`, `$criteria`, `$norms`, `$spec`, `$range`,
  `$previous`, `$decisions`, `$prefix`, `$report`, `$ids`, `$verify`, `$answers` и др. (см. `autopilot/ap/driver.py`).
- Второй вид ревью (например, архитектура и миграции отдельно от соответствия спеке):
  `docs/autopilot/steps/review-arch.md` + `kinds = ["review", "review-arch"]`. Виды идут параллельно
  на одном SHA, блокеры всех видов чинит одна сессия `fix`.
- Формат ответа ревью менять нельзя без правки парсера: `VERDICT: passed|blockers`,
  `BLOCKER <prefix>-<n>: …`, `[repeat]` после id у неснятого блокера, `NOTE: …`.

## 8. Грабли

| Симптом | Причина | Что сделать |
|---|---|---|
| Шаг висит до таймаута, в логе нет действий | `claude -p` ждёт подтверждения bypass | `skipDangerousModePermissionPrompt` (§1.3) |
| Bash-команда сессии висит 10+ минут | команда читает stdin | хук `bash-stdin.sh` подключается драйвером сам; нужен `jq` |
| Сессии идут не под тем аккаунтом | унаследована `CLAUDE_CONFIG_DIR` | драйвер её снимает; явный — `claude.config_dir` |
| «основной каталог не на чистом main» | в основном каталоге правки или другая ветка | работайте в другом worktree; основной — только для драйвера |
| Ревью «не сходится» | ревьюер повторяет снятое или спор по вкусу | ответ в `.autopilot/answers/<план>.md`, `drive.py reopen`, неверное — `drive.py reject`; уточните нормы |
| Сессия «додумала» бизнес-правило | правила нет в спеке | дополните спеку; решения «заказчика» — в `docs/open-questions.md` |
| CI «не стартовал» (github) | раннеры офлайн, Mac спит, workflow не триггерится на `plan/**` | §4, `pmset` |
| Автопилот сломал себя | сессия правила `autopilot/` | запрещено `--disallowedTools`; правки движка — только интерактивно + `make ap-test` |
| Мерж конфликтует | в `main` правили руками параллельно | `sync` остановится с BLOCKED: влейте `main` в ветку плана вручную, `make ap-resume` |
