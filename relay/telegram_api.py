"""Small Telegram transport with one immutable private destination."""
import asyncio
import http.client
import json
import logging
import re
import ssl
import time

from relay.formatting import format_parts, literal, rich_message
from relay.settings import SetupError

logger = logging.getLogger(__name__)


class ConnectFailed(OSError):
    """No Telegram request has been written to this connection."""


class FileTooLarge(ValueError):
    """The requested file exceeds the remaining attachment budget."""


class ApiError(Exception):
    def __init__(self, response):
        self.code = response.get("error_code")
        self.wait = response.get("parameters", {}).get("retry_after", 2)
        detail = response.get("description", "").lower()
        self.missing_topic = self.code == 400 and any(k in detail for k in (
            "thread not found", "topic not found", "message_thread_invalid", "topic_id_invalid", "topic_deleted"))
        self.unchanged = self.code == 400 and ("not modified" in detail or "not_modified" in detail)
        self.missing_message = self.code == 400 and any(k in detail for k in (
            "message to edit not found", "can't be edited", "message_id_invalid"))
        self.invalid_format = self.code == 400 and ("entities" in detail or "entity" in detail)
        super().__init__(self.code)


def chunks(text, limit=3800):
    for part, _ in format_parts(literal(text), limit):
        yield part


def keyboard(rows, username=None):
    buttons = []
    for row in rows:
        result = []
        for label, key in row:
            op, _, arg = key.partition(":")
            button = {"text": label}
            if op == "topic" and arg.isdecimal() and int(arg) > 0:
                if not username or not re.fullmatch(r"[A-Za-z0-9_]+", username):
                    raise SetupError("Verify the bot username with getMe before creating links.")
                button["url"] = f"https://t.me/{username}/{arg}"
            else:
                button["callback_data"] = key
            if op in ("steer", "dialogs"):
                button["style"] = "primary"
            elif op == "resume_queue" or (op == "pick" and ":run:" in key) or (op == "q" and key.endswith(":send")):
                button["style"] = "success"
            elif op in ("stop", "halt") and arg:
                button["style"] = "danger"
            result.append(button)
        buttons.append(result)
    return {"inline_keyboard": buttons}


def authorized(update, owner, bot_id):
    message = update.get("message")
    query = update.get("callback_query")
    if query:
        message = query.get("message") or {}
        if message.get("from", {}).get("id") != bot_id:
            return False
    if not message or not message.get("date") or message.get("via_bot"):
        return False
    chat = message.get("chat", {})
    sender = (query or message).get("from", {})
    return (chat.get("type") == "private" and chat.get("id") == owner
            and sender.get("id") == owner and not sender.get("is_bot")
            and not message.get("sender_chat") and not message.get("forward_origin"))


