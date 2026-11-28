"""Read-only macOS Messages chat.db listener with cross-macOS attributedBody decoding."""

from __future__ import annotations

import logging
import re
import sqlite3
from dataclasses import dataclass
from pathlib import Path

from newsbot.db.store import NewsBotStore

logger = logging.getLogger("newsbot.imessage.reader")

LAST_ROWID_KV_KEY = "last_processed_imessage_rowid"


@dataclass(slots=True)
class InboundMessage:
    rowid: int
    handle: str
    text: str
    date_raw: int | None = None


def normalize_handle(handle: str) -> str:
    """Normalize a phone number or Apple ID email for reliable allowlist matching."""
    raw = (handle or "").strip().lower()
    if "@" in raw:
        return raw
    digits = re.sub(r"\D", "", raw)
    # Treat 10-digit US numbers and 11-digit 1XXXXXXXXXX as equivalent
    if len(digits) == 11 and digits.startswith("1"):
        return digits[1:]
    return digits


def handles_match(incoming: str, allowed: str) -> bool:
    """Return True if an incoming iMessage handle matches the configured owner handle."""
    a = normalize_handle(incoming)
    b = normalize_handle(allowed)
    return bool(a and b and a == b)


def decode_attributed_body(blob: bytes | None) -> str:
    """Extract UTF-8 message text from macOS NSAttributedString streamtyped BLOB.

    On macOS 13+ (Ventura through Tahoe), Messages often leaves `message.text` NULL
    and stores the text in `message.attributedBody`. On macOS 12 Monterey, `text` is
    typically populated directly; this decoder supports both seamlessly.
    """
    if not blob:
        return ""
    try:
        marker = b"NSString"
        idx = blob.find(marker)
        if idx == -1:
            return ""
        # After NSString, Apple streamtyped encodes type bytes then '+' followed by length
        plus_idx = blob.find(b"+", idx + len(marker))
        if plus_idx == -1 or plus_idx + 2 >= len(blob):
            return ""

        len_pos = plus_idx + 1
        first_byte = blob[len_pos]

        # streamtyped integer encoding:
        # < 0x80 -> single-byte length
        # 0x81   -> 2-byte little-endian unsigned length
        # 0x82   -> 4-byte little-endian unsigned length
        if first_byte < 0x80:
            str_len = first_byte
            start = len_pos + 1
        elif first_byte == 0x81 and len_pos + 3 <= len(blob):
            str_len = int.from_bytes(blob[len_pos + 1 : len_pos + 3], "little")
            start = len_pos + 3
        elif first_byte == 0x82 and len_pos + 5 <= len(blob):
            str_len = int.from_bytes(blob[len_pos + 1 : len_pos + 5], "little")
            start = len_pos + 5
        else:
            # Conservative fallback: slice until NSDictionary/stream terminator
            start = len_pos + 1
            end = blob.find(b"\x86\x84", start)
            if end == -1:
                return ""
            return blob[start:end].decode("utf-8", errors="ignore").strip()

        end = start + str_len
        if end <= len(blob):
            return blob[start:end].decode("utf-8", errors="replace").strip()
        return ""
    except Exception as exc:
        logger.debug("Failed to decode attributedBody: %s", exc)
        return ""


class IMessageReader:
    """Polls ~/Library/Messages/chat.db in strict read-only mode."""

    def __init__(
        self,
        chat_db_path: Path,
        allowed_handle: str,
        store: NewsBotStore,
    ) -> None:
        self.chat_db_path = chat_db_path.expanduser()
        self.allowed_handle = allowed_handle
        self.store = store

    def _connect_readonly(self) -> sqlite3.Connection:
        uri = f"file:{self.chat_db_path}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=3.0)
        conn.row_factory = sqlite3.Row
        return conn

    def check_access(self) -> tuple[bool, str]:
        """Verify chat.db exists and is readable (Full Disk Access check)."""
        try:
            if not self.chat_db_path.exists():
                return False, f"chat.db not found at {self.chat_db_path}"
            with self._connect_readonly() as conn:
                row = conn.execute("SELECT MAX(ROWID) AS max_id FROM message").fetchone()
                max_id = row["max_id"] if row else 0
            return True, f"Readable (latest ROWID={max_id})"
        except (PermissionError, OSError, sqlite3.OperationalError) as exc:
            return (
                False,
                f"Cannot read {self.chat_db_path} ({exc}). Grant Full Disk Access in System Settings.",
            )

    def ensure_checkpoint(self) -> int:
        """Initialize ROWID checkpoint to current MAX(ROWID) on first run so old messages aren't replayed."""
        saved = self.store.get_kv(LAST_ROWID_KV_KEY)
        if saved is not None:
            return int(saved)

        with self._connect_readonly() as conn:
            row = conn.execute("SELECT COALESCE(MAX(ROWID), 0) AS max_id FROM message").fetchone()
            max_id = int(row["max_id"]) if row else 0
        self.store.set_kv(LAST_ROWID_KV_KEY, str(max_id))
        logger.info("Initialized iMessage ROWID checkpoint at %d", max_id)
        return max_id

    def poll_new_messages(self) -> list[InboundMessage]:
        """Return new inbound messages from the allowed user handle since last checkpoint."""
        last_rowid = self.ensure_checkpoint()
        messages: list[InboundMessage] = []
        highest_seen = last_rowid

        with self._connect_readonly() as conn:
            rows = conn.execute(
                """
                SELECT
                    m.ROWID AS rowid,
                    m.text AS text,
                    m.attributedBody AS attributed_body,
                    m.is_from_me AS is_from_me,
                    m.date AS date_raw,
                    h.id AS handle_id
                FROM message m
                LEFT JOIN handle h ON h.ROWID = m.handle_id
                WHERE m.ROWID > ?
                  AND m.is_from_me = 0
                  AND m.associated_message_type = 0
                ORDER BY m.ROWID ASC
                LIMIT 50
                """,
                (last_rowid,),
            ).fetchall()

        for row in rows:
            rowid = int(row["rowid"])
            if rowid > highest_seen:
                highest_seen = rowid

            sender = str(row["handle_id"] or "")
            if not handles_match(sender, self.allowed_handle):
                continue

            body = (row["text"] or "").strip()
            if not body and row["attributed_body"] is not None:
                body = decode_attributed_body(bytes(row["attributed_body"]))
            if not body:
                continue

            messages.append(
                InboundMessage(
                    rowid=rowid,
                    handle=sender,
                    text=body,
                    date_raw=row["date_raw"],
                )
            )

        if highest_seen > last_rowid:
            self.store.set_kv(LAST_ROWID_KV_KEY, str(highest_seen))

        return messages
