# Инструменты V4.3 RC 7

Команды `turn_context`, `validate_runtime` и `state_render --preview` используют ту же блокировку, что и запись. Это сохраняет одну ревизию на всё время чтения. При `WRITER_BUSY` повторите запрос после завершения конкурирующей операции. Если изменилась ревизия, заново получите `bootstrap` и согласуйте обновлённый черновик.

## Диагностика после сбоя

Из корня кампании выполните одну из команд. Во втором примере известен номер заявки.

```powershell
python -I -B -S -X utf8 trusted.py state_commit diagnose
python -I -B -S -X utf8 trusted.py state_commit diagnose 00000007
```

Команда только читает данные под общей блокировкой. Она проверяет и прежние квитанции, поэтому в длинной кампании может работать заметно дольше обычного контекста. Даже при указанном номере проверка учитывает другие незавершённые пакеты. Для обычного хода она не нужна.

Ответ содержит `workflow_stage`, `save_revision`, `configuration_revision`, `transaction`, `transaction_status`, `can_continue`, `code`, `action` и краткое `message`. Недоступные значения равны `null`. Во время частичной записи показанные ревизии относятся к текущему `SAVE.md`. Код выхода 0 и `status=PASS` подтверждают получение отчёта. Для продолжения нужны `can_continue=true` и успешный `turn_context bootstrap`.

| `action` | Как действовать |
|---|---|
| `bootstrap` | Получите контекст и следуйте текущей стадии. |
| `recover-roll` | Выполните `state_commit recover <tx>`. После `rolled` получите уже сохранённый результат через `roll` с прежними параметрами. Завершите исходную заявку. |
| `retry-abort` | Повторите `state_commit abort <tx> --reason` с первоначальной причиной. |
| `prepare`, `commit-intent` | Сверьте запрос и повторите указанную команду для того же номера. |
| `recover` | Завершите подготовку или применение через `state_commit recover <tx>`. Сохраните исходные новые файлы. |
| `retry-same-request` | Следуйте `message`. При `WRITER_BUSY` повторите диагностику позже. Для подтверждённого броска получите прежний результат. Для прерванной отправки мастерской используйте исходный запрос. |
| `inspect-receipt` | Запись заблокирована. Сохраните квитанции и временные файлы. Не заменяйте кости. |
| `inspect` | Проверьте состояние, номер и черновик. При конфликте нескольких пакетов не продолжайте запись автоматически. |
| `resume`, `read-only` | Снимайте паузу только по явной просьбе. После завершения кампании разрешено только чтение. |

## Мастерские

Для `campaign-initialize` с `local: references/…` первый просмотр без отпечатка возвращает `baseline_reference_sha256`. Вставьте это значение в `mutations[0].fields["Baseline reference SHA-256"]` и повторите предварительный просмотр. Согласуйте источник с этим отпечатком. Если файл изменился, повторите процедуру с первого просмотра. Для других режимов источника это поле не передавайте. При случайном методе характеристик, в том числе `6х4д6`, `6x4d6` или `4 d 6`, обязательно заполните `Roll authority` до перехода к лору.

Получите `turn_context bootstrap`. Подготовьте один JSON по [схеме](../schemas/runtime-v1.schema.json) с текущими ревизиями, одной операцией и `transition.kind`, равным её `op`. Ниже показан черновик активации после утверждения второго приключения. Числа приведены для примера.

```json
{
  "schema_version": 1,
  "reason": "Начать второе приключение",
  "expected_configuration_revision": 2,
  "expected_save_revision": 11,
  "transition": {"kind": "adventure-activate"},
  "mutations": [{"op": "adventure-activate", "approved": false, "adventure_id": "0002"}]
}
```

Передайте объект на стандартный ввод `python -I -B -S -X utf8 trusted.py state_render --preview` в UTF-8 без BOM, максимум 1 МиБ. Команда проверяет будущие документы и доступность следующего контекста в памяти. Она возвращает перечень файлов, стадию, номера приключений и ревизии. Покажите игроку доступное ему содержание черновика. До согласия ничего не сохраняйте в кампании.

После явного утверждения замените только `approved` на `true` и передайте объект так же в `python -I -B -S -X utf8 trusted.py state_commit submit-workshop 00000012` с новым восьмизначным номером. Команда повторно проверит данные под блокировкой и запишет весь пакет. Не вызывайте `begin`. После обрыва повторите тот же запрос с тем же номером. Повтор завершённой операции возвращает исходную квитанцию. Изменение содержания требует нового согласования. При устаревшей ревизии начните с `bootstrap`.