class BotAPI:
    """The setup client can check the bot and receive a challenge, never send messages."""
    def __init__(self, token):
        self.token = token
        self.username = None
        self.lock = asyncio.Lock()
        self.next_send = 0

    @staticmethod
    def _connect(conn, timeout):
        # A failed handshake is safe to retry. Once connected, never replay the request.
        try:
            conn.connect()
        except ssl.SSLCertVerificationError:
            raise
        except OSError as exc:
            raise ConnectFailed(type(exc).__name__) from exc
        conn.sock.settimeout(timeout)

    def _post(self, method, data):
        conn = http.client.HTTPSConnection("api.telegram.org", timeout=4)
        try:
            self._connect(conn, 15 + data.get("timeout", 0) if method == "getUpdates" else 15)
            conn.request("POST", "/bot" + self.token + "/" + method, json.dumps(data).encode(),
                         {"Content-Type": "application/json"})
            response = conn.getresponse()
            if method == "getFile":
                # Metadata is tiny. Never follow redirects or read an unbounded error page.
                if response.status != 200:
                    raise OSError("File lookup failed")
                body = response.read(65537)
                if len(body) > 65536:
                    raise ValueError("Invalid file metadata")
                result = json.loads(body)
            else:
                result = json.loads(response.read())
        finally:
            conn.close()
        if not result.get("ok"):
            raise ApiError(result)
        return result["result"]

    async def call(self, method, **params):
        if method in {"sendMessage", "sendRichMessage", "deleteMessage", "createForumTopic", "deleteForumTopic",
                      "editForumTopic", "editMessageText", "editMessageReplyMarkup", "getChatMenuButton", "setChatMenuButton"}:
            if not isinstance(self, Telegram):
                raise ValueError("no private owner configured")
            params["chat_id"] = self.owner
        elif method in {"getMyCommands", "setMyCommands"}:
            if not isinstance(self, Telegram):
                raise ValueError("no private owner configured")
            params["scope"] = {"type": "chat", "chat_id": self.owner}
        elif method == "getFile":
            if not isinstance(self, Telegram) or set(params) != {"file_id"}:
                raise ValueError("Private file request required")
            if not isinstance(params["file_id"], str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,1024}", params["file_id"]):
                raise ValueError("Invalid file ID")
        elif method not in {"getMe", "getWebhookInfo", "getUpdates", "answerCallbackQuery"}:
            raise ValueError("unsupported operation")
        if method == "getUpdates":
            params["allowed_updates"] = ["message", "callback_query"]
        return await self._transfer(method, self._post, method, params)

    @staticmethod
    async def _transfer(method, operation, *args):
        for attempt in range(3):
            try:
                return await asyncio.to_thread(operation, *args)
            except ConnectFailed as exc:
                logger.warning("Telegram %s connection failed (%s), attempt %d/3",
                                method, type(exc.__cause__).__name__, attempt + 1)
                if attempt == 2:
                    raise
                await asyncio.sleep(.25 * (attempt + 1))
            except (OSError, http.client.HTTPException, json.JSONDecodeError) as exc:
                logger.warning("Telegram %s request failed (%s)", method, type(exc).__name__)
                raise
            except ApiError as exc:
                if exc.code != 429 or attempt == 2:
                    raise
                await asyncio.sleep(min(120, max(1, exc.wait)))

    async def check(self, expected_id=None):
        me = await self.call("getMe")
        if (me.get("is_bot") is not True or type(me.get("id")) is not int
                or not re.fullmatch(r"[A-Za-z0-9_]+", me.get("username") or "")):
            raise SetupError("Invalid getMe response.")
        if expected_id is not None and me["id"] != expected_id:
            raise SetupError("Bot ID mismatch. Run configure.py to pair this bot.")
        if not me.get("has_topics_enabled"):
            raise SetupError("Enable topics in private chats for this bot in BotFather.")
        self.bot_id = me["id"]
        self.username = me["username"]
        if (await self.call("getWebhookInfo")).get("url"):
            raise SetupError("This bot has a webhook. Use a dedicated bot for polling.")


