# Token/context baseline V4.1 — 2026-12-30

Контекстные значения ниже считаются по compact JSON в диагностическом режиме `--debug`; `--pretty` в измерение не входит. Обычный model-facing envelope не содержит `source_hashes` и `metrics`. `data ratio` — отношение `data_chars / source_chars`. Диагностический envelope измеряет сам себя после стабилизации полей `output_chars` и `output_bytes`; `output_budget_usage` сериализуется как фиксированная десятичная строка с шестью знаками, чтобы длина JSON имела единственную детерминированную точку. Hard gates используют Unicode-символы, UTF-8 bytes остаются точным regression snapshot.

Fixtures содержат 2 нерелевантных currency event и один неопознанный предмет у `pc-01`. Для `source` используется крупнейшая разрешённая секция fixture — `adventure/Rewards`.

| Heroes | Profile | data chars | data bytes | data ratio | output chars | output bytes |
|---:|---|---:|---:|---:|---:|---:|
| 1 | session | 3227 | 3644 | 0.313149 | 4142 | 4559 |
| 1 | turn | 2299 | 2314 | 0.313429 | 2957 | 2972 |
| 1 | combat | 1917 | 1917 | 0.26135 | 2577 | 2577 |
| 1 | item | 2823 | 3299 | 0.384867 | 3483 | 3959 |
| 1 | close | 1627 | 1744 | 0.184008 | 2376 | 2493 |
| 1 | source | 365 | 365 | 0.0971 | 939 | 939 |
| 3 | session | 3615 | 4032 | 0.237096 | 4708 | 5125 |
| 3 | turn | 2670 | 2685 | 0.226983 | 3507 | 3522 |
| 3 | combat | 2288 | 2288 | 0.194508 | 3130 | 3130 |
| 3 | item | 2823 | 3299 | 0.373166 | 3483 | 3959 |
| 3 | close | 2791 | 2908 | 0.202481 | 3720 | 3837 |
| 3 | source | 853 | 853 | 0.189429 | 1431 | 1431 |
| 12 | session | 5368 | 5785 | 0.143173 | 7262 | 7679 |
| 12 | turn | 4350 | 4365 | 0.137241 | 5988 | 6003 |
| 12 | combat | 3968 | 3968 | 0.125189 | 5611 | 5611 |
| 12 | item | 2823 | 3299 | 0.328218 | 3483 | 3959 |
| 12 | close | 8032 | 8149 | 0.222925 | 9762 | 9879 |
| 12 | source | 3049 | 3049 | 0.388358 | 3629 | 3629 |

Data hard limits: `bootstrap=10000`, `session=10000`, `turn=10000`, `combat=36000`, `item=16000`, `close=48000`, `source=12000`. Compact-envelope limits: `bootstrap=13000`, `session=13000`, `turn=13000`, `combat=40000`, `item=19000`, `close=52000`, `source=14000`.

На fixture с 3 героями обычный model-facing `turn` занимает 2814 символов, а при передаче уже известной configuration revision — 2620. Это на 20,9% и 26,3% меньше прежнего полного envelope 3557 соответственно. Полный `Recent context` в эти ordinary значения не входит; он остаётся в `bootstrap|session` и подключается к `turn|combat` только явно.

Для всех шести профилей `data_chars` и `data_bytes` остаются теми же при росте нерелевантной append-only currency history с 2 до 200 записей. `item` включает только Item Truth, attempts и effects целевого Item ID; общий profile budget ограничивает релевантную историю. Каждая разрешённая lore/story/adventure section проходит отдельную проверку allowlist, linked SHA-256, visibility и hard limits.

Если весь профиль не помещается, длинные компоненты доступны через страницы по ревизии. Поле Recent context передаётся целиком в стартовом снимке. Длины механических переходов с броском воспроизводятся фиксированным результатом тестового генератора. В игровой среде источник случайности сохранён.

## Semantic renderer

`write_ratio = intent_bytes / candidate_bytes`; candidates считают полные `new/*`, но не `proposal.json`. Таблица фиксирует точный deterministic regression case с максимальным наблюдаемым ratio для каждой operation family.

| Operation | intent bytes | candidate bytes | ratio | gate |
|---|---:|---:|---:|---:|
| ordinary mutations | 301 | 1453 | 0.207158 | 0.25 |
| inventory-change | 2876 | 6052 | 0.475215 | 0.60 |
| item-identification | 451 | 6037 | 0.074706 | 0.15 |
| item-identification-reroll | 377 | 6508 | 0.057929 | 0.12 |
| item-effect | 873 | 6609 | 0.132093 | 0.20 |
| item-curse-removal | 609 | 6641 | 0.091703 | 0.15 |
| paid-reroll | 385 | 3953 | 0.097394 | 0.15 |
| adventure-close | 354 | 4766 | 0.074276 | 0.10 |

Ordinary matrix отдельно фиксирует exact snapshots для `scene-set`, `recent-context-set`, `hp-delta`, `temporary-hp-set`, `character-field-set`, `resource-set`, `condition-add`, `condition-remove`, `active-combat-set` и `world-consequence-add`; `workflow-stage-set` проверяется вместе с `adventure-close`. Граничный payload `Recent context` в 4096 символов остаётся отдельной lossless-проверкой и не применяется как compact-ratio gate: его ratio равен `0.788010`, поскольку новый текст должен присутствовать в intent целиком.

Таблицы сверяются автоматическим consistency test с константами regression suites. Любое изменение требует осознанного обновления fixture, budget или сериализации.
