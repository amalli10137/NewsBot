"""Native macOS Messages.app outbound sender via safe argv AppleScript.

Supports both modern macOS (Ventura/Sonoma/Sequoia/Tahoe: account/participant)
and older macOS 12 Monterey (service/buddy) via automatic fallback.
"""

from __future__ import annotations

import asyncio
import logging

from newsbot.config import IMessageConfig
from newsbot.db.store import NewsBotStore
from newsbot.utils.chunking import chunk_message

logger = logging.getLogger("newsbot.imessage.sender")

# Modern macOS (13+ / 14+ / 26): account + participant
SEND_IMESSAGE_MODERN_SCRIPT = """
on run argv
    set targetHandle to item 1 of argv
    set messageBody to item 2 of argv
    tell application "Messages"
        set targetService to 1st account whose service type = iMessage
        set targetBuddy to participant targetHandle of targetService
        send messageBody to targetBuddy
    end tell
end run
"""

# macOS 12 Monterey and earlier: service + buddy
SEND_IMESSAGE_LEGACY_SCRIPT = """
on run argv
    set targetHandle to item 1 of argv
    set messageBody to item 2 of argv
    tell application "Messages"
        set targetService to 1st service whose service type = iMessage
        set targetBuddy to buddy targetHandle of targetService
        send messageBody to targetBuddy
    end tell
end run
"""

# Universal fallback using existing iMessage chat identifier
SEND_IMESSAGE_CHAT_FALLBACK_SCRIPT = """
on run argv
    set targetHandle to item 1 of argv
    set messageBody to item 2 of argv
    tell application "Messages"
        set targetChat to a reference to text chat id ("iMessage;-;" & targetHandle)
        send messageBody to targetChat
    end tell
end run
"""

APPLESCRIPT_STRATEGIES = (
    ("modern_account_participant", SEND_IMESSAGE_MODERN_SCRIPT),
    ("legacy_service_buddy", SEND_IMESSAGE_LEGACY_SCRIPT),
    ("chat_id_fallback", SEND_IMESSAGE_CHAT_FALLBACK_SCRIPT),
)


class IMessageSender:
    """Sends chunked iMessages through macOS Messages.app (or stdout in dry-run mode)."""

    def __init__(
        self,
        cfg: IMessageConfig,
        recipient_handle: str,
        store: NewsBotStore | None = None,
    ) -> None:
        self.cfg = cfg
        self.recipient_handle = recipient_handle
        self.store = store
        self._preferred_strategy_idx: int = 0

    async def send(self, text: str, recipient: str | None = None) -> bool:
        """Chunk and send text to the recipient via iMessage."""
        target = recipient or self.recipient_handle
        chunks = chunk_message(text, max_chars=self.cfg.max_bubble_chars)
        if not chunks:
            return True

        for idx, chunk in enumerate(chunks):
            if idx > 0 and self.cfg.bubble_delay_seconds > 0:
                await asyncio.sleep(self.cfg.bubble_delay_seconds)

            if self.cfg.dry_run or not self.cfg.enabled:
                logger.info("[DRY-RUN iMessage -> %s]\n%s", target, chunk)
                print(f"\n--- [NewsBot -> {target}] ---\n{chunk}\n")
            else:
                ok = await self._osascript_send(target, chunk)
                if not ok:
                    return False

        if self.store:
            self.store.log_imessage("out", target, text)
        return True

    async def _osascript_send(self, target: str, body: str) -> bool:
        # Try last working strategy first, then fall back across macOS versions
        order = list(range(len(APPLESCRIPT_STRATEGIES)))
        order.remove(self._preferred_strategy_idx)
        order.insert(0, self._preferred_strategy_idx)

        last_err = ""
        for idx in order:
            name, script = APPLESCRIPT_STRATEGIES[idx]
            proc = await asyncio.create_subprocess_exec(
                "osascript",
                "-e",
                script,
                target,
                body,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            _, stderr = await proc.communicate()
            if proc.returncode == 0:
                self._preferred_strategy_idx = idx
                logger.info("Sent iMessage bubble (%d chars) to %s via %s", len(body), target, name)
                return True
            last_err = stderr.decode("utf-8", errors="replace").strip()
            logger.debug("AppleScript strategy '%s' failed (rc=%d): %s", name, proc.returncode, last_err)

        logger.error("All AppleScript iMessage send strategies failed: %s", last_err)
        return False
