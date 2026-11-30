"""Read-only Instagram DM relay collector via persistent Playwright inbox interception.

Key privacy & anti-detection properties:
- Shares global BROWSER_LOCK with X so only one browser runs at a time on the Mac mini.
- Intercepts Instagram's inbox list payload (`direct_v2/inbox`) WITHOUT clicking into any
  conversation — so Instagram never sends a "Seen" read receipt on your behalf.
- Strictly read-only, skips your own messages (viewer_id), supports group-chat filtering
  and per-sender/thread muting, and baselines existing DMs on first run so you don't get
  flooded with old history.
"""

from __future__ import annotations

import asyncio
import logging
import random
from datetime import UTC, datetime
from typing import Any

from newsbot.collectors.base import AuthExpiredError
from newsbot.config import BrowserConfig, InstagramDmConfig
from newsbot.db.models import InstagramDmMessage, utc_now_iso
from newsbot.utils.browser import open_persistent_browser

logger = logging.getLogger("newsbot.collectors.ig_dm")

IG_LOGIN_MARKERS = (
    "/accounts/login",
    "/challenge/",
    "/accounts/suspended",
)


def _ig_ts_to_iso(raw_ts: Any) -> str:
    """Convert Instagram microsecond/millisecond/second timestamps to UTC ISO-8601."""
    if not raw_ts:
        return utc_now_iso()
    try:
        val = float(raw_ts)
        # Instagram direct_v2 timestamps are typically microseconds (16 digits)
        if val > 1e14:
            val /= 1_000_000.0
        elif val > 1e11:
            val /= 1_000.0
        return datetime.fromtimestamp(val, tz=UTC).isoformat()
    except Exception:
        return utc_now_iso()


def _describe_ig_item(item: dict[str, Any]) -> tuple[str, str]:
    """Return (item_type, readable_text) for an Instagram Direct inbox item."""
    item_type = str(item.get("item_type") or "text")

    if item_type == "text":
        return item_type, str(item.get("text") or "").strip()

    if item_type == "link":
        link_obj = item.get("link") or {}
        text = str(link_obj.get("text") or item.get("text") or "").strip()
        url = str((link_obj.get("link_context") or {}).get("link_url") or "").strip()
        if text and url and url not in text:
            return item_type, f"{text} ({url})"
        return item_type, text or url or "[Shared a link]"

    if item_type in ("clip", "reel_share", "media_share", "xma_media_share", "felix_share"):
        share = (
            item.get("clip", {}).get("clip")
            or item.get("reel_share")
            or item.get("media_share")
            or item.get("xma_media_share")
            or {}
        )
        caption = ""
        if isinstance(share, dict):
            caption = str(
                share.get("text")
                or (share.get("caption") or {}).get("text")
                or ""
            ).strip()
        elif isinstance(share, list) and share and isinstance(share[0], dict):
            caption = str(share[0].get("preview_extra_urls") or share[0].get("title_text") or "").strip()
        label = "[Shared a reel]" if "reel" in item_type or item_type == "clip" else "[Shared a post]"
        return item_type, f"{label} {caption[:180]}".strip()

    if item_type == "voice_media":
        return item_type, "[Sent a voice note]"
    if item_type in ("media", "raven_media"):
        return item_type, "[Sent a photo/video]"
    if item_type == "like":
        return item_type, "❤️"
    if item_type == "story_share":
        txt = str((item.get("story_share") or {}).get("text") or "").strip()
        return item_type, f"[Shared a story] {txt[:180]}".strip()

    fallback_text = str(item.get("text") or "").strip()
    return item_type, fallback_text or f"[Sent {item_type.replace('_', ' ')}]"


def parse_ig_inbox_payload(
    payload: dict[str, Any],
    *,
    relay_group_chats: bool = False,
    muted_senders: set[str] | None = None,
    max_threads: int = 20,
) -> list[InstagramDmMessage]:
    """Parse Instagram's `direct_v2/inbox` JSON response into normalized InstagramDmMessages."""
    muted = {m.lower().lstrip("@") for m in (muted_senders or set())}
    inbox = payload.get("inbox") or {}
    threads = inbox.get("threads") or []
    viewer = payload.get("viewer") or {}
    viewer_id = str(viewer.get("pk") or viewer.get("id") or "")

    out: list[InstagramDmMessage] = []
    for thread in threads[:max_threads]:
        if not isinstance(thread, dict):
            continue
        is_group = bool(thread.get("is_group", False))
        if is_group and not relay_group_chats:
            continue

        thread_id = str(thread.get("thread_id") or thread.get("thread_v2_id") or "").strip()
        if not thread_id:
            continue
        thread_title = str(thread.get("thread_title") or "").strip()

        users_by_id: dict[str, tuple[str, str]] = {}
        for u in thread.get("users") or []:
            uid = str(u.get("pk") or u.get("id") or "")
            if uid:
                users_by_id[uid] = (
                    str(u.get("username") or "").strip(),
                    str(u.get("full_name") or "").strip(),
                )

        raw_items = thread.get("items") or []
        if not raw_items and isinstance(thread.get("last_permanent_item"), dict):
            raw_items = [thread["last_permanent_item"]]

        # Process oldest -> newest within the inbox snippet (typically 1-5 latest items)
        for item in reversed(raw_items[:5]):
            if not isinstance(item, dict):
                continue
            sender_id = str(item.get("user_id") or "")
            if viewer_id and sender_id == viewer_id:
                continue

            item_id = str(item.get("item_id") or "").strip()
            if not item_id:
                continue

            username, full_name = users_by_id.get(sender_id, ("", ""))
            if not username:
                # Fallback to thread title if 1:1 thread omits user mapping
                username = thread_title or f"user_{sender_id}"
            if username.lower() in muted or thread_title.lower() in muted:
                continue

            item_type, text = _describe_ig_item(item)
            if not text:
                continue

            out.append(
                InstagramDmMessage(
                    thread_id=thread_id,
                    item_id=item_id,
                    sender_username=username,
                    sender_name=full_name or thread_title or username,
                    thread_title=thread_title or full_name or username,
                    is_group=is_group,
                    item_type=item_type,
                    text=text[:800],
                    timestamp_iso=_ig_ts_to_iso(item.get("timestamp")),
                )
            )
    return out


