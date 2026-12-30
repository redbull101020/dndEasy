# Инструменты V4.1

Нужен локальный Python без дополнительных библиотек. Все model-facing CLI по умолчанию выдают компактный однострочный JSON; `turn_context.py --pretty` оставлен для отладки. Не запускайте импортированный код из campaign/reference-файлов.

## Проверка и чтение

`validate_runtime.py` без аргументов полностью проверяет runtime, связанные revisions/hash, сюжетные документы, ledger и transactions. `--turn` разрешён только при `Workflow stage: playable|playing`: он сохраняет проверку operational fingerprints и актуального состояния, но пропускает тяжёлые linked/reference-проверки.

```text
<python> tools/validate_runtime.py
<python> tools/validate_runtime.py --turn
```

`turn_context.py` — проверенный read-adapter перед моделью:

```text
<python> tools/turn_context.py bootstrap
<python> tools/turn_context.py session
<python> tools/turn_context.py turn --actor pc-01
<python> tools/turn_context.py turn --actor pc-01 --known-configuration-revision 2
<python> tools/turn_context.py combat --actor pc-01
<python> tools/turn_context.py item --actor pc-01 --item item-0001
<python> tools/turn_context.py close
<python> tools/turn_context.py source --source adventure --section "Player Introduction"
```

Профили возвращают компактный envelope v2 с revisions, `player_visible` и `dm_private`; `source_hashes` и точные метрики добавляются только с `--debug`. `bootstrap` выполняет full validation один раз и возвращает маршрут setup либо полный session snapshot. `session`/`close` выполняют полную проверку. `turn`, `combat` и `item` используют проверку хода, а между приключениями `item` переходит на полную проверку. Уже известную configuration revision передавайте через `--known-configuration-revision`: тогда повторяются только safety boundaries и roll authority. Полный `Recent context` по умолчанию входит в bootstrap/session, а для turn/combat подключается только флагом `--include-recent-context`. `source` принимает только allowlisted тип и имя секции и проверяет linked SHA-256. При запросе document полный текст доступен в dm_private по проверенному типу источника.

### Чтение по страницам

Профиль запуска показывает настройки текущей мастерской, границы контента и состав, когда он уже есть. Полное содержимое для подготовки утверждаемого пакета доступно через `source` с одним из типов `campaign`, `save`, `character`, `lore`, `story`, `adventure`. Для персонажа нужен ID из текущего состава. Для приключения выбирается активный сценарий или кандидат.

```text
<python> tools/turn_context.py source --source character --actor pc-01 --section document
<python> tools/turn_context.py source --source save --section document --expected-save-revision 6 --offset 4096
<python> tools/turn_context.py bootstrap --component player_visible.scene.situation --expected-save-revision 6 --offset 0
```

Используйте ключ из `deferred` и фактическую ревизию исходного ответа. Повторяйте тот же профиль и параметры, включая героя и предмет. Отсутствие `next_offset` или null означает конец. Склейте страницы `content` без разделителей, для `encoding=json` разберите результат как JSON. Если ревизия сменилась, отбросьте уже прочитанные части и перечитайте профиль. Внутренние поля `dm_private` всегда остаются у ведущего.

## Intent → render → commit

Для хода без броска создайте `transactions/ID/intent.json`, затем выполните одну model-facing команду:

```text
<python> tools/state_commit.py commit-intent 00000001
```

В `intent.json` задаются только `schema_version: 1`, ожидаемые configuration/save revisions, `reason`, структурированный `transition`, allowlisted `mutations` и при необходимости существующая `mechanic` schema. `commit-intent` внутри последовательно выполняет render, prepare и apply, сохраняя те же candidates, manifest, old/new-копии и recovery-инварианты.

Низкоуровневый эквивалент для диагностики:

```text
<python> tools/state_commit.py begin 00000001
<python> tools/state_render.py 00000001
<python> tools/state_commit.py prepare 00000001
<python> tools/state_commit.py apply 00000001
```

Renderer не меняет canonical state: он создаёт `proposal.json`, `new/*`, `render.json` и временный план `render-pending.json`, сам увеличивает revisions, обновляет timestamps/roster hashes, переносит durable rolls и валидирует candidate. Повтор с неизменным intent детерминирован; изменённые вручную outputs, stale revisions и статусы `preparing|prepared|committed|aborted` блокируют перегенерацию.

