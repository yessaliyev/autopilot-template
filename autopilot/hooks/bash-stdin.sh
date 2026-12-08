#!/usr/bin/env bash
# PreToolUse-хук сессий автопилота для Bash: команда начинается с «exec </dev/null».
# Claude Code сам добавляет «< /dev/null», но не к командам с heredoc или «<» после «|», «;», «&».
# Тогда команда, читающая stdin (grep без файлов), висит до таймаута Bash.
# Вход — JSON вызова инструмента на stdin, выход — тот же ввод с изменённой командой.
set -euo pipefail
jq -c '{hookSpecificOutput: {hookEventName: "PreToolUse",
  updatedInput: (.tool_input | .command = "exec </dev/null\n" + .command)}}'
