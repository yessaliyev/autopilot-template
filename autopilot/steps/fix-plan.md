# Шаг: правка плана $plan по ревью

Ты автор плана в свежей сессии, worktree ветки `plan/$plan`. Ниже — отчёт ревьюера плана (Codex).
Блокеры: $ids.

$answers

На каждый блокер — одно из двух:
- **правка** `$plan_file`; после правок `python3 autopilot/drive.py plan-check $plan` — «план годен»;
  коммит только файла плана, по строке `Fix: <ID>` на каждый снятый блокер:

```
git add $plan_file
git commit -m "$plan: план — правки ревью" -m "Fix: <ID1>
Fix: <ID2>"
```

- **отказ** с причиной: `python3 autopilot/drive.py reject $plan <ID> --reason "<почему>"`.

Код не пиши — только план. Не пушь. Нужен владелец — последней строкой `OWNER: <вопрос>`.

$report