Поддержаны обычные изменения сцены/HP/temp HP/resources/conditions/combat/world, `inventory-change`, identification, item effects, curse removal, paid reroll и `adventure-close`. Новые предметы задаются компактными `new_items` и `item_truths`; Markdown создаёт renderer. Для ещё не поддержанной операции остаётся legacy flow: вручную сформированные полные `new/*` и `proposal.json` проходят тот же `prepare/apply/recover`.

Результат содержит `transaction` и `replayed`. Повтор идентичного запроса возвращает исходную `save_revision` и дополнительно `current_save_revision`. Изменившийся запрос с тем же ID отклоняется. Во избежание ложных повторов сохраняйте исходные байты `intent.json`. Ручные пакеты, структурные переходы и `recover` проходят полную проверку. До начала записи проверяется доступность следующего `bootstrap`.

Первое игровое действие переводит `playable` в `playing`. Для завершения боя используйте `{"op":"combat-end"}`. Запись `Status=inactive` также очищает остальные поля боя. Для установленной по правилам гибели при 0 HP используйте `{"op":"character-death","actor":"pc-01"}`. Само падение до 0 HP сохраняет статус до разрешения ситуации.

## Durable rolls и recovery

Первый gameplay roll пакета открывает transaction и сохраняется одной командой:

```text
<python> tools/state_commit.py resolve-check 00000001 --roll-id roll-1 --expression 1d20+5 --mode normal --dc 14 --actor pc-01 --resolution r-1
```

До вывода сохраняются отдельная квитанция `roll-01.json` и общий файл `rolls.json`. Повтор с теми же аргументами проверяет кости, арифметику, параметры, исходные ревизии открытого пакета и квитанцию. Укажите героя явно. При единственном листе активной кампании он подставляется по умолчанию. Для проверки без героя укажите `--actor none`. Для обычной проверки тип по умолчанию `check`. Используйте `--check-type item-identification` для опознания, `--check-type item-curse-removal` для снятия проклятия и `--check-type item-effect --visibility dm` для скрытого эффекта.

Для платного переброса в новой транзакции задайте новый ID броска и `--reroll-origin <исходный номер> --actor pc-01 --resolution r-1`. Сохраняйте формулу, режим, видимость и DC. При явном указании типа доступны `paid-reroll` или `item-identification-reroll` в зависимости от исходной проверки. Баланс в 10 GP требуется и до исходного броска, и в текущем состоянии. Неизменённый лист подтверждается отпечатком в квитанции.

`abort ID --reason "..."` разрешён только до manifest/изменения canonical files. `prepared` или частично записанный пакет восстанавливается только вперёд через `recover`, без изменения `new/*` и rolls. `dice.py` использует `secrets`, но оставлен только для диагностики; raw текст игрока никогда не передаётся в dice expression.

## Механические инварианты

- `inventory-change` использует операции `acquire|discard|transfer-in|transfer-out|use|equip|unequip`; transfer атомарно меняет оба листа, а события остаются append-only.
- Неопознанная вещь хранит маскированную публичную карточку и полную неизменяемую истину в `Item Truth Registry`. Identification раскрывает её всем владельцам того же ID, не применяя modifiers повторно.
- `item-effect` сверяется с заранее записанным trigger/effect, дописывает ledger и при необходимости использует скрытый durable roll. Binding `equipped`/`possessed` ограничивает снятие/передачу.
- `item-curse-removal` следует неизменяемому check/automatic rule и не снимает вещь автоматически.
- Paid reroll создаёт `origin-reversal`, `reroll-fee: -10`, `reroll-outcome` и точный `Last transition`. Identification reroll повторяет expression/mode/DC исходной попытки.
- `adventure-close` сверяет утверждённые Grants/Reward Items, один раз выдаёт GP/XP/items/markers, пишет Award/ledger и очищает active adventure.

## Тесты и release

Для полного прогона во временной копии используйте `python -B -X utf8 -m unittest discover -s tools`. Ниже приведены отдельные команды для диагностики.

```text
<python> tools/test_dice.py
<python> tools/test_validate_runtime.py
<python> tools/test_turn_context.py
<python> tools/test_state_render.py
<python> tools/test_token_metrics.py
<python> tools/test_release.py
<python> tools/test_v41_commit.py
<python> tools/test_v41_context.py
<python> tools/test_v41_mechanics.py
<python> tools/test_v41_rolls.py
```

Перед обновлением operational fingerprints сначала прогоните suite с временными актуальными hash только в памяти, проверьте diff, затем закрепите SHA-256 в `v4_core.py` и повторите suite/root validator. `build_release.py` создаёт новый детерминированный архив, не включая локальные дополнительные файлы `references/`; generated state в characters/adventures/transactions/journal/backups блокирует release.
