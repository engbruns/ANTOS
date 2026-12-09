# ANTOS

**Adaptive Networked Task Orchestration System**

[English version](README.md)

ANTOS — экспериментальная биоинспирированная система оркестрации моделей, агентов и программных инструментов. Контроллер зарегистрированных задач выполняет граф зависимостей, выбирает исполнителей с учётом ресурсов и разрешений и использует проверенные результаты при следующих назначениях. Скилл Codex применяет режимы в интерактивных сессиях и требует явно выбирать роль, модель и глубину рассуждений при делегировании. [Архитектура и алгоритмы](docs/architecture/overview.md)

**6.3.3** · [Релиз](https://github.com/engbruns/ANTOS/releases/tag/v6.3.3) · [Portable ZIP для Windows](https://github.com/engbruns/ANTOS/releases/download/v6.3.3/ANTOS-v6.3.3-portable.zip) · [SHA-256](https://github.com/engbruns/ANTOS/releases/download/v6.3.3/ANTOS-v6.3.3-portable.zip.sha256)

## Архитектура

```mermaid
flowchart TD
    SPEC["Task graph with routes and permissions"] --> SCOUT["Scout: dependency and write-scope checks"]
    GRAPH["Graphify: tracked-code AST, optional"] -.-> SCOUT
    SCOUT --> QUEUE["Ready tasks and concurrency policy"]
    QUEUE --> ROUTER["Permitted routes, quota reserve and history"]
    QUOTA["Five-hour and weekly quota"] -.-> ROUTER
    ROUTER --> TOOL["Deterministic tools"]
    ROUTER --> NATIVE["Codex: Luna, Sol, Astra"]
    ROUTER --> MODEL["Local or approved external models"]
    TOOL --> VERIFY["Verify result"]
    NATIVE --> VERIFY
    MODEL --> VERIFY
    VERIFY -->|"Success or failure"| STORE["SQLite state, results and route observations"]
    STORE -->|"Verified dependencies"| QUEUE
    STORE -.->|"Historical observations"| ROUTER
    STORE -->|"NIGHTMARE graph complete"| REVIEW["Independent evidence review"]
```

- **Маршруты.** Детерминированные инструменты выполняют проверки, хеширование и другие поддерживаемые операции. В задаче можно предложить Luna для недорогих операций, Sol для разработки и интеграции, Astra для конкретных консультаций. `submit-text` по умолчанию создаёт маршрут Sol или программный этап. Явный граф может включать локальных и согласованных внешних исполнителей.
- **Ресурсы.** Перед запуском контроллер сверяет доступность, разрешения, сроки, пятичасовую и недельную квоты и верхнюю оценку затрат. Проверенная история, пригодность к типу задачи и наблюдаемая стоимость влияют на приоритет допустимых вариантов. Luna Medium предназначена для ограниченного анализа. Дорогой маршрут требует обоснования в любом режиме. Идентификаторы моделей и глубина рассуждений зависят от заданных маршрутов и возможностей Codex.
- **Декомпозиция.** Зависимости задаются в графе. Автоматическое разбиение реализовано для ограниченной операции суммирования. Метки функциональных групп влияют на планирование и статистику. Динамическое рекрутирование меняет целевой параллелизм по сигналам задачи, зависимостям и пересечениям областей записи.
- **Координация и память.** SQLite хранит контрольные точки и результаты проверенных зависимостей. Через них реализуется стигмергическая координация зарегистрированных этапов. Наблюдения по маршрутам подкрепляются, их вес со временем падает. У прежнего движка есть отдельный путь поиска контекста в SQLite. Прямые вызовы из чата Codex следуют инструкциям скилла и имеют собственный путь исполнения. [Механизмы и аудит](docs/reports/implementation-audit.md)

## Режимы работы

| Режим | Назначение |
| --- | --- |
| `LOW` | По умолчанию. В приоритете программные инструменты, Sol Medium для основной работы и Luna при необходимости. Astra отключена. |
| `MEDIUM` | Обычная разработка с ограниченной эскалацией. Политика допускает одну короткую консультацию Astra Low. |
| `HIGH` | Работа с полезными независимыми этапами и более широким выбором маршрутов в утверждённых пределах. |
| `NIGHTMARE` | Зарегистрированная длительная работа, возобновление с учётом квот, проверка контрольных точек и независимая приёмка. |

```text
$antos low
$antos medium
$antos high
$antos nightmare
```

Команды в чате задают политику работы. Доступ к моделям и величину квот определяет Codex. [Правила контроллера, пороги и эскалация](docs/architecture/overview.md#routing-and-budgets)

## NIGHTMARE и Completion Gate

```mermaid
flowchart TD
    REGISTER["Register scope, evidence criteria and auditor key"] --> QUOTA["Read fresh quota and arm the wake-up"]
    QUOTA --> UNLAZY["Activate pinned Unlazy and lint the tree"]
    UNLAZY --> RUN["Execute and checkpoint verified stages"]
    RUN -->|"Quota unavailable"| WAIT["Wait for reset and grace period"]
    WAIT -->|"Desktop heartbeat or CLI supervisor"| QUOTA
    RUN -->|"Graph complete"| SIGN["Independent auditor signs current evidence"]
    SIGN --> GATE["Completion Gate verifies signature, evidence and tree"]
    GATE -->|"Pass"| DONE["Close job and controller alarm"]
    GATE -->|"Unmet criterion"| REPAIR["Record failure and repair"]
    REPAIR --> RUN
```

CLI под Windows может продолжить сохранённое задание при явном разрешении. В Codex Desktop требуется отложенное сообщение в том же чате, повторная проверка квоты при возобновлении и один исполнитель. После приёмки контроллер закрывает свой будильник. Расписание Desktop отменяется отдельно. Unlazy проверяет зарегистрированное дерево приёмки. Completion Gate проверяет актуальность доказательств, подпись закреплённого аудитора и результат повторного прогона проверки дерева. [Жизненный цикл и границы доверия](docs/architecture/overview.md#nightmare-and-completion-gate)

## Интеграции

| Компонент | Роль в 6.3.3 |
| --- | --- |
| Graphify | Локальный AST-граф кода и выбор затронутых тестов при включении. |
| Unlazy | Закреплённые оригинальные парсер, линтер и проверка дерева приёмки. |
| Context7 и Scrapling | Получение документации с учётом версии и извлечение согласованных публичных данных. |
| Magpie и Orca | Явный маршрут через модельный шлюз и наблюдение за локальными изолированными копиями. |
| llama.cpp, Ollama и LM Studio | Опциональный локальный запуск моделей. |
| NVIDIA и OpenRouter | Внешние каталоги и согласованные запросы к моделям. |

[Матрица интеграций](docs/integrations/README.md) содержит оригинальные версии, зависимости, ограничения и охват испытаний. [Лицензионные уведомления](THIRD_PARTY_NOTICES.md) перечисляют распространяемый сторонний код.

## Установка и разработка

Установщик предназначен для Windows и требует Python 3.11+. Git нужен для графа и изолированных рабочих копий. Приёмка в NIGHTMARE использует Node.js и OpenSSH. Для нативных модельных этапов потребуется совместимый Codex с активным входом.

```powershell
.\Install.cmd --dry-run
.\Install.cmd
```

В клонированном репозитории выполните `python -B -m unittest discover -s tools -p 'test_*.py'` и `python -B scripts/build_portable.py` в описанной среде. [Установка, обновление, откат и воспроизводимая сборка](docs/installation/README.md) · [Как внести изменения](CONTRIBUTING.md)

## Исследования и ограничения

ANTOS проверяет вычислительные аналоги разделения труда, функциональных групп, порогового рекрутирования, стигмергических сигналов, коллективной памяти, подкрепления и испарения феромонов и переключения состояний. Экономия ресурсов и переносимость этих результатов остаются исследовательскими гипотезами. Живой выбор между тремя ролями, внешняя генерация и возобновление после сброса квоты требуют отдельных испытаний помимо офлайн-регрессий. [Методика экспериментов](docs/research/README.md) · [Аудит реализации](docs/reports/implementation-audit.md) · [Безопасность](SECURITY.md)

Собственный код ANTOS лицензируется по [Apache 2.0](LICENSE). Включённые файлы сторонних авторов сохраняют [оригинальную лицензию](tools/unlazy/LICENSE.txt).
