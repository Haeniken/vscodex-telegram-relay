![VS Codex Telegram Relay](docs/relay.svg)

**English** · [Русский](README.ru.md)　 | 　[Install](#installation) · [Controls](#controls) · [Configuration](#configuration) · [Troubleshooting](#troubleshooting)

[![Tests](https://github.com/Haeniken/vscodex-telegram-relay/actions/workflows/tests.yml/badge.svg)](https://github.com/Haeniken/vscodex-telegram-relay/actions/workflows/tests.yml)
![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-326d98)
![WSL 2](https://img.shields.io/badge/WSL_2-x86__64-147b74)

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

Tap **Menu** next to Telegram’s message field to see commands with short descriptions in the selected language. The relay registers them only in the owner’s private chat. A custom Web App button stays in place. You can also type the commands directly.

- `/menu` opens the dashboard here. `/home` opens **Codex · Controls and limits** or gives you a link to it from another topic.
- On a new installation the relay creates the controls topic at startup, after sign-in if TOTP is enabled. If you delete it, only `/home` creates it again with a fresh dashboard. Restarting the service and checking quota leave it deleted. The old Telegram messages stay deleted. You can still check `/limits` in General.
- Use `/dialogs` to open a saved conversation. Tap **＋** to create its Telegram topic. The relay also creates a missing conversation topic the next time it forwards a message there.

After you choose a language, `/start` opens the dashboard. Use `/language` or **Settings** → **Language** to switch between English and Russian. The choice is saved for this bot and owner across service restarts. Older installations without a saved choice inherit the language of the controls panel. Your messages and Codex output keep their original language.

| Telegram button | What happens |
| --- | --- |
| **Chats** · **Active** | Browse saved or currently active conversations. Each topic shows the dialog name above progress and answers. |
| **Controls** · **More** | Open a topic’s actions. Use **Home** to return to the dashboard. |
| **Steer now** | Send your draft to the current turn. If that turn has changed, the correction is rejected. The first reply to a matched correction uses a regular notification. |
| **Add to queue** · **Queue** | Queue the next message once or inspect pending messages. The relay attempts to load an unloaded conversation in a matching editor window. |
| **Load in Codex** | Resume a saved conversation in the same project. Pending tasks may start. No duplicate prompt is submitted. |
| **Reply** · **Write a reply** | Answer questions using a suggested option or free text. For long options, read the numbered list and tap the matching button, such as **Option 2**. Tap **Send reply** to confirm. If the task is disconnected, **Add to queue** submits the reply as the next message. Sensitive fields and command approvals stay in VS Code. |
| **New chat** | From a topic known to the editor, choose a model and reasoning effort. Ultra appears for supporting models. Tap Telegram’s **Reply** on the prompt and enter your task. Review **Model** and **Effort**, then tap **Create and start**. New threads start read-only with approvals on request. |
| **History** | View up to three recent messages per side from the available history. |
| **Limits** · **Settings** | Check remaining capacity and reset times. Toggle **Answers and progress**, **My messages** or **Limit changes**. |
| **Mute** · **Unmute** | Pause or resume delivery for a single topic. |

**By default, text and supported attachments in a linked chat topic go directly to the queue.** An idle editor can start work within seconds. The bot handles messages that start with `/` locally. Even unknown commands with arguments stay out of the queue. To send an absolute path, put words before it, for example “Check /srv/project”.

While the message is waiting, **Cancel** removes just that message. During an active task, **Send now** steers that task with the queued text. This may interrupt the current response. The buttons expire after ten minutes, on lock or on service restart.

To review text first, enable **Settings** → **Confirm sending**. The choice survives restarts. In this mode the bot shows a ten-minute draft with **Add to queue**, **Cancel** and, during an active task, **Steer now**. Answers to questions and new chat launches always require confirmation.

In both modes, the bot removes its temporary “🕓 Message added to the queue” notice once it sees that the message has left the queue. Your original text, replies, errors and the results of **Cancel** and **Send now** stay visible.

**My messages** is off by default. When enabled, new prompts and accepted corrections from VS Code appear silently under **You** across all projects with forwarding enabled. **Answers and progress** and **Mute** apply. Messages submitted through Telegram do not echo back. Use **History** to view earlier text. File attachments and editor context are excluded. Automatic redaction can miss sensitive information.

The relay checks quota every minute. The default in **Settings** is **Limits · Separate messages**. Each check that detects a change in remaining quota sends one new message covering all changes to the controls topic. Tap the mode button to switch to **Limits · One card**. The first change creates a card showing remaining limits and reset times. The relay updates it in place with the last successful check time even when percentages stay the same. Turn off **Limit changes** to disable notifications in either mode.

Monitoring and history reads do not initiate model turns. Explicit tasks, accepted corrections and resumed queued work can consume quota.

If VS Code has just started, open any Codex conversation in the matching project. The relay confirms that a message has been queued and updates the same card with the editor connection result. It waits up to ten minutes for the editor to become available. Every five seconds it checks that the same messages are still queued. A queue change, ambiguous window or unconfirmed resume stops the retry. It never submits the prompt again.

Long options appear in full in the question. Select a numbered button or tap **Write a reply** and send your text in the same topic within ten minutes. Typing a reply does not pause a running task. If it finishes before you confirm and nobody has answered or started a new turn, review the question and your reply. Tap **Add to queue** to send them together once as the next message. Nothing is queued automatically.

Markdown tables use [native Telegram tables](https://core.telegram.org/bots/api#inputrichblocktable). Oversized tables and tables that Telegram rejects are shown as a list of rows.

The relay sends one notification when it detects context compaction in a connected editor. It checks every two seconds, so very short events can finish between checks. **Answers and progress** and **Mute** apply to these notices.

### Stop a task and manage the queue

After updating the bridge, run **Developer: Reload Window** once in VS Code. Open a conversation in the project.

- In the Telegram topic, send `/stop` or tap **Stop task**, then confirm with **Yes, stop**. The quick ⏹ **Stop** button sends the request **without confirmation**.
- Stopping a task pauses the queue for that chat, even across relay restarts. ▶ **Resume** starts the first waiting message as a new task. The interrupted task stays stopped. Even if the queue was empty when you stopped, the next message waits for **Resume**.
- Send `/queue` or tap the **Queue** count under the latest answer or progress update. In a chat started from **All**, the same controls appear under the launch confirmation until the first update. Use **Model** to change the model or **More** for the full controls.

Select a message number in the list. **Up** and **Down** move it one position. To delete it, tap **Remove** → **Yes, remove**. To remove all waiting messages, use **Clear queue** → **Yes, clear** in the list.

For plain text, tap **Edit** and use Telegram’s **Reply** on the bot’s prompt to send the replacement. A separate message can become a new task. Check the preview and tap **Apply**. Editing does not pause the queue. If the list changes, tap **Refresh** and select the message again.

### Attachments from Telegram

Send a photo or file in a chat topic. You can put the task in its caption. To start a chat, send the attachment from **All** and tap **Create and start**. With `/new`, use **Reply** on the bot's prompt to send the file. Send commands and sign-in codes separately.

- Photos and JPG, PNG and WebP files arrive in the editor as images. For screenshots with small text, send the original PNG as a file.
- For nonempty UTF-8 `.md` and `.txt` files, the relay includes the filename and contents in a separate text block. Put instructions in the caption. Telegram previews and history show only the text file's name.
- One album becomes one task. Each message or album allows up to 10 files, totaling up to 6 MiB of images and 128 KiB of text files. If any file fails to download or pass validation, the relay rejects the entire message.

**Confirm sending** also applies to attachments. When confirmation is required, downloads start only after you confirm. You can move or remove the whole message in the queue. To change the caption, cancel and resend the message.

The relay processes files in memory. The contents become part of the chat history in WSL and are sent to the model. Responses may quote the files. Send only material you are comfortable sharing for processing.

After upgrading, wait for active tasks to finish and run `Developer: Reload Window` once in VS Code to enable attachments for new chats and live corrections.

### Start a chat from All

1. Open a chat in a local VS Code folder. If only one folder is available, the relay suggests it and the defaults from the editor’s model catalog. The first confirmed launch saves the folder. If that folder is unavailable or open in multiple windows, the relay asks you to choose a project.
2. To change the default folder or save a model and reasoning effort, open **Settings** → **New chats** in Telegram. Choose the settings and tap **Save**. Use **Clear defaults** to remove the preset.
3. Send your first message from **All**. When Telegram creates a new private topic, the bot keeps the text as a draft for up to ten minutes. Review the settings or change them for this chat only. Even with saved defaults, you must tap **Create and start**.

The relay sends your first message once and uses the same topic for replies. Until VS Code supplies a title, the bot uses a short excerpt from the first line of your message or the filename. It keeps a generic title if neither is safe to display. The topic follows the editor title when it becomes available. In a linked topic, `/new` starts a separate chat in the same project.

### Change the model in an existing chat

In a linked topic, send `/model`, tap **Model** or open **Controls** → **Model and effort**. Choose a model and reasoning effort, then tap **Apply**. The change applies to future turns, including messages still in the queue. A reply already in progress continues with its original settings.

### Choose which updates to receive

Open **Settings** and keep **Answers and progress** on. Use the two filters independently across all chats.

- Turn off **Reasoning summaries** to hide automatic 💡 Summary messages.
- Turn off **Progress and plans** to hide progress updates, plans and partial answers. Final answers, questions and direct replies to corrections still arrive.

Both filters start on and remember your choice after a restart. **History** still shows recent messages. Turning a filter back on only affects new updates. **Limit changes** works independently.

## Configuration

The wizard writes `~/.config/vscodex-telegram-relay/config.toml`. See the [schema example](config.example.toml). The sample uses invalid zero IDs to prevent accidental routing.

| Key | Value |
| --- | --- |
| `owner_id` | Positive Telegram user ID from pairing. The owner's private chat is the only destination. Group and channel IDs are rejected. |
| `bot_id` | Numeric bot identity checked against `getMe`. The username and topic links are derived at startup. |
| `max_topics` | 1–50 conversation topics, default 10. The control topic is separate. |
| `timezone` | IANA time zone for quota displays, default `UTC`. |
| `totp_enabled` | Optional authenticator check. Defaults to `false` on new and existing installations. Use the wizard below to enable it. |
| `totp_hours` | Whole hours of access after unlocking, from 1 to 168. Default 12. Activity does not extend the session. |

Restart the service after editing settings. To change the bot, owner or token, stop the service, run `/usr/bin/python3 configure.py` again from the checkout and start the service. Disable TOTP before changing the bot or owner. Pairing preserves the topic limit and time zone.

### Optional authenticator codes (TOTP)

For an existing installation, [update the service](#maintenance) first, including the `install.py` step. Your pairing is preserved.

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
4. Send `/lock` to lock immediately. Service restarts preserve the original expiry, including downtime. For example, a 12-hour session started at 09:00 expires at 21:00 even if the service was offline for two hours. Sign in once after upgrading from a version that did not save session expiry. Pairing again ends the session. Locking pauses controls and notifications. Active tasks continue in VS Code. Pending updates may arrive after the next unlock. A pending question may return as a new card. Enter any unfinished reply again.

**Unlocking applies to every device signed in to the paired Telegram account.** Anyone with an active Telegram session can use the relay until it locks. Messages already in Telegram remain visible.

To replace a key, repeat the commands above. To disable TOTP, even after losing your phone, replace `enable --hours 12` with `disable`. This requires local WSL access only.

## Privacy and retention

- The bot token lives in `~/.config/vscodex-telegram-relay/bot.token`. Configuration files are owner-only (`0600`) inside a private directory (`0700`). Use [BotFather](https://t.me/BotFather) to revoke an exposed token.
- The relay forwards user-facing messages, plans and available summaries. It excludes raw reasoning and command logs. Automatic redaction can miss secrets in assistant output. Telegram messages can be copied or forwarded.
- The first launch seeds the latest history without bulk export. SQLite under `~/.local/state/vscodex-telegram-relay/` stores routing, titles, delivery identifiers, hashes and quota snapshots per bot and owner. Drafts and question cards expire on restart. The editor bridge uses a private Unix socket.
- **Rotation deletes the least recently active Telegram topic and all its messages** beyond the configured limit. Lowering the limit can trigger deletion. Codex history remains in WSL. Reopening a topic does not restore deleted Telegram messages.

## Maintenance

```bash
cd ~/vscodex-telegram-relay
git pull --ff-only
/usr/bin/python3 install.py
systemctl --user daemon-reload
systemctl --user restart vscodex-telegram-relay.service
```

Reload the VS Code window after updating the bridge. To disable the relay, run `systemctl --user disable --now vscodex-telegram-relay.service`, restore the previous `chatgpt.cliExecutable` setting and reload the window. To uninstall, remove the user unit from `~/.config/systemd/user/` and the installed directory `~/.local/share/vscodex-telegram-relay/`, then run `systemctl --user daemon-reload`. Credentials and state are separate from the installation.

## Troubleshooting

| Symptom | Check |
| --- | --- |
| Missing bundled executable | Check `~/.vscode-server/extensions/openai.chatgpt-*/bin/linux-x86_64/codex` in the same distribution. |
| No topics or HTTP 403 | Enable private topics, unblock the bot, send `/start` and check the pairing. |
| HTTP 401 or 409 | Check the token or stop competing pollers. Check for a webhook before retrying. |
| No live controls | Verify the printed executable path and reload VS Code. Open one conversation in the target project. If several windows match, select the intended conversation in the editor. |
| Unconfirmed delivery | Inspect **History** and **Queue** before resending. |

```bash
journalctl --user -u vscodex-telegram-relay.service -n 40 --no-pager
```

If the buttons beneath your message are missing, check **Queue** and **History** before resending. With confirmation enabled, send `/draft` in the same topic to show the latest active draft without submitting it. Drafts expire on restart.

### Tests

```bash
/usr/bin/python3 -B -m unittest -v
RUN_LOCAL_MOCK=1 /usr/bin/python3 -B -m unittest -v test_real
```

The optional integration suite runs the bundled app server with temporary profiles and a loopback provider. It needs no personal bot token or paid model requests.