class Telegram(BotAPI):
    def __init__(self, token, owner):
        if type(owner) is not int or owner <= 0:
            raise ValueError("private owner required")
        super().__init__(token)
        self.owner = owner

    def _file_bytes(self, path, limit):
        # Only accept a relative path returned by getFile. No redirects, URI escapes or dot segments.
        if (not isinstance(path, str) or len(path) > 512 or
                not re.fullmatch(r"(?:[A-Za-z0-9_-]+/)*[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)*", path)):
            raise ValueError("Invalid file path")
        conn = http.client.HTTPSConnection("api.telegram.org", timeout=4)
        try:
            self._connect(conn, 15)
            conn.request("GET", "/file/bot" + self.token + "/" + path)
            response = conn.getresponse()
            if response.status != 200 or response.getheader("Content-Encoding", "identity") != "identity":
                raise OSError("File download failed")
            media_type = response.getheader("Content-Type", "application/octet-stream").partition(";")[0].strip()
            if not re.fullmatch(r"(?:application|binary)/octet-stream|text/(?:plain|x-markdown|markdown)|"
                                r"image/(?:jpg|jpeg|png|x-png|webp)", media_type, re.IGNORECASE):
                raise ValueError("Unexpected file type")
            length = response.getheader("Content-Length")
            if length is not None:
                if not re.fullmatch(r"[0-9]{1,20}", length):
                    raise ValueError("Invalid file length")
                if int(length) > limit:
                    raise FileTooLarge()
            data = response.read(limit + 1)
            if len(data) > limit:
                raise FileTooLarge()
            if not data or (length is not None and len(data) != int(length)):
                raise ValueError("Incomplete file")
            return data
        finally:
            conn.close()

    async def download_file(self, file_id, limit):
        if type(limit) is not int or limit <= 0:
            raise FileTooLarge()
        info = await self.call("getFile", file_id=file_id)
        if not isinstance(info, dict) or not info.get("file_path"):
            raise ValueError("Invalid file metadata")
        size = info.get("file_size")
        if size is not None:
            if type(size) is not int or size <= 0:
                raise ValueError("Invalid file size")
            if size > limit:
                raise FileTooLarge()
        data = await self._transfer("download", self._file_bytes, info["file_path"], size or limit)
        if size is not None and len(data) != size:
            raise ValueError("Incomplete file")
        return data

    async def sync_commands(self, commands):
        current = await self.call("getMyCommands")
        button = await self.call("getChatMenuButton")
        if current != commands:
            await self.call("setMyCommands", commands=commands)
        if button.get("type") == "default":
            await self.call("setChatMenuButton", menu_button={"type": "commands"})

    async def output(self, method, **data):
        async with self.lock:
            await asyncio.sleep(max(0, self.next_send - time.monotonic()))
            self.next_send = time.monotonic() + 1.05
            return await self.call(method, **data)

    async def topic(self, name):
        palette = (0x6FB9F0, 0xFFD67E, 0xCB86DB, 0x8EEE98, 0xFF93B2, 0xFB6F5F)
        result = await self.output("createForumTopic", name=name[:100],
                                   icon_color=palette[sum(name.encode()) % len(palette)])
        return result["message_thread_id"]

    async def remove_topic(self, topic):
        if type(topic) is not int or topic <= 1:
            raise ValueError("invalid private topic")
        try:
            if await self.output("deleteForumTopic", message_thread_id=topic) is not True:
                raise RuntimeError("topic deletion not confirmed")
        except ApiError as exc:
            if not exc.missing_topic:
                raise

    async def rename(self, topic, name):
        try:
            await self.output("editForumTopic", message_thread_id=topic, name=name[:100])
        except ApiError as exc:
            if not exc.unchanged:
                raise

    async def _text(self, method, part, entities, **data):
        data.update(text=part, link_preview_options={"is_disabled": True})
        try:
            return await self.output(method, entities=entities, **data)
        except ApiError as exc:
            if not entities or not exc.invalid_format:
                raise
            return await self.output(method, **data)

    async def send(self, topic, text, rows=None, quiet=False, *, reply_to=None):
        data = {"disable_notification": quiet, "protect_content": False}
        if topic:
            data["message_thread_id"] = topic
        if reply_to:
            data["reply_parameters"] = {"message_id": reply_to, "allow_sending_without_reply": True}
        rich = rich_message(text)
        if rich:
            markup = {"reply_markup": keyboard(rows, self.username)} if rows else {}
            try:
                sent = await self.output("sendRichMessage", rich_message=rich, **data, **markup)
                return sent["message_id"]
            except ApiError as exc:
                # Retry as text only after a definite refusal, never on a lost response.
                if exc.missing_topic or exc.code not in (400, 404):
                    raise
        pieces = format_parts(text)
        for i, (part, entities) in enumerate(pieces):
            if rows and i == len(pieces) - 1:
                data["reply_markup"] = keyboard(rows, self.username)
            sent = await self._text("sendMessage", part, entities, **data)
            data.pop("reply_parameters", None)
        if pieces:
            return sent["message_id"]

    async def set_buttons(self, message_id, rows):
        try:
            await self.output("editMessageReplyMarkup", message_id=message_id,
                              reply_markup=keyboard(rows, self.username))
        except ApiError as exc:
            if not exc.unchanged:
                raise

    async def clear_buttons(self, message_id):
        try:
            await self.output("editMessageReplyMarkup", message_id=message_id, reply_markup=keyboard([]))
        except ApiError as exc:
            if not (exc.missing_message or exc.missing_topic or exc.unchanged):
                raise

    async def panel(self, topic, text, rows, message_id=None):
        pieces = format_parts(text)
        if message_id and len(pieces) == 1:
            try:
                await self._text("editMessageText", *pieces[0], message_id=message_id,
                                 reply_markup=keyboard(rows, self.username))
                return message_id
            except ApiError as exc:
                if exc.unchanged:
                    return message_id
                if not exc.missing_message:
                    raise
        return await self.send(topic, text, rows, quiet=True)
