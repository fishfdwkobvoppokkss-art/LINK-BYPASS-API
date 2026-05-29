"""
Event-driven bypass — no polling.
Send link to bot once → instantly get reply the moment bot responds.
"""

import time
import threading
import queue
import asyncio

from telethon import TelegramClient, events
from telethon.sessions import StringSession
from telethon.tl.types import MessageEntityUrl, MessageEntityTextUrl
from telethon.errors import UserAlreadyParticipantError

# Priority 1: group bot
DZHQ_BOT       = "DZHQ_BypassBot"
DZHQ_GROUP_URL = "https://t.me/+QC71c4PiFIM3ZjI9"

# Priority 2: DM bot
DM_BOT = "link_bypass_kd_bot"

_BOT_OWN_NAMES = {
    "link_bypass_kd_bot", "nick_bypass_bot", "link_bypass_11bot",
    "shortenermaster", "deeplinkbot", "linkbypass",
    "nickupdates", "nickbots", "nicksupport", "bypass_bots",
    "dzhq_bypassbot",
}


def _is_bot_link(url: str) -> bool:
    u = url.lower()
    if "t.me/" not in u and "telegram.me/" not in u:
        return False
    for name in _BOT_OWN_NAMES:
        if name in u:
            return True
    return False


# Telegram invite/group links that belong to the bypass SERVICE itself —
# the DZHQ bot sometimes sends these as promo text alongside the real result,
# so we must reject them as bypass outputs.
_SERVICE_LINKS = {
    DZHQ_GROUP_URL.rstrip("/"),               # https://t.me/+QC71c4PiFIM3ZjI9
}


def _valid_url(url: str, original: str) -> bool:
    if not url or not url.startswith("http"):
        return False
    if original and original.rstrip("/") in url:
        return False
    if _is_bot_link(url):
        return False
    # Block the bypass service's own group/invite links
    if url.rstrip("/") in _SERVICE_LINKS:
        return False
    return True


def _extract_link(msg, original: str):
    text = msg.text or getattr(msg, "message", "") or ""

    skip_kw = ("processing", "please wait", "just wait", "wait a moment",
               "generating", "fetching", "working on")
    if any(k in text.lower() for k in skip_kw):
        return None

    STRIP = "\"'<>[]() \t\n*_~`•●"

    try:
        if msg.buttons:
            for row in msg.buttons:
                for btn in row:
                    u = getattr(btn, "url", None)
                    if u and _valid_url(u, original):
                        return u
    except Exception:
        pass

    try:
        for ent in (msg.entities or []):
            if isinstance(ent, MessageEntityTextUrl):
                if _valid_url(ent.url, original):
                    return ent.url
    except Exception:
        pass

    try:
        for ent in (msg.entities or []):
            if isinstance(ent, MessageEntityUrl):
                u = text[ent.offset: ent.offset + ent.length].strip(STRIP)
                if _valid_url(u, original):
                    return u
    except Exception:
        pass

    for word in text.split():
        w = word.strip(STRIP)
        if _valid_url(w, original):
            return w

    return None


