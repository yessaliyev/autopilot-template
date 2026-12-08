# Пример: todo-CLI для пробного прогона автопилота

Маленький проект на Python (только стандартная библиотека), чтобы за час увидеть весь цикл
на настоящих Claude и Codex: план → ревью плана → задачи → CI → ревью → починки → слияние → тег.

```bash
cp -R examples/hello /tmp/hello && cd /tmp/hello
git init -q -b main && git add -A && git commit -qm "скелет"
<путь к шаблону>/install.sh .              # движок, Makefile include, CLAUDE.md, .gitignore
git add -A && git commit -qm "автопилот"
git tag -a M0-done -m "фундамент готов"   # M0 интерактивный: закрывает человек
make verify && make ap-test
make ap-drive STEP=1                          # один шаг; повторяйте и смотрите make ap-status
make ap-drive                                 # дальше в фоне; make ap-orca — панель в Orca
```

Стоимость прогона — порядка нескольких долларов Claude (два плана по 2–4 задачи).
