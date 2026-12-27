# Changelog · История изменений

[English](#english) · [Русский](#русский)　 | 　[README](README.md) · [Руководство](README.ru.md)

## English

### 2026-12-28

- Background scans skip unchanged conversation markers and skip toolbar polling when there are no visible controls.
- The repository groups Python modules in [`relay/`](relay/), deployment files in [`deploy/`](deploy/) and automated tests in [`tests/`](tests/). The guides and GitHub Actions use the same discovery command.
- [Telegram chat controls][pr2] by [Finidy07][contributor] added direct queue submission, draft recovery, per-chat controls, editable queues, model selection, new chats from **All**, photos, albums and text files.
- [The same update][pr2] added private commands, optional forwarding of your VS Code messages, a single quota card, context compaction notices, Telegram tables and persistent sign-in expiry. The merge includes optional send confirmation and separate filters for reasoning summaries and progress.
- [Code quality checks][lint] cover the relay, editor bridge and bundled QR generator. Regression tests cover background retries, observer shutdown, malformed responses and the installer’s Python version check.
- [MIT licensing][license] covers the relay and includes the notice in local installations.
- The [English](README.md) and [Russian](README.ru.md) guides document commands, defaults, question cards and file limits.

### 2026-12-27

- [Initial public release][initial] with private Telegram topics, parallel VS Code conversations, live corrections, question cards, quota alerts, topic rotation and a WSL user service.
- [Automatic loading][resume] retries queued conversations when the matching VS Code project becomes available.
- [English and Russian controls][languages] include language selection during setup and in Telegram.
- [Optional TOTP authentication][pr1] by [Finidy07][contributor] includes offline QR enrollment, sign-in prompts and numbered buttons for long choices. [Pending questions][unlock] refresh after unlocking.

## Русский

### 28 декабря 2026

- Бот пропускает повторную запись неизменившихся отметок в базе и не опрашивает редактор для обновления кнопок, когда нет видимых панелей.
- Модули Python перенесены в [`relay/`](relay/), адаптер и файл службы в [`deploy/`](deploy/), автотесты в [`tests/`](tests/). В инструкциях и GitHub Actions используется одна команда запуска.
- [Управление диалогами из Telegram][pr2] от [Finidy07][contributor] добавило прямую отправку в очередь, восстановление кнопок черновика, управление задачами, редактирование очереди, выбор модели, запуск из вкладки **Все**, фото, альбомы и текстовые файлы.
- [В том же обновлении][pr2] появились команды в личном чате, пересылка своих сообщений из VS Code по выбору пользователя, единая карточка лимитов, уведомления о сжатии контекста и таблицы Telegram. Срок входа сохраняется после перезапуска. При слиянии добавлены подтверждение отправки по выбору пользователя и отдельные фильтры сводок рассуждений и хода работы.
- [Проверка кода][lint] охватывает бота, адаптер редактора и встроенный генератор QR-кодов. Тесты проверяют повтор фоновых операций, завершение процесса наблюдения, некорректные ответы сервисов и проверку версии Python при установке.
- Для проекта выбрана [лицензия MIT][license]. Установщик копирует её текст вместе с программой.
- В руководствах [на английском](README.md) и [на русском](README.ru.md) описаны команды, настройки по умолчанию, карточки вопросов и ограничения на вложения.

### 27 декабря 2026

- [Первая публикация][initial] с темами в личном чате Telegram, параллельными диалогами VS Code, корректировками, карточками вопросов, уведомлениями о лимитах, ротацией тем и пользовательской службой WSL.
- [Автозагрузка диалогов][resume] повторяет попытку открыть диалог с очередью, когда нужный проект становится доступен в VS Code.
- [Английский и русский интерфейсы][languages] позволяют выбрать язык при настройке и в Telegram.
- [Дополнительная защита TOTP][pr1] от [Finidy07][contributor] включает создание QR-кода без сети и подсказки для входа. В том же обновлении появились кнопки с номерами для длинных вариантов ответа. [Ожидающие вопросы][unlock] обновляются после разблокировки.

[contributor]: https://github.com/Finidy07
[pr2]: https://github.com/Haeniken/vscodex-telegram-relay/pull/2
[pr1]: https://github.com/Haeniken/vscodex-telegram-relay/pull/1
[lint]: https://github.com/Haeniken/vscodex-telegram-relay/commit/46e8a1ba1e4747c02de3ae99624231011d18e7e2
[license]: https://github.com/Haeniken/vscodex-telegram-relay/commit/8897687a49f964bf3865a1ac7389e69f498ff089
[initial]: https://github.com/Haeniken/vscodex-telegram-relay/commit/fcdf151dfadaa117912f30caacc8002ca2934522
[resume]: https://github.com/Haeniken/vscodex-telegram-relay/commit/ba27e4165c7f9ca14d19fd58614d91554e912824
[languages]: https://github.com/Haeniken/vscodex-telegram-relay/commit/1c86492420163f291e06499ce8074bc055b4c8ed
[unlock]: https://github.com/Haeniken/vscodex-telegram-relay/commit/6d8d61b07c0de501e7559122b307f7f0876a84e4
