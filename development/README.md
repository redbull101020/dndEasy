# Разработка V4.2

Работайте в отдельной копии чистого шаблона. Игру ведите только в распакованном дистрибутиве. Листы, сценарии, снимки и справочники не включаются в историю исходников. В репозитории отслеживаются только начальные версии CAMPAIGN.md и SAVE.md. При уже отслеживаемых файлах .gitignore не защищает от добавления сделанных в игре изменений.

## Локальная история

Для восстановления обеих версий исходников используйте `git clone dndEasy-v4.1-v4.2.bundle dndEasy-source`. Сравнение доступно через `git diff v4.1 v4.2`. В этом автономном архиве два снимка исходников. Он не содержит старых игровых архивов или облачного адреса. Историю храните на отдельном носителе.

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
