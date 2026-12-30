# Разработка V4.3 Alpha 3

[Пример повышения уровня](level-up.example.json) соответствует состоянию после закрытия первого приключения в [шестом сценарии](acceptance/alpha3_check.py). Там же проверяются четыре вида прерываний, сохранность скрытых данных и отсутствие побочных эффектов у диагностики.

[Примеры мастерских](workshops.example.json) содержат отдельные запросы с `approved=false`. Передавайте по одному объекту с актуальными ревизиями. Между шестым и седьмым примерами [сквозной тест](acceptance/workshops_check.py) проводит игровой ход, фиксирует гибель и закрывает первое приключение. В [методике замера CLI](BENCHMARK_CLI.md) приведён порядок сравнения с V4.2.2.

Работайте в отдельной копии чистого шаблона. Игру ведите только в распакованном дистрибутиве. Листы, сценарии, снимки и справочники не включаются в историю исходников. В репозитории отслеживаются только начальные версии CAMPAIGN.md и SAVE.md. При уже отслеживаемых файлах .gitignore не защищает от добавления сделанных в игре изменений.

## Локальная история

Для восстановления исходников используйте `git clone -b v4.3.0-alpha.3 dndEasy-v4.1-v4.3.0-alpha.3.bundle dndEasy-source`. Изменения последней версии видны через `git diff v4.3.0-alpha.2 v4.3.0-alpha.3`. Архив содержит чистый шаблон, тестовые данные и локальную историю. Храните копию на отдельном носителе.

В Alpha 1 добавлены межпроцессные проверки, повторные прерывания записи и две проверки собранной поставки. После сборки выполните `python -I -B -S -X utf8 development/acceptance/run.py --archive ../packages --with-compatibility`. Каталог должен содержать один ZIP и соответствующий SHA-256. Проверка сверяет ZIP с исходниками, запускает [шесть сценариев](acceptance/README.md) и [перенос снимков V4.2.2](compatibility/README.md).

## Тесты из корня чистой копии

После сверки контрольной суммы выполните в PowerShell следующие команды. В примере Python выбирается из PATH. Проверьте его путь в ответе verify. При наличии нескольких установок укажите полный путь к нужному интерпретатору.

```powershell
python -I -B -S -X utf8 trusted.py verify
python -I -B -S -X utf8 trusted.py turn_context bootstrap
python -B -E -S -X utf8 -m unittest discover -s tools -v
python -m venv ..\dnd-test-env
..\dnd-test-env\Scripts\python.exe -m pip install --only-binary=:all: -r development/requirements.txt
..\dnd-test-env\Scripts\python.exe -I -B -X utf8 development/run.py
python -I -B -S -X utf8 development/benchmark.py
```

Профиль разработки включает [Hypothesis](https://hypothesis.readthedocs.io/en/latest/stateful.html) для последовательностей действий и сверку образцов с [JSON Schema 2020-12](https://json-schema.org/draft/2020-12). Схема генерируется из `tools/protocol.py`. Её исходный объект — `SCHEMA`. При изменении контракта сохраняйте его в `schemas/runtime-v1.schema.json` через json.dumps с ensure_ascii=False, indent=2 и завершающим LF. Для несовместимого изменения создайте новую версию схемы и тесты совместимости. Если генератор выявит дефект, закрепите сокращённый пример отдельным тестом unittest.

## Обновление доверенных файлов

Сначала проверьте diff и выполните в копии `python -I -B -S -X utf8 development/build_fingerprints.py --test`. Этот запуск подставляет хеши только в памяти. Исправьте реальные ошибки. После успешной проверки тех же исходников вызовите `python -I -B -S -X utf8 development/build_fingerprints.py --seal`. Эта операция переписывает внутренние отпечатки, TRUSTED.json и PIN в trusted.py. Повторно просмотрите diff и прогоните оба набора тестов. Модуль сборки отпечатков предназначен только для уже проверенного исходного кода.

Соберите архив командой `python -I -B -S -X utf8 trusted.py build_release --output-dir ..\packages`. В новой пустой папке повторите распаковку, тесты и сборку. Сопоставьте SHA-256 архивов, собранных одним интерпретатором. Передайте эталон отдельно от файлов. Для ручной приёмки используйте [план проверки](../ACCEPTANCE_TEST.md).

В [.github/workflows/runtime.yml](../.github/workflows/runtime.yml) подготовлена матрица Windows и Linux для веток CPython 3.12, 3.14 и 3.15. Запуск в GitHub требует размещения исходников в собственном репозитории. Внешняя публикация в этот процесс не входит.