| Операция | Что передать |
|---|---|
| `campaign-initialize` | В `fields` укажите начальные настройки из руководства координатора. В `Baseline reference access` укажите `local: references/…`, `remote: https://…` или согласованное `model-knowledge-only (degraded)`. При случайных характеристиках включите `Roll authority` уже на этом этапе. Программа создаст ID кампании и вычислит SHA-256 для локального файла правил. |
| `lore-approve` | `introduction`, `constants`, `history`, `locations`, `spoilers`. |
| `characters-approve` | Один или несколько `heroes` с `actor`, `fields` и при необходимости `sections`. Укажите исходные характеристики по шаблону, `Rules max HP` и `Opening GP`. Для переноса развития укажите в `fields` исходные `"Imported HP (current / max)": "7 / 12"`. После бонуса и экипировки программа вычтет пять недостающих HP. Без этого поля герой начинает с полными HP. При замене героя действует тот же порядок. |
| `story-approve` | `introduction`, `goal`, `target_level`, 5–10 строк `beats`, `endings`, `spoilers`. После согласования каркаса `await-story` направляет к созданию приключения. |
| `adventure-approve` | `introduction`, `objective`, `pressure`, `difficulty`, `success`, `failure`, `abandon`, `scenario` и `participants`. Для каждого `actor` задайте все три исхода с `description`, `gp`, `xp` и при необходимости `items` и `markers`. Карточки `reward_items` без количества и скрытые `reward_truths` описывают будущую награду. Выдача происходит при закрытии. |
| `settings-finalize` | В `fields` только оставшиеся поля со значением `not-set`, отдельно `house_rules`, `rulings` и `scene` с `location` и `situation`. Активирует `0001`. |
| `character-replace` | Между приключениями до утверждения следующего укажите прежний ID в `retire` и нового `hero`. Старый лист и награды сохраняются. |
| `character-level-up` | На той же стадии отдельно укажите героя, следующий уровень и обычный максимум HP. Подробности ниже. |
| `adventure-activate` | После очередного `adventure-approve` передайте утверждённый `adventure_id`. Необязательная `scene` задаёт новое место и ситуацию. Без неё сохраняется текущая сцена. |

Значения `fields` и `sections` всегда строки. Для `scene` также доступны `visible_entities`, `immediate_dangers` и `recent_context`. Пакет мастерской не совмещается с игровым ходом и бросками. Согласие подтверждает ведущий, общая папка не удостоверяет личность игрока.

## Повышение уровня

