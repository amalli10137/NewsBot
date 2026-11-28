"""Native macOS iMessage reader, sender, and interactive conversational agent."""

from newsbot.imessage.agent import ChatAgent
from newsbot.imessage.reader import (
    IMessageReader,
    InboundMessage,
    decode_attributed_body,
    handles_match,
)
from newsbot.imessage.sender import IMessageSender

__all__ = [
    "ChatAgent",
    "IMessageReader",
    "IMessageSender",
    "InboundMessage",
    "decode_attributed_body",
    "handles_match",
]
