# Автопилот. Подключение в Makefile проекта:  -include autopilot/autopilot.mk
# Цели с префиксом ap-, чтобы не перекрывать цели проекта. Коды драйвера 10 (ждёт владельца) и 11 (сделан шаг)
# make ошибкой не считает.
AP := python3 autopilot/drive.py

.PHONY: ap-drive ap-status ap-stop ap-resume ap-dashboard ap-orca ap-test

ap-drive: ## автопилот в фоне (журнал .autopilot/console.log); STEP=1 — один шаг на переднем плане
	@if [ "$(STEP)" = 1 ]; then \
	  $(AP) run --once; rc=$$?; if [ $$rc -eq 10 ] || [ $$rc -eq 11 ]; then exit 0; fi; exit $$rc; \
	else $(AP) start; fi

ap-status: ## состояние, причина, что делать, прогресс, история, стоимость
	@$(AP) status

ap-stop: ## остановиться после текущего шага; NOW=1 — сразу
	@$(AP) stop $(if $(filter 1,$(NOW)),--now,)

ap-resume: ## снять BLOCKED, сбросить счётчики попыток, запустить в фоне
	@$(AP) resume

ap-dashboard: ## панель в терминале, обновление каждые 10 с
	@python3 autopilot/dashboard.py 10

ap-orca: ## вкладка «Автопилот» с панелью в Orca
	@$(AP) orca

ap-test: ## самотесты автопилота (фейковые claude/codex/gh)
	@PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s autopilot/tests -t . -q