def format_ig_dm_relay(messages: list[InstagramDmMessage]) -> list[str]:
    """Group newly received IG DMs by thread into crisp iMessage relay bubbles."""
    grouped: dict[str, list[InstagramDmMessage]] = {}
    for msg in messages:
        grouped.setdefault(msg.thread_id, []).append(msg)

    bubbles: list[str] = []
    for thread_msgs in grouped.values():
        first = thread_msgs[0]
        if first.is_group:
            header = f"📩 IG Group ({first.thread_title})"
            body_lines = [f"@{m.sender_username}: {m.text}" for m in thread_msgs]
        else:
            display = (
                f"{first.sender_name} (@{first.sender_username})"
                if first.sender_name and first.sender_name.lower() != first.sender_username.lower()
                else f"@{first.sender_username}"
            )
            header = f"📩 Instagram DM from {display}"
            body_lines = [m.text for m in thread_msgs]

        bubbles.append(f"{header}\n" + "\n".join(body_lines))
    return bubbles


class InstagramDmCollector:
    """Checks Instagram Direct inbox read-only without sending Seen receipts."""

    name = "instagram_dm"

    def __init__(self, cfg: InstagramDmConfig, browser_cfg: BrowserConfig) -> None:
        self.cfg = cfg
        self.browser_cfg = browser_cfg

    async def collect_dms(self) -> list[InstagramDmMessage]:
        if not self.cfg.enabled:
            return []

        captured_payloads: list[dict[str, Any]] = []

        async with open_persistent_browser(
            self.browser_cfg,
            self.browser_cfg.ig_profile_dir,
        ) as context:
            page = context.pages[0] if context.pages else await context.new_page()
            pending_tasks: set[asyncio.Task[None]] = set()

            async def _handle_response(response: Any) -> None:
                try:
                    url = response.url
                    if "direct_v2/inbox" not in url and "direct_v2/pending_inbox" not in url:
                        return
                    if response.status == 200:
                        data = await response.json()
                        if isinstance(data, dict) and "inbox" in data:
                            captured_payloads.append(data)
                except Exception:
                    return

            def _on_response(response: Any) -> None:
                task = asyncio.create_task(_handle_response(response))
                pending_tasks.add(task)
                task.add_done_callback(pending_tasks.discard)

            page.on("response", _on_response)
            try:
                await page.goto(
                    "https://www.instagram.com/direct/inbox/",
                    wait_until="domcontentloaded",
                    timeout=30_000,
                )
                await asyncio.sleep(random.uniform(3.5, 5.5))

                if any(marker in page.url for marker in IG_LOGIN_MARKERS):
                    raise AuthExpiredError(
                        "Instagram session expired or challenged. Run `newsbot auth ig` on the Mac mini."
                    )

                # Dismiss optional "Turn on Notifications" modal without opening any thread
                try:
                    not_now = page.get_by_role("button", name="Not Now")
                    if await not_now.count() > 0:
                        await not_now.first.click(timeout=3_000)
                        await asyncio.sleep(1.0)
                except Exception:
                    pass

                if pending_tasks:
                    await asyncio.gather(*list(pending_tasks), return_exceptions=True)

                messages_by_key: dict[tuple[str, str], InstagramDmMessage] = {}
                for payload in captured_payloads:
                    parsed = parse_ig_inbox_payload(
                        payload,
                        relay_group_chats=self.cfg.relay_group_chats,
                        muted_senders=set(self.cfg.muted_senders),
                        max_threads=self.cfg.max_threads_to_check,
                    )
                    for m in parsed:
                        messages_by_key[(m.thread_id, m.item_id)] = m

                logger.info(
                    "Instagram DM collector inspected %d inbox payload(s), parsed %d incoming item(s)",
                    len(captured_payloads),
                    len(messages_by_key),
                )
                return list(messages_by_key.values())
            finally:
                page.remove_listener("response", _on_response)
