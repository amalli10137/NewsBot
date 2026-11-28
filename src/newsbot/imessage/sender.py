"""Native macOS Messages.app outbound sender via safe argv AppleScript."""

from __future__ import annotations

import asyncio
import logging

from newsbot.config import IMessageConfig
from newsbot.db.store import NewsBotStore
from newsbot.utils.chunking import chunk_message

logger = logging.getLogger("newsbot.imessage.sender")

# Passes recipient and message body as argv — avoids all AppleScript string escaping issues.
SEND_IMESSAGE_APPLESCRIPT = """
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
        proc = await asyncio.create_subprocess_exec(
            "osascript",
            "-e",
            SEND_IMESSAGE_APPLESCRIPT,
            target,
            body,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        _, stderr = await proc.communicate()
        if proc.returncode != 0:
            err_text = stderr.decode("utf-8", errors="replace").strip()
            logger.error("AppleScript iMessage send failed (rc=%d): %s", proc.returncode, err_text)
            return False
        logger.info("Sent iMessage bubble (%d chars) to %s", len(body), target)
        return True
