#!/usr/bin/env bash
# Установка или обновление автопилота в проект: ./install.sh <путь к git-репозиторию проекта>
# Копирует движок autopilot/ (перезаписывает), а файлы проекта создаёт, только если их нет.
set -euo pipefail
SRC="$(cd "$(dirname "$0")" && pwd)"
[ $# -eq 1 ] || { echo "использование: $0 <путь к проекту>"; exit 2; }
DST="$(cd "$1" && pwd)"
git -C "$DST" rev-parse --git-dir >/dev/null 2>&1 || { echo "$DST — не git-репозиторий (git init)"; exit 1; }

say() { printf '  %s\n' "$*"; }
echo "Автопилот → $DST"

rsync -a --delete --exclude __pycache__ "$SRC/autopilot/" "$DST/autopilot/"
chmod +x "$DST/autopilot/hooks/"*.sh "$DST/autopilot/tests/fakes/"*
say "autopilot/ — движок, шаги, хук, самотесты (обновлён)"

copy_once() {  # copy_once <источник> <назначение>
  if [ -e "$DST/$2" ]; then say "$2 — уже есть, не трогаю"; else
    mkdir -p "$(dirname "$DST/$2")"; cp "$1" "$DST/$2"; say "$2 — создан"; fi
}
copy_once "$SRC/autopilot/autopilot.example.toml" autopilot.toml
copy_once "$SRC/templates/norms.md" docs/autopilot/norms.md
copy_once "$SRC/templates/open-questions.md" docs/open-questions.md
copy_once "$SRC/templates/spec.md" docs/spec.md

if [ ! -f "$DST/Makefile" ]; then
  printf 'verify: ## все проверки проекта: линтеры, тесты (автопилот считает зелёным только код 0)\n\t@echo "TODO: make verify"; exit 1\n\n-include autopilot/autopilot.mk\n' > "$DST/Makefile"
  say "Makefile — создан (заполните цель verify)"
elif ! grep -q 'autopilot/autopilot.mk' "$DST/Makefile"; then
  printf '\n-include autopilot/autopilot.mk\n' >> "$DST/Makefile"
  say "Makefile — добавлен -include autopilot/autopilot.mk"
fi

touch "$DST/.gitignore"
for line in '.autopilot/' '__pycache__/'; do
  grep -qxF "$line" "$DST/.gitignore" || { echo "$line" >> "$DST/.gitignore"; say ".gitignore — добавлен $line"; }
done

if [ ! -f "$DST/CLAUDE.md" ] || ! grep -q '^## Автопилот' "$DST/CLAUDE.md"; then
  { [ -f "$DST/CLAUDE.md" ] && echo; cat "$SRC/templates/CLAUDE.autopilot.md"; } >> "$DST/CLAUDE.md"
  say "CLAUDE.md — добавлен раздел «Автопилот»"
fi

cat <<'NEXT'

Дальше (подробно — docs/SETUP.md шаблона):
  1. autopilot.toml — имя, ветка, CI, дорожная карта (milestones и планы).
  2. docs/spec.md — спека; docs/autopilot/norms.md — нормы проекта.
  3. make verify — должен быть зелёным на текущем коде.
  4. make autopilot-test — самотесты автопилота.
  5. git add autopilot autopilot.toml Makefile .gitignore CLAUDE.md docs && git commit
  6. make drive STEP=1 — пилот по одному шагу; потом make drive, make orca (панель в Orca).
NEXT