В `between-adventures` до утверждения следующего сценария используйте [порядок мастерских](#мастерские). Пример одного черновика для героя первого уровня после выдачи награды приведён ниже. Подставьте актуальные ревизии.

```json
{
  "schema_version": 1,
  "reason": "Согласовано развитие героя после завершения приключения",
  "expected_configuration_revision": 2,
  "expected_save_revision": 8,
  "transition": {"kind": "character-level-up"},
  "mutations": [
    {"op": "character-level-up", "approved": false, "actor": "pc-01", "target_level": 2, "rules_max_hp": 16}
  ]
}
```

Для героя `ready` разрешён один шаг до уровня 20. Ведущий определяет право на повышение и новый `rules_max_hp` по правилам кампании. Это положительный целый итог больше прежнего обычного максимума. Исключите бонус героя и предметы. В `level_up.before` и `level_up.after` проверьте новые HP, кости хитов, бонус мастерства и ревизию листа. Не пересылайте служебный расчёт игроку целиком.

Например, при исходных 11 из 16 HP не хватает пяти. Если новый обычный максимум равен 16, на втором уровне бонус героя равен 4. Базовый максимум составит 20. С прежней экипировкой на +4 герой получит 19 из 24 HP. Временные HP не меняются. К запасу добавляется одна доступная кость хитов того же типа. Бонус мастерства растёт на единицу на уровнях 5, 9, 13 и 17.

Необязательный `new_features` содержит список новых умений, по одной строке на умение. В `fields` можно передать согласованные строки исходных характеристик `Base Strength` … `Base Charisma`, `Base AC`, `Base initiative modifier`, `Base speed`, навыков, спасбросков, владений, языков, пассивного восприятия, чувств, защит, боевых возможностей и заклинаний по именам полей шаблона. Программа сохраняет модификаторы экипировки. Пересчёт зависящих от выбора героя навыков и заклинаний задаёт ведущий. Смена класса и смешанные кости хитов в эту операцию не входят. XP, деньги, экипировка, предметы, реестр закрытий и награды не меняются.

## Параллельные запросы и повторы

Одна локальная кампания поддерживает одного активного ведущего. Команды `state_commit`, `state_render` и `snapshot create` используют общую блокировку операционной системы. Если за 15 секунд доступ получить не удалось, команда возвращает `WRITER_BUSY` с действием `retry-same-request`. Повторите её с тем же ID и данными.

Перед новым ходом без броска зарезервируйте номер через `state_commit begin <ID>`. Если нужен бросок, номер резервирует `resolve-check`. Создавайте новый `intent.json` с запретом замены существующего файла. При повторе используйте исходные байты. Параметр `--intent-sha256` принимает SHA-256 этих байтов в шестнадцатеричном виде. Вычисляйте его по своему подготовленному документу до передачи команды. Если запрос с таким номером изменился, команда отклонит его с `CONFLICT`. Прежняя форма без параметра сверяет байты с момента первого чтения файла.

```powershell
python -I -B -S -X utf8 trusted.py state_commit commit-intent 00000001 --intent-sha256 $intentSha256
```

При незавершённой записи используйте [порядок восстановления](../BACKUP_CONTRACT.md). Не очищайте файлы блокировок или квитанций вручную.

## Что изменилось в V4.2.2

При прерывании публикации броска запустите `state_commit recover <tx>` через загрузчик. Восстановление проверяет последовательность квитанций, исходное состояние и точные байты временного файла. При конфликте операция останавливается. Если результат содержит `status=rolled`, кости сохранены, но ход ещё не записан. Получите их через `state_commit roll <tx>` с исходными параметрами и завершите ход через `commit-intent`. Не меняйте ID броска при повторе.

В завершённой кампании новые броски и запись запрещены. Доступны повтор прежней квитанции и чтение. Для неактивного боя сохраните только `Status: inactive`. В активном бою `Round`, если указан, должен быть положительным целым числом. Остаток костей хитов ограничен максимумом в листе. Начальный уровень от 1 до 20 проверяется сразу после согласования.

У наград до начала приключения нет истории опознания. Журнал завершений ведётся по порядку, а записи о наградах допустимы только для участников. Специальные операции с золотом требуют соответствующей механики. Заголовки Markdown распознаются только в начале строки. Обратная косая черта в тексте сохраняется буквально.

## Что изменилось в V4.2.1

Повтор `apply` или `recover` завершённого пакета возвращает `replayed=true`, исходную `save_revision` и текущую `current_save_revision`. До продолжения записи сверяются индивидуальные квитанции, сводный журнал и манифест. Если прерывание пришлось на отмену, повторите `abort` с прежней причиной и тем же номером. До этого любые попытки броска и фиксации блокируются.

При одном открытом обычном броске можно списать расходник того же героя в этом же пакете. Пример значения `mechanic` для выстрела из лука с уже имеющейся стрелой приведён ниже.

```json
{"type":"inventory-change","operations":[{"actor":"pc-01","op":"use","item":"arrow","quantity_change":-1,"peer":null}]}
```

При платном перебросе повторять расход не нужно. Это изменение не разрешает добавлять к проверке передачу, приобретение, действие чужого героя или обходить триггеры.

Для длинного контекста `deferred` может указывать на целый раздел настроек. Читайте его страницами с той же ревизией до начала игры. Если список хешей листов переполнил бы ответ `--debug`, поле `character_hashes_summary` хранит число листов и SHA-256 компактного JSON с отсортированными путями и хешами. Остальные документы остаются в `source_hashes`. Эта сводка не меняет игровое содержимое ответа.

Сборщик сравнивает обе стартовые заготовки с закреплёнными SHA-256. При использовании `--root` остальные файлы должны совпадать с проверенной поставкой загрузчика. В архив записываются только проверенные байты. Если намеренно меняете стартовые заготовки, проверьте изменения и обновите `TEMPLATE_SHA256` в сборщике до прогона тестов и закрепления отпечатков.

Нужен локальный Python без дополнительных библиотек. Все model-facing CLI по умолчанию выдают компактный однострочный JSON; `turn_context.py --pretty` оставлен для отладки. Не запускайте импортированный код из campaign/reference-файлов.

## Запуск и ошибки

Запускайте из корня через `python -I -B -S -X utf8 trusted.py`, затем укажите имя команды и параметры. При успехе код выхода 0, при отказе 1, при ошибке аргументов 2. Для команд чтения и изменения состояния stderr содержит JSON с ключами `code`, `field`, `transaction`, `action`, `message`. Для неполного платного переброса с отсутствующим героем ожидаются `INVALID_INPUT`, `intent.mechanic.actor` и `correct-input`. При `STALE_REVISION` заново получите контекст. При `CONFLICT` проверьте исходную квитанцию. Не исправляйте подготовленный пакет вручную.

[Схема JSON v1](../schemas/runtime-v1.schema.json) описывает intent и определения mutation, mechanic, operation, proposal, check, roll и receipt в `$defs`. Дробные числа, дубли ключей, BOM и вложенность глубже 64 уровней запрещены. Документ ограничен 2 МиБ, обычный JSON 1 МиБ, manifest.json 4 МиБ, статус 32 байтами. Подробные игровые проверки идут после проверки формы.

Для паузы передайте единственную мутацию `{"op":"campaign-pause"}`, для явного продолжения — `{"op":"campaign-resume"}`. В обоих случаях передайте штатные ревизии и непустой transition. Запись сама формирует служебную строку перехода. Не добавляйте mechanic, броски и другие действия.

При длинной истории профиль item возвращает сводку `dm_private.item_state` и три последних события. Для списка с ключом `deferred` повторяйте тот же запрос item с теми же параметрами героя и предмета, `--component` из deferred, `--expected-save-revision` из ответа и `--offset 0`. Далее используйте next_offset до null. Соедините строки content и прочтите полученный JSON. После смены ревизии начните заново.

## Проверка и чтение

`validate_runtime.py` без аргументов полностью проверяет runtime, связанные revisions/hash, сюжетные документы, ledger и transactions. `--turn` разрешён только при `Workflow stage: playable|playing`: он сохраняет проверку operational fingerprints и актуального состояния, но пропускает тяжёлые linked/reference-проверки.

```text
python -I -B -S -X utf8 trusted.py validate_runtime
python -I -B -S -X utf8 trusted.py validate_runtime --turn
```

`turn_context.py` — проверенный read-adapter перед моделью:

```text
python -I -B -S -X utf8 trusted.py turn_context bootstrap
python -I -B -S -X utf8 trusted.py turn_context session
python -I -B -S -X utf8 trusted.py turn_context turn --actor pc-01
python -I -B -S -X utf8 trusted.py turn_context turn --actor pc-01 --known-configuration-revision 2
python -I -B -S -X utf8 trusted.py turn_context combat --actor pc-01
python -I -B -S -X utf8 trusted.py turn_context item --actor pc-01 --item item-0001
python -I -B -S -X utf8 trusted.py turn_context close
python -I -B -S -X utf8 trusted.py turn_context source --source adventure --section "Player Introduction"
```

Профили возвращают компактный envelope v2 с revisions, `player_visible` и `dm_private`; `source_hashes` и точные метрики добавляются только с `--debug`. `bootstrap` выполняет full validation один раз и возвращает маршрут setup либо полный session snapshot. `session`/`close` выполняют полную проверку. `turn`, `combat` и `item` используют проверку хода, а между приключениями `item` переходит на полную проверку. Уже известную configuration revision передавайте через `--known-configuration-revision`: статус, настройки группы, политика бросков, мировые правила, предпочтения и ограничения доступны и при совпадающей ревизии. Полный `Recent context` по умолчанию входит в bootstrap/session, а для turn/combat подключается только флагом `--include-recent-context`. `source` принимает только allowlisted тип и имя секции и проверяет linked SHA-256. При запросе document полный текст доступен в dm_private по проверенному типу источника.

### Чтение по страницам

Профиль запуска показывает настройки текущей мастерской, границы контента и состав, когда он уже есть. Полное содержимое для подготовки утверждаемого пакета доступно через `source` с одним из типов `campaign`, `save`, `character`, `lore`, `story`, `adventure`. Для персонажа нужен ID из текущего состава. Для приключения выбирается активный сценарий или кандидат.

В запросах `turn_context source` регистр имени раздела важен. Раздел листа `Currency` доступен только ведущему. В примерах подставьте ID героя и текущую ревизию.

```text
python -I -B -S -X utf8 trusted.py turn_context source --source character --actor pc-01 --section Currency --expected-save-revision 6
python -I -B -S -X utf8 trusted.py turn_context source --source character --actor pc-01 --section document
python -I -B -S -X utf8 trusted.py turn_context source --source save --section document --expected-save-revision 6 --offset 4096
python -I -B -S -X utf8 trusted.py turn_context bootstrap --component player_visible.scene.situation --expected-save-revision 6 --offset 0
```

Используйте ключ из `deferred` и фактическую ревизию исходного ответа. Повторяйте тот же профиль и параметры, включая героя и предмет. Отсутствие `next_offset` или null означает конец. Склейте страницы `content` без разделителей, для `encoding=json` разберите результат как JSON. Если ревизия сменилась, отбросьте уже прочитанные части и перечитайте профиль. Внутренние поля `dm_private` всегда остаются у ведущего.

## Intent → render → commit

Для хода без броска создайте `transactions/ID/intent.json`, затем выполните одну model-facing команду:

```text
python -I -B -S -X utf8 trusted.py state_commit commit-intent 00000001
```

В `intent.json` задаются только `schema_version: 1`, ожидаемые configuration/save revisions, `reason`, структурированный `transition`, allowlisted `mutations` и при необходимости существующая `mechanic` schema. `commit-intent` внутри последовательно выполняет render, prepare и apply, сохраняя те же candidates, manifest, old/new-копии и recovery-инварианты.

Низкоуровневый эквивалент для диагностики:

```text
python -I -B -S -X utf8 trusted.py state_commit begin 00000001
python -I -B -S -X utf8 trusted.py state_render 00000001
python -I -B -S -X utf8 trusted.py state_commit prepare 00000001
python -I -B -S -X utf8 trusted.py state_commit apply 00000001
```

Renderer не меняет canonical state: он создаёт `proposal.json`, `new/*`, `render.json` и временный план `render-pending.json`, сам увеличивает revisions, обновляет timestamps/roster hashes, переносит durable rolls и валидирует candidate. Повтор с неизменным intent детерминирован; изменённые вручную outputs, stale revisions и статусы `preparing|prepared|committed|aborted` блокируют перегенерацию.

Поддержаны обычные изменения сцены/HP/temp HP/resources/conditions/combat/world, `inventory-change`, identification, item effects, curse removal, paid reroll и `adventure-close`. Новые предметы задаются компактными `new_items` и `item_truths`; Markdown создаёт renderer. Для ещё не поддержанной операции остаётся legacy flow: вручную сформированные полные `new/*` и `proposal.json` проходят тот же `prepare/apply/recover`.

Результат содержит `transaction` и `replayed`. Повтор идентичного запроса возвращает исходную `save_revision` и дополнительно `current_save_revision`. Изменившийся запрос с тем же ID отклоняется. Во избежание ложных повторов сохраняйте исходные байты `intent.json`. Ручные пакеты, структурные переходы и `recover` проходят полную проверку. До начала записи проверяется доступность следующего `bootstrap`.

Первое игровое действие переводит `playable` в `playing`. Для завершения боя используйте `{"op":"combat-end"}`. Запись `Status=inactive` также очищает остальные поля боя. Для установленной по правилам гибели при 0 HP используйте `{"op":"character-death","actor":"pc-01"}`. Само падение до 0 HP сохраняет статус до разрешения ситуации.

## Durable rolls и recovery

Первый gameplay roll пакета открывает transaction и сохраняется одной командой:

```text
python -I -B -S -X utf8 trusted.py state_commit resolve-check 00000001 --roll-id roll-1 --expression 1d20+5 --mode normal --dc 14 --actor pc-01 --resolution r-1
```

До вывода сохраняются отдельная квитанция `roll-01.json` и общий файл `rolls.json`. Повтор с теми же аргументами проверяет кости, арифметику, параметры, исходные ревизии открытого пакета и квитанцию. Укажите героя явно. При единственном листе активной кампании он подставляется по умолчанию. Для проверки без героя укажите `--actor none`. Для обычной проверки тип по умолчанию `check`. Используйте `--check-type item-identification` для опознания, `--check-type item-curse-removal` для снятия проклятия и `--check-type item-effect --visibility dm` для скрытого эффекта.

После выдачи результата платного переброса команда `abort` отклоняет новую отмену. Завершите исходную транзакцию. После прерывания проверьте `diagnose`, при необходимости восстановите публикацию и повторите запрос с тем же номером и параметрами. После фиксации повтор вернёт квитанцию без второй платы. Это относится и к опознанию предметов. Старые завершённые отмены сохраняются. Начатую старой версией публикацию отмены допускается завершить только с той же причиной. Нового результата по тому же исходному ходу не будет.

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

Перед обновлением отпечатков проверьте изменения и прогоните тесты с подстановкой в памяти. После проверки последовательно обновите внутренние SHA-256, TRUSTED.json и PIN загрузчика, затем повторите тесты. Сборка `python -I -B -S -X utf8 trusted.py build_release --output-dir ..\packages` принимает только чистый шаблон и явный список файлов.
