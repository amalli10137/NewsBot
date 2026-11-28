"""Tests for macOS iMessage decoding/allowlist and X GraphQL payload parsing."""

from __future__ import annotations

from newsbot.collectors.x_playwright import extract_tweets_from_graphql
from newsbot.imessage.reader import decode_attributed_body, handles_match


def test_handles_match_normalization() -> None:
    assert handles_match("+1 (555) 123-4567", "+15551234567") is True
    assert handles_match("555-123-4567", "+15551234567") is True
    assert handles_match("User@iCloud.com", "user@icloud.com") is True
    assert handles_match("+15559999999", "+15551234567") is False


def test_decode_attributed_body_short_and_extended_length() -> None:
    short_msg = "more on 2"
    short_bytes = short_msg.encode("utf-8")
    short_blob = (
        b"\x04\x0bstreamtyped\x81\xe8\x03\x84\x01@\x84\x84\x84\x12NSAttributedString"
        b"\x00\x84\x84\x08NSObject\x00\x85\x92\x84\x84\x08NSString\x01\x94\x84\x01+"
        + bytes([len(short_bytes)])
        + short_bytes
        + b"\x86\x84\x02iI"
    )
    assert decode_attributed_body(short_blob) == short_msg

    long_msg = "Please give me a deeper breakdown of the AI scaling paper and the insider reactions! " * 3
    long_bytes = long_msg.encode("utf-8")
    long_blob = (
        b"header\x84\x08NSString\x01\x94\x84\x01+\x81"
        + len(long_bytes).to_bytes(2, "little")
        + long_bytes
        + b"\x86\x84"
    )
    assert decode_attributed_body(long_blob) == long_msg.strip()


def test_extract_tweets_from_graphql_handles_note_quote_and_retweet() -> None:
    sample_payload = {
        "data": {
            "home": {
                "home_timeline_urt": {
                    "instructions": [
                        {
                            "entries": [
                                {
                                    "content": {
                                        "itemContent": {
                                            "tweet_results": {
                                                "result": {
                                                    "__typename": "TweetWithVisibilityResults",
                                                    "tweet": {
                                                        "rest_id": "999001",
                                                        "core": {
                                                            "user_results": {
                                                                "result": {
                                                                    "legacy": {
                                                                        "screen_name": "ResearcherX",
                                                                        "name": "Dr. X",
                                                                    }
                                                                }
                                                            }
                                                        },
                                                        "note_tweet": {
                                                            "note_tweet_results": {
                                                                "result": {
                                                                    "text": "Full long-form breakdown of our new theorem https://t.co/abc"
                                                                }
                                                            }
                                                        },
                                                        "legacy": {
                                                            "full_text": "Truncated...",
                                                            "created_at": "Sat Nov 28 14:00:00 +0000 2026",
                                                            "favorite_count": 420,
                                                            "retweet_count": 88,
                                                            "entities": {
                                                                "urls": [
                                                                    {
                                                                        "url": "https://t.co/abc",
                                                                        "expanded_url": "https://arxiv.org/abs/2611.00001",
                                                                    }
                                                                ]
                                                            },
                                                        },
                                                        "quoted_status_result": {
                                                            "result": {
                                                                "rest_id": "888001",
                                                                "core": {
                                                                    "user_results": {
                                                                        "result": {
                                                                            "legacy": {
                                                                                "screen_name": "JournalY",
                                                                                "name": "Journal Y",
                                                                            }
                                                                        }
                                                                    }
                                                                },
                                                                "legacy": {
                                                                    "full_text": "Paper just published!"
                                                                },
                                                            }
                                                        },
                                                    },
                                                }
                                            }
                                        }
                                    }
                                }
                            ]
                        }
                    ]
                }
            }
        }
    }

    items = extract_tweets_from_graphql(sample_payload, vip_handles={"researcherx"})
    assert len(items) == 1
    tweet = items[0]
    assert tweet.external_id == "999001"
    assert tweet.author_handle == "ResearcherX"
    assert tweet.is_vip is True
    assert "https://arxiv.org/abs/2611.00001" in tweet.text
    assert tweet.quoted_text == "@JournalY: Paper just published!"
    assert tweet.engagement["likes"] == 420
