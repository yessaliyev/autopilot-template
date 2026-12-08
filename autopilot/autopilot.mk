# Автопилот. Подключение в Makefile проекта:  -include autopilot/autopilot.mk
# Коды драйвера: 10 — ждёт владельца, 11 — сделан один шаг; make их ошибкой не считает.
AP := python3 autopilot/drive.py

.PHONY: drive status stop resume dashboard orca autopilot-test

drive: ## автопилот в фоне (журнал .autopilot/console.log); STEP=1 — один шаг на переднем плане
	@if [ "$(STEP)" = 1 ]; then \
	  $(AP) run --once; rc=$$?; if [ $$rc -eq 10 ] || [ $$rc -eq 11 ]; then exit 0; fi; exit $$rc; \
	else $(AP) start; fi

status: ## состояние, причина, что делать, прогресс, история, стоимость
	@$(AP) status

stop: ## остановиться после текущего шага; NOW=1 — сразу
	@$(AP) stop $(if $(filter 1,$(NOW)),--now,)

resume: ## снять BLOCKED, сбросить счётчики, запустить в фоне
	@$(AP) resume

dashboard: ## панель в терминале, обновление каждые 10 с
	@python3 autopilot/dashboard.py 10

orca: ## вкладка «Автопилот» с панелью в Orca
	@$(AP) orca

autopilot-test: ## самотесты автопилота (фейковые claude/codex/gh)
	@PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s autopilot/tests -t . -q
