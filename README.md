![VS Codex Telegram Relay](docs/relay.svg)

**English** · [Русский](README.ru.md)　 | 　[Install](#installation) · [Controls](#controls) · [Configuration](#configuration) · [Troubleshooting](#troubleshooting) · [Changelog](CHANGELOG.md#english)

[![Tests](https://github.com/Haeniken/vscodex-telegram-relay/actions/workflows/tests.yml/badge.svg)](https://github.com/Haeniken/vscodex-telegram-relay/actions/workflows/tests.yml)
![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-326d98)
![WSL 2](https://img.shields.io/badge/WSL_2-x86__64-147b74)
[![License MIT](https://img.shields.io/badge/License-MIT-22845b)](LICENSE)

Follow several Codex sessions from a private Telegram chat. Each VS Code conversation gets its own topic. Send a correction while Codex is working, queue the next task or answer a question from your phone.

The relay runs inside WSL under your Linux account. It uses the Codex extension's bundled app server and Telegram long polling. No public endpoint, Python packages or separate model API key are required. Choose English or Russian during setup and switch languages in Telegram at any time.

> [!IMPORTANT]
> The paired Telegram account can send instructions to the projects accessible through this VS Code profile. New public updates from top-level VS Code sessions across **all projects** are forwarded by default. Use a personal bot and a trusted account. Read [Privacy and retention](#privacy-and-retention) before starting the service.

## Installation

### 1. Prepare VS Code and WSL

- Use [VS Code with WSL 2](https://code.visualstudio.com/docs/remote/wsl) on x86-64, a Linux home directory and [systemd enabled in WSL](https://learn.microsoft.com/en-us/windows/wsl/systemd). Ubuntu 24.04 includes a suitable system Python.
- Open the project in a WSL window. Install the [Codex extension](https://marketplace.visualstudio.com/items?itemName=openai.chatgpt) on the **WSL side**, sign in and open a conversation. Use the default Codex profile (`~/.codex`) and stable VS Code extension directory.
- Run the commands below inside WSL as the same Linux user as VS Code. Use `/usr/bin/python3` 3.11 or newer, Git, CA certificates and tzdata. Check the user service manager.

```bash
/usr/bin/python3 --version
systemctl --user is-active default.target
```

The second command should print `active`. The tested combination is Python 3.12 and the extension's bundled Codex 0.177.4. The integration uses experimental app-server methods. A separate CLI on `PATH` does not replace the bundled binary.

### 2. Create a Telegram bot

1. Open the verified [@BotFather](https://t.me/BotFather) in Telegram. Send [`/newbot`](https://core.telegram.org/bots/tutorial), choose a display name and an available username ending in `bot`.
2. Keep the token private. The setup wizard accepts it through a hidden terminal prompt. Never put it in a command, a Git file or a message to the new bot.
3. In BotFather open `/mybots`, select your bot and enable [Topics in Private Chats](https://core.telegram.org/bots/features#topics-in-private-chats) in its settings. To start new chats from **All**, allow users to create topics. The relay can create topics for existing chats on its own.
4. Open your new bot's **private chat** and tap **Start**. Keep the chat open for pairing.

An existing bot can continue sending outbound notifications elsewhere. Use a dedicated bot if another client reads its updates. The relay requires a single [`getUpdates` consumer](https://core.telegram.org/bots/api#getupdates) and refuses an active webhook. It never removes webhooks.

### 3. Install and pair

```bash
cd ~
git clone https://github.com/Haeniken/vscodex-telegram-relay.git
cd vscodex-telegram-relay
/usr/bin/python3 install.py
/usr/bin/python3 configure.py
```

The installer prints a JSON setting for VS Code. Keep it for step 4. Choose `1` for English (the default) or `2` for Russian. The wizard checks the token, private topics and webhook status. Send **the exact one-time `/start …` command** shown in the terminal to your bot within three minutes. Verify the bot username and numeric Telegram user ID in the terminal, then enter `y`. This discovers your ID without involving another bot.

### 4. Connect the editor and start the relay

In VS Code, run **Preferences: Open User Settings (JSON)**. Merge the `chatgpt.cliExecutable` entry printed by the installer, keeping the absolute Linux path. Save any previous value. When current tasks have finished, run **Developer: Reload Window** and open a Codex conversation in the project.

[This development setting](https://developers.openai.com/codex/ide/settings) applies to the VS Code application profile. A Linux path can interfere with other remote hosts or local Windows sessions. Use a separate profile if you switch environments.

```bash
systemctl --user daemon-reload
systemctl --user enable --now vscodex-telegram-relay.service
systemctl --user status vscodex-telegram-relay.service --no-pager
```

Look for `active (running)` and a **Codex · Controls and limits** topic in Telegram. Send `/menu`, open **Chats**, select a conversation and tap **History**. This checks access to saved messages without starting a model turn. The service starts with your WSL user manager. Live controls require a running VS Code window.

## Controls

Tap **Menu** next to Telegram’s message field or type a command. The bot registers commands in the owner’s private chat only. An existing Web App button stays in place. Progress updates and answers include the conversation title.

| Command | What it does |
| --- | --- |
| `/start` · `/menu` | Open the dashboard in this topic. If no language is set, `/start` asks you to choose one. |
| `/home` | Open **Codex · Controls and limits** or get a link to it. Use **Home** to return to the dashboard. |
| `/dialogs` · `/active` | Open **Chats** or **Active**. Tap **＋** next to a saved conversation to create its Telegram topic. |
| `/history` | In a linked topic, **History** shows up to three recent messages per side. Your text appears only with **My messages** and **Answers and progress** enabled in an unmuted chat. |
| `/settings` · `/language` | Open **Settings** or switch **Language**. The choice persists for this bot and owner. Prompts and answers keep their original language. |
| `/limits` | Check remaining capacity and reset times with **Limits**, including from General. |

The controls topic appears at startup, after sign-in if TOTP is enabled. If you delete it, only `/home` recreates it. The relay creates missing conversation topics when it forwards the next message. Use **Controls** or **More** for actions in a linked topic.

### Send a task or correct one in progress

**Text and supported attachments in a linked topic go straight to the queue by default.** An idle editor can start work within seconds. Monitoring and history reads do not start model turns. Tasks, accepted corrections and resumed queued work can consume quota.

- While your message is waiting, tap **Cancel** to remove it. During an active task, **Send now** sends it as a correction to that task. This can interrupt the current response.
- To review each message first, enable **Settings** → **Confirm sending**. Choose **Add to queue**, **Cancel** or, during an active task, **Steer now**. Use `/draft` in the same topic to bring back the latest draft controls.
- The buttons expire after ten minutes, on lock or on service restart. A correction targets the current task only. If the task changes, the relay rejects the correction. The first reply to a recognized correction uses a regular notification.

The relay handles text starting with `/` locally, including unknown commands. Put some text before an absolute path, such as “Check /srv/project”.

If the conversation is unloaded, open any Codex chat in the matching VS Code project. The relay checks for a suitable window every five seconds for up to ten minutes while the queue stays unchanged. A queue change, ambiguous window or unconfirmed load stops retries. **Load in Codex** opens the conversation without resubmitting the prompt. Queued work may start.

For up to 48 hours the bot tries to remove its temporary queue receipt once the message leaves the queue. Your message, replies, errors and results of **Cancel** or **Send now** stay visible.

### Answer a Codex question

For a separate question card with choices or a text input button, follow these steps.

1. Pick a suggested option if one fits. For long options, read the numbered list and tap the matching button, such as **Option 2**.
2. If the question allows free text, tap **Write a reply** and send your answer in the same topic within ten minutes.
3. Review your answer and tap **Send reply**. Card replies always require confirmation. Sensitive fields and command approvals stay in VS Code.

A card normally expires after an hour. If there is no connection to the active task, **Add to queue** sends your reply as the next message. Some tasks continue while you type. If a task finishes before confirmation and nobody has answered or started another task, the bot may offer **Add to queue**. Tap it to send the question and your reply together as the next message.

If a regular answer ends in a question mark, **Reply** shows a hint. Your next message follows **Confirm sending** and goes straight to the queue by default.

### Stop a task and manage the queue

- In the Telegram topic, send `/stop` or tap **Stop task**, then confirm with **Yes, stop**. The quick ⏹ **Stop** button sends the request **without confirmation**.
- Stopping a task pauses the queue for that chat, even across relay restarts. ▶ **Resume** starts the first waiting message as a new task. The interrupted task stays stopped. The pause also applies to an empty queue. Starting a different task in VS Code can clear the pause.
- Send `/queue` or tap the **Queue** count under the latest answer or progress update. In a chat started from **All**, the same controls appear under the launch confirmation until the first update. Use **Model** to change the model or **More** for the full controls.

Select a message number in the list. **Up** and **Down** move it one position. To delete it, tap **Remove** → **Yes, remove**. To remove all waiting messages, use **Clear queue** → **Yes, clear** in the list.

For plain text, tap **Edit** and use Telegram’s **Reply** on the bot’s prompt to send the replacement. A separate message can become a new task. Check the preview and tap **Apply**. Editing does not pause the queue. If the list changes, tap **Refresh** and select the message again.

### Attachments from Telegram

Send a photo or file in a chat topic. You can put the task in its caption. To start a chat, send the attachment from **All** and tap **Create and start**. With `/new`, use **Reply** on the bot's prompt to send the file. Send commands and sign-in codes separately.

- Photos and JPG, PNG and WebP files arrive in the editor as images. For screenshots with small text, send the original PNG as a file.
- For nonempty UTF-8 `.md` and `.txt` files, the relay includes the filename and contents in a separate text block. Put instructions in the caption. Telegram previews and history show only the text file's name.
- One album becomes one task. Each message or album allows up to 10 files, totaling up to 6 MiB of images and 128 KiB of text files. If any file fails to download or pass validation, the relay rejects the entire message.
- Each message must be at most ten minutes old when the relay processes it. Captions together may contain up to 4,096 characters including line breaks between captions. The relay rejects captions starting with `/` or consisting of exactly six digits, even when TOTP is off.

**Confirm sending** covers single attachments and albums. An album requires confirmation if this setting is on when any part arrives or when the relay processes the album. When confirmation is required, downloads start only after you confirm. You can move or remove the whole message in the queue. To change the caption, cancel and resend the message.

The relay processes files in memory. The contents become part of the chat history in WSL and are sent to the model. Responses may quote the files. Send only material you are comfortable sharing for processing.

### Start a new chat

In a topic associated with one VS Code window, use `/new` or **New chat** for a separate chat in the same project. Choose **Model** and **Effort**. Ultra appears for supporting models. Use Telegram’s **Reply** on the prompt to enter the task. Review the settings and tap **Create and start**. New chats start read-only with approvals on request.

To start from **All**, allow private topic creation in BotFather and follow these steps.

1. Open a chat in a local VS Code folder. If only one folder is available, the relay suggests it and the defaults from the editor’s model catalog. The first confirmed launch saves the folder. If that folder is unavailable or open in multiple windows, the relay asks you to choose a project.
2. To change the default folder or save a model and reasoning effort, open **Settings** → **New chats** in Telegram. Choose the settings and tap **Save**. Use **Clear defaults** to remove the preset.
3. Send your first message from **All**. When Telegram creates a new private topic, the bot keeps the text as a draft for up to ten minutes. Review the settings or change them for this chat only. Even with saved defaults, you must tap **Create and start**.

The relay sends your first message once and uses the same topic for replies. Until VS Code supplies a title, the bot uses a short excerpt from the first line of your message or the filename. It keeps a generic title if neither is safe to display. The topic follows the editor title when it becomes available.

### Change the model in an existing chat

With the conversation open in one connected VS Code window, send `/model` in its topic, tap **Model** or open **Controls** → **Model and effort**. Choose a model and reasoning effort, then tap **Apply**. The change applies to future turns, including messages still in the queue. A reply already in progress continues with its original settings.

### Notifications and defaults

Open **Settings** with `/settings`. The relay remembers your choices across restarts. Use **Mute** and **Unmute** for an individual chat.

| Setting | Default | Effect |
| --- | --- | --- |
| **Answers and progress** | On | Forward answers, questions, progress and context compaction notices. |
| **Reasoning summaries** | On | Forward available 💡 summaries. |
| **Progress and plans** | On | Forward progress updates, plans and partial answers. |
| **My messages** | Off | Silently forward the text of new prompts and accepted corrections from VS Code under **You** in unmuted chats across all projects. Telegram submissions do not echo back. |
| **Confirm sending** | Off | Show a draft before sending text or attachments in a linked topic. |
| **Limit changes** | On | Send quota updates to the controls topic independently of conversation filters. |

For final answers, questions and direct replies to corrections, keep **Answers and progress** on and turn off **Reasoning summaries** and **Progress and plans**. Re-enabling a filter applies only to new updates. **History** still shows recent messages. Context compaction notices follow **Answers and progress** and **Mute** even with both filters off.

**My messages** follows **Answers and progress** and per-chat muting. It excludes attachments and editor context. Review which projects are open before enabling it. Prompt text may contain sensitive information.

The relay checks quota every minute. Tap the quota mode in **Settings** to switch between two formats.

- **Limits · Separate messages** is the default. Each check that detects a change sends one message with all the changes. A drop of several points includes each percentage crossed.
- **Limits · One card** creates a card on the first change. Subsequent successful checks refresh the remaining capacity, reset times and timestamp in place, even when percentages stay the same.

The relay checks for context compaction every two seconds and sends one notice per detected event. Very short events may finish between checks. Markdown tables use [native Telegram tables](https://core.telegram.org/bots/api#inputrichblocktable). Oversized or rejected tables appear as a list of rows.

## Configuration

The wizard writes `~/.config/vscodex-telegram-relay/config.toml`. See the [schema example](config.example.toml). The sample uses invalid zero IDs to prevent accidental routing.

| Key | Value |
| --- | --- |
| `owner_id` | Positive Telegram user ID from pairing. The owner's private chat is the only destination. Group and channel IDs are rejected. |
| `bot_id` | Numeric bot identity checked against `getMe`. The username and topic links are derived at startup. |
| `max_topics` | 1–50 conversation topics, default 10. The control topic is separate. |
| `timezone` | IANA time zone for quota displays, default `UTC`. |
| `totp_enabled` | Optional authenticator check. Defaults to `false`. Use the wizard below to enable it. |
| `totp_hours` | Whole hours of access after unlocking, from 1 to 168. Default 12. Activity does not extend the session. |

Restart the service after editing settings. To change the bot, owner or token, stop the service, run `/usr/bin/python3 configure.py` again from the checkout and start the service. Disable TOTP before changing the bot or owner. Pairing preserves the topic limit and time zone.

### Optional authenticator codes (TOTP)

After pairing, run these commands from the checkout in a private WSL terminal.

```bash
systemctl --user stop vscodex-telegram-relay.service &&
/usr/bin/python3 -B configure.py --totp enable --hours 12 &&
systemctl --user start vscodex-telegram-relay.service
```

If setup fails, the service stays stopped. Fix the issue and repeat the commands.

1. Scan the QR code in your authenticator app. The wizard generates it offline with the bundled [Nayuki QR Code generator 1.8.0](https://github.com/nayuki/QR-Code-generator/blob/v1.8.0/python/qrcodegen.py) (MIT). No extra packages are required. If the terminal is too narrow, enter the setup key manually (TOTP, SHA-1, six digits, 30 seconds). Keep the QR code and key private. The key is stored in `~/.config/vscodex-telegram-relay/totp.secret` (`0600`).
2. Confirm the first code in the terminal. Wait for a **fresh code**, then send `/unlock 123456` with that code or just the six digits in the paired owner's private chat with the bot. The bot checks the code when it receives your message. Wait for confirmation, which can take a few seconds. The relay tries to delete each code and removes the prompt after sign-in when Telegram permits. Repeated codes do not extend the session.
3. The prompt shows the remaining attempts after a failed sign-in. Five failed attempts pause sign-in for five minutes. The bot shows when you can try again. Messages sent while locked are discarded. Resend them after signing in. The prompt follows you to the current topic when Telegram allows removal of the earlier message.
4. Send `/lock` to lock immediately. Service restarts preserve the original expiry, including downtime. For example, a 12-hour session started at 09:00 expires at 21:00 even if the service was offline for two hours. Pairing again ends the session. Locking pauses controls and notifications. Active tasks continue in VS Code. Pending updates may arrive after the next unlock. A pending question may return as a new card. Enter any unfinished reply again.

**Unlocking applies to every device signed in to the paired Telegram account.** Anyone with an active Telegram session can use the relay until it locks. Messages already in Telegram remain visible.

To replace a key, repeat the commands above. To disable TOTP, even after losing your phone, replace `enable --hours 12` with `disable`. This requires local WSL access only.

## Privacy and retention

- The bot token lives in `~/.config/vscodex-telegram-relay/bot.token`. Configuration files are owner-only (`0600`) inside a private directory (`0700`). Use [BotFather](https://t.me/BotFather) to revoke an exposed token.
- The relay forwards user-facing messages, plans and available summaries. It excludes raw reasoning and command logs. Automatic redaction can miss secrets in assistant output. Telegram messages can be copied or forwarded.
- The first launch seeds the latest history without bulk export. SQLite under `~/.local/state/vscodex-telegram-relay/` stores routing, titles, delivery identifiers, hashes and quota snapshots per bot and owner. Drafts and question cards expire on restart. The editor bridge uses a private Unix socket.
- **Rotation deletes the least recently active Telegram topic and all its messages** beyond the configured limit. Lowering the limit can trigger deletion. Codex history remains in WSL. Reopening a topic does not restore deleted Telegram messages.

## Maintenance

Wait for active tasks to finish, then update the installation in WSL. Pairing and settings are stored separately.

```bash
cd ~/vscodex-telegram-relay &&
git pull --ff-only &&
/usr/bin/python3 install.py &&
systemctl --user daemon-reload &&
systemctl --user restart vscodex-telegram-relay.service
```

Run **Developer: Reload Window** in VS Code and open a Codex conversation in the project.

To disable the relay, run `systemctl --user disable --now vscodex-telegram-relay.service`, restore the previous `chatgpt.cliExecutable` setting and reload the window. To uninstall, remove the user unit from `~/.config/systemd/user/` and the installed directory `~/.local/share/vscodex-telegram-relay/`, then run `systemctl --user daemon-reload`. Credentials and state are separate from the installation.

## Troubleshooting

| Symptom | Check |
| --- | --- |
| Missing bundled executable | Check `~/.vscode-server/extensions/openai.chatgpt-*/bin/linux-x86_64/codex` in the same distribution. |
| No topics or HTTP 403 | Enable private topics, unblock the bot, send `/start` and check the pairing. |
| HTTP 401 or 409 | Check the token or stop competing pollers. Check for a webhook before retrying. |
| No live controls | Verify the printed executable path and reload VS Code. Open one conversation in the target project. If several windows match, select the intended conversation in the editor. |
| Unconfirmed delivery | Inspect **History** and **Queue** before resending. |
| Missing buttons below your message | Check **Queue** and **History**. With confirmation enabled, send `/draft` in the same topic to show the latest active draft without submitting it. Drafts expire on restart. |

```bash
journalctl --user -u vscodex-telegram-relay.service -n 40 --no-pager
```

## Project layout

| Path in the checkout | Purpose |
| --- | --- |
| [`install.py`](install.py) · [`configure.py`](configure.py) | Install the relay, pair a bot and manage TOTP. |
| [`config.example.toml`](config.example.toml) | Configuration keys and defaults. Keep credentials outside the checkout. |
| [`bot.py`](bot.py) · [`relay/`](relay/) | Service entry point and Python modules for Telegram, Codex and local state. |
| [`deploy/vscode-bridge`](deploy/vscode-bridge) | VS Code adapter. Use the installed path printed by the installer in `chatgpt.cliExecutable`. |
| [`deploy/vscodex-telegram-relay.service`](deploy/vscodex-telegram-relay.service) | User service installed in `~/.config/systemd/user/`. |
| [`tests/`](tests/) · [`docs/`](docs/) | Automated tests and documentation assets. |

The installer copies the runtime to `~/.local/share/vscodex-telegram-relay/`. The service runs `bot.py` there and VS Code starts `~/.local/share/vscodex-telegram-relay/vscode-bridge`.

## Tests and linting

Run these commands from the repository root. The first discovers the full suite and skips integration tests by default. The second runs the optional Codex integration tests.

```bash
/usr/bin/python3 -B -m unittest discover -s tests -t . -v
RUN_LOCAL_MOCK=1 /usr/bin/python3 -B -m unittest -v tests.test_real
```

The optional integration suite runs the bundled app server with temporary profiles and a loopback provider. It needs no personal bot token or paid model requests.

For development, install Ruff separately and check the Python sources and the editor bridge from the repository root.

```bash
ruff check --isolated --target-version py311 . deploy/vscode-bridge
```

## License

The relay is available under the [MIT License](LICENSE). Keep the copyright and license notices with copies and substantial portions of the software. The bundled [QR Code generator](relay/vendor/qrcodegen.py) includes Project Nayuki’s MIT notice.