class Bypasser:
    def __init__(self, session_string: str, api_id: int, api_hash: str, account_index: int = 0):
        self.session       = session_string
        self.api_id        = api_id
        self.api_hash      = api_hash
        self.account_index = account_index
        self.is_banned     = False
        self.last_used     = 0.0
        self.success_count = 0
        self.fail_count    = 0
        self.bot_stats     = {
            DZHQ_BOT: {"success": 0, "fail": 0},
            DM_BOT:   {"success": 0, "fail": 0},
        }

        # job tuple: (url, result_queue, method)
        # method: "group" | "dm" | "both"
        self._job_queue: queue.Queue = queue.Queue()
        self._loop: asyncio.AbstractEventLoop = None
        self._client: TelegramClient = None
        self._ready = threading.Event()
        self._authorized = False
        self._group_entity = None
        self._group_joined = False
        self._dzhq_id: int = None
        self._dm_bot_id: int = None

        t = threading.Thread(target=self._worker, daemon=True)
        t.start()
        self._ready.wait(timeout=30)

    # ── Worker thread ─────────────────────────────────────────────────────────

    def _worker(self):
        self._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._loop)
        self._loop.run_until_complete(self._run())

    async def _run(self):
        acc = self.account_index + 1
        self._client = TelegramClient(
            StringSession(self.session),
            self.api_id,
            self.api_hash,
            loop=self._loop,
        )
        try:
            await self._client.connect()
            self._authorized = await self._client.is_user_authorized()
            print(f"[acc {acc}] connected, authorized={self._authorized}")
            if self._authorized:
                await self._ensure_group_joined()
                await self._resolve_bot_ids()
        except Exception as e:
            print(f"[acc {acc}] connect error: {e}")
            self._authorized = False

        self._ready.set()

        while True:
            try:
                job = self._job_queue.get(timeout=1)
            except queue.Empty:
                continue

            url, result_queue, method = job
            try:
                if method == "group":
                    result = await self._do_bypass_group(url)
                    if result:
                        self.bot_stats[DZHQ_BOT]["success"] += 1
                    else:
                        self.bot_stats[DZHQ_BOT]["fail"] += 1
                elif method == "dm":
                    result = await self._do_bypass_dm(url)
                    if result:
                        self.bot_stats[DM_BOT]["success"] += 1
                    else:
                        self.bot_stats[DM_BOT]["fail"] += 1
                else:
                    result = await self._do_bypass_both(url)
            except Exception as e:
                print(f"[acc {acc}] job error ({method}): {e}")
                result = None
            result_queue.put(result)

    # ── Resolve bot user IDs once on startup ──────────────────────────────────

    async def _resolve_bot_ids(self):
        acc = self.account_index + 1
        try:
            e = await self._client.get_entity(DZHQ_BOT)
            self._dzhq_id = e.id
            print(f"[acc {acc}] {DZHQ_BOT} id={self._dzhq_id}")
        except Exception as ex:
            print(f"[acc {acc}] Cannot resolve {DZHQ_BOT}: {ex}")
        try:
            e = await self._client.get_entity(DM_BOT)
            self._dm_bot_id = e.id
            print(f"[acc {acc}] {DM_BOT} id={self._dm_bot_id}")
        except Exception as ex:
            print(f"[acc {acc}] Cannot resolve {DM_BOT}: {ex}")

    # ── Group join ────────────────────────────────────────────────────────────

    async def _ensure_group_joined(self):
        acc = self.account_index + 1
        try:
            from telethon.tl.functions.messages import ImportChatInviteRequest

            hash_part = DZHQ_GROUP_URL.split("+")[-1]
            try:
                await self._client(ImportChatInviteRequest(hash_part))
                print(f"[acc {acc}] Joined DZHQ group via invite")
            except UserAlreadyParticipantError:
                print(f"[acc {acc}] Already in DZHQ group")
            except Exception as e:
                print(f"[acc {acc}] Group join note: {e}")

            self._group_entity = await self._client.get_entity(DZHQ_GROUP_URL)
            self._group_joined = True
            print(f"[acc {acc}] DZHQ group entity cached: {getattr(self._group_entity, 'title', '?')}")
        except Exception as e:
            print(f"[acc {acc}] Could not cache DZHQ group: {e}")
            self._group_joined = False

    # ── Event-driven group bypass (DZHQ_BypassBot) ────────────────────────────
    # DZHQ_BypassBot only works inside the group, not in DMs.
    # We send /b URL to the group and ONLY accept the reply that is a direct
    # reply to OUR message (reply_to_msg_id == sent.id) from the bot.
    # This prevents capturing other users' bypass results.

    async def _do_bypass_group(self, url: str):
        acc    = self.account_index + 1
        client = self._client

        if not self._group_joined or self._group_entity is None:
            await self._ensure_group_joined()
            if not self._group_joined:
                print(f"[acc {acc}] Group not available")
                return None

        if not self._dzhq_id:
            await self._resolve_bot_ids()
            if not self._dzhq_id:
                print(f"[acc {acc}] Cannot resolve DZHQ bot id")
                return None

        dzhq_id      = self._dzhq_id
        group_entity = self._group_entity

        future: asyncio.Future = self._loop.create_future()
        sent_id_holder = [None]   # filled after send

        async def _on_msg(event):
            msg     = event.message
            sent_id = sent_id_holder[0]
            # Only accept a message that is a direct reply to OUR sent message
            reply_to  = getattr(msg, "reply_to", None)
            reply_mid = getattr(reply_to, "reply_to_msg_id", None) if reply_to else None
            if sent_id is None or reply_mid != sent_id:
                return
            sender_id = getattr(msg, "sender_id", None) or \
                        getattr(getattr(msg, "from_id", None), "user_id", None)
            if sender_id != dzhq_id:
                return
            if getattr(msg, "out", False):
                return
            print(f"[acc {acc}] DZHQ group raw msg: {(msg.text or '')[:120]}")
            result = _extract_link(msg, url)
            if result and not future.done():
                future.set_result(result)

        async def _on_edit(event):
            msg     = event.message
            sent_id = sent_id_holder[0]
            reply_to  = getattr(msg, "reply_to", None)
            reply_mid = getattr(reply_to, "reply_to_msg_id", None) if reply_to else None
            if sent_id is None or reply_mid != sent_id:
                return
            sender_id = getattr(msg, "sender_id", None) or \
                        getattr(getattr(msg, "from_id", None), "user_id", None)
            if sender_id != dzhq_id:
                return
            print(f"[acc {acc}] DZHQ group raw edit: {(msg.text or '')[:120]}")
            result = _extract_link(msg, url)
            if result and not future.done():
                future.set_result(result)

        # Register BEFORE sending so a near-instant reply is never missed
        client.add_event_handler(_on_msg,  events.NewMessage(chats=group_entity))
        client.add_event_handler(_on_edit, events.MessageEdited(chats=group_entity))

        try:
            sent = await client.send_message(group_entity, f"/b {url}")
            sent_id_holder[0] = sent.id
            print(f"[acc {acc}] → group /b {url[:70]} (msg_id={sent.id})")
        except Exception as e:
            print(f"[acc {acc}] group send error: {e}")
            client.remove_event_handler(_on_msg,  events.NewMessage(chats=group_entity))
            client.remove_event_handler(_on_edit, events.MessageEdited(chats=group_entity))
            return None

        try:
            result = await asyncio.wait_for(future, timeout=35)
            print(f"[acc {acc}] DZHQ GOT: {result}")
            return result
        except asyncio.TimeoutError:
            print(f"[acc {acc}] DZHQ group timeout (35s)")
            return None
        finally:
            client.remove_event_handler(_on_msg,  events.NewMessage(chats=group_entity))
            client.remove_event_handler(_on_edit, events.MessageEdited(chats=group_entity))

    # ── Event-driven DM bypass (link_bypass_kd_bot) ───────────────────────────
    # Send URL once → handler fires the instant bot replies
    # Zero polling, zero spam

    async def _do_bypass_dm(self, url: str):
        acc    = self.account_index + 1
        client = self._client

        if not self._dm_bot_id:
            await self._resolve_bot_ids()
            if not self._dm_bot_id:
                print(f"[acc {acc}] Cannot resolve DM bot id")
                return None

        dm_bot_id = self._dm_bot_id

        future: asyncio.Future = self._loop.create_future()

        async def _on_msg(event):
            msg = event.message
            if getattr(msg, "out", False):
                return
            result = _extract_link(msg, url)
            if result and not future.done():
                future.set_result(result)

        async def _on_edit(event):
            msg = event.message
            result = _extract_link(msg, url)
            if result and not future.done():
                future.set_result(result)

        # Register BEFORE sending so we never miss a fast reply
        client.add_event_handler(_on_msg,  events.NewMessage(from_users=dm_bot_id))
        client.add_event_handler(_on_edit, events.MessageEdited(from_users=dm_bot_id))

        try:
            await client.send_message(DM_BOT, url)
            print(f"[acc {acc}] → @{DM_BOT} DM: {url[:70]}")
        except Exception as e:
            print(f"[acc {acc}] DM send error: {e}")
            client.remove_event_handler(_on_msg,  events.NewMessage(from_users=dm_bot_id))
            client.remove_event_handler(_on_edit, events.MessageEdited(from_users=dm_bot_id))
            return None

        try:
            result = await asyncio.wait_for(future, timeout=35)
            print(f"[acc {acc}] DM GOT: {result}")
            return result
        except asyncio.TimeoutError:
            print(f"[acc {acc}] DM bot timeout (35s)")
            return None
        finally:
            client.remove_event_handler(_on_msg,  events.NewMessage(from_users=dm_bot_id))
            client.remove_event_handler(_on_edit, events.MessageEdited(from_users=dm_bot_id))

    # ── Sequential fallback: DZHQ first, then DM ─────────────────────────────

    async def _do_bypass_both(self, url: str):
        acc = self.account_index + 1
        print(f"[acc {acc}] Trying DZHQ group first...")
        result = await self._do_bypass_group(url)
        if result:
            self.bot_stats[DZHQ_BOT]["success"] += 1
            return result
        self.bot_stats[DZHQ_BOT]["fail"] += 1
        print(f"[acc {acc}] DZHQ failed, falling back to DM bot...")
        result = await self._do_bypass_dm(url)
        if result:
            self.bot_stats[DM_BOT]["success"] += 1
        else:
            self.bot_stats[DM_BOT]["fail"] += 1
        return result

    # ── Public interface ──────────────────────────────────────────────────────

    def is_ready(self) -> bool:
        return self._authorized

    def health_check(self):
        pass

    def _submit(self, url: str, method: str, timeout: int = 45):
        self.last_used = time.time()
        result_q: queue.Queue = queue.Queue()
        self._job_queue.put((url, result_q, method))
        try:
            result = result_q.get(timeout=timeout)
        except queue.Empty:
            result = None
        if result:
            self.success_count += 1
        else:
            self.fail_count += 1
        return result

    def bypass(self, url: str):
        return self._submit(url, "both", timeout=80)

    def bypass_group(self, url: str):
        return self._submit(url, "group", timeout=40)

    def bypass_dm(self, url: str):
        return self._submit(url, "dm", timeout=40)
