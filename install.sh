#!/usr/bin/env bash
# Установка или обновление автопилота в проект: ./install.sh <путь к git-репозиторию проекта>
# Копирует движок autopilot/ (перезаписывает), а файлы проекта создаёт, только если их нет.
set -euo pipefail
SRC="$(cd "$(dirname "$0")" && pwd -P)"
[ $# -eq 1 ] || { echo "использование: $0 <путь к проекту>"; exit 2; }
DST="$(cd "$1" && pwd -P)"
top="$(git -C "$DST" rev-parse --show-toplevel 2>/dev/null || true)"
[ -n "$top" ] || { echo "$DST — не git-репозиторий (git init)"; exit 1; }
[ "$(cd "$top" && pwd -P)" = "$DST" ] || { echo "укажите корень репозитория: $top, а не подкаталог"; exit 1; }
gd="$(git -C "$DST" rev-parse --path-format=absolute --git-dir)"
cd_="$(git -C "$DST" rev-parse --path-format=absolute --git-common-dir)"
[ "$gd" = "$cd_" ] || { echo "$DST — дополнительный worktree; ставьте в основной каталог репозитория"; exit 1; }
# один и тот же каталог (в том числе через другой регистр пути или symlink) — не ставим шаблон сам в себя
if [ "$SRC" -ef "$DST" ] || [ "$SRC/autopilot" -ef "$DST/autopilot" ]; then
  echo "$DST — сам шаблон; укажите каталог проекта"; exit 1
fi
if [ -e "$DST/autopilot" ] && [ ! -f "$DST/autopilot/ENGINE" ]; then
  # ранняя версия шаблона без маркера: заменяем, только если в каталоге нет файлов, которых нет в движке
  extra="$(cd "$DST/autopilot" && find . -type f ! -path '*/__pycache__/*' | while read -r f; do
             [ -e "$SRC/autopilot/$f" ] || echo "$f"; done)"
  if [ ! -f "$DST/autopilot/ap/driver.py" ] || ! grep -q "Маршрут — код" "$DST/autopilot/ap/driver.py" 2>/dev/null \
     || [ -n "$extra" ]; then
    echo "в $DST уже есть autopilot/, и это не движок шаблона (нет autopilot/ENGINE) — ничего не трогаю."
    [ -z "$extra" ] || { echo "файлы не из движка:"; echo "$extra" | sed 's/^/  /'; }
    echo "переименуйте или перенесите свой каталог autopilot/ и запустите установку снова."
    exit 1
  fi
fi

say() { printf '  %s\n' "$*"; }
echo "Автопилот → $DST"

rm -rf "$DST/autopilot"
cp -R "$SRC/autopilot" "$DST/autopilot"
find "$DST/autopilot" -name __pycache__ -type d -prune -exec rm -rf {} +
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
copy_once "$SRC/templates/review-exceptions.md" docs/review-exceptions.md

if [ ! -f "$DST/Makefile" ]; then
  printf 'verify: ## все проверки проекта: линтеры, тесты (автопилот считает зелёным только код 0)\n\t@echo "TODO: make verify"; exit 1\n\n-include autopilot/autopilot.mk\n' > "$DST/Makefile"
  say "Makefile — создан (заполните цель verify)"
elif ! grep -q 'autopilot/autopilot.mk' "$DST/Makefile"; then
  [ -z "$(tail -c1 "$DST/Makefile")" ] || echo >> "$DST/Makefile"
  printf '\n-include autopilot/autopilot.mk\n' >> "$DST/Makefile"
  say "Makefile — добавлен -include autopilot/autopilot.mk"
fi

touch "$DST/.gitignore"
if [ -s "$DST/.gitignore" ] && [ -n "$(tail -c1 "$DST/.gitignore")" ]; then echo >> "$DST/.gitignore"; fi
for line in '.autopilot/' '__pycache__/'; do
  grep -qxF "$line" "$DST/.gitignore" || { echo "$line" >> "$DST/.gitignore"; say ".gitignore — добавлен $line"; }
done

if [ ! -f "$DST/CLAUDE.md" ] || ! grep -q '^## Автопилот' "$DST/CLAUDE.md"; then
  if [ -s "$DST/CLAUDE.md" ]; then
    [ -z "$(tail -c1 "$DST/CLAUDE.md")" ] || echo >> "$DST/CLAUDE.md"
    echo >> "$DST/CLAUDE.md"
  fi
  cat "$SRC/templates/CLAUDE.autopilot.md" >> "$DST/CLAUDE.md"
  say "CLAUDE.md — добавлен раздел «Автопилот»"
fi

cat <<'NEXT'

Дальше (подробно — docs/SETUP.md шаблона):
  1. autopilot.toml — имя, ветка, CI, дорожная карта (milestones и планы).
  2. docs/spec.md — спека; docs/autopilot/norms.md — нормы проекта.
  3. make verify — должен быть зелёным на текущем коде; M0 (interactive) закройте тегом на main.
  4. make ap-test — самотесты автопилота.
  5. git add autopilot autopilot.toml Makefile .gitignore CLAUDE.md docs && git commit
  6. make ap-drive STEP=1 — пилот по одному шагу; потом make ap-drive, make ap-orca (панель в Orca).
NEXT
