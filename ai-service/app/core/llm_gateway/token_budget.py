"""Conservative preflight token budgeting for the LLM gateway.

The gateway cannot safely truncate arbitrary prompts: doing so may silently
drop course material.  Instead it estimates the *requested* token cost before
the provider sees a call.  Workflows with large source material can then use
the helpers in this module to create lossless batches and reduce them
hierarchically.
"""
from __future__ import annotations

import json
import math
from typing import Any, Iterable


# Vietnamese and structured JSON tend to tokenize more densely than English.
# This deliberately conservative ratio keeps us below a provider TPM cap even
# when an exact tokenizer is not installed in the API process.
_CHARS_PER_TOKEN = 2.4
_MESSAGE_OVERHEAD = 12
# Provider-specific image tokenization varies. Reserve visual context per image
# instead of tokenizing its transport URL/base64 as prose. This is a preflight
# allowance, not a billing measurement; upstream usage remains authoritative.
_IMAGE_TOKEN_ALLOWANCE = 4096


def estimate_tokens(value: Any) -> int:
    """Return a safe, provider-agnostic estimate for text/JSON payloads."""
    if value is None:
        return 0
    if isinstance(value, str):
        text = value
    else:
        text = json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)
    unicode_bytes = len(text.encode("utf-8")) - len(text)
    return max(1, math.ceil(len(text) / _CHARS_PER_TOKEN + unicode_bytes / 2))


def estimate_messages_tokens(messages: list[dict[str, Any]]) -> int:
    """Estimate the complete chat-message envelope, not just its content.

    Tool messages carry IDs and assistant messages may carry tool calls.  Those
    fields count towards provider limits just as much as plain text does.
    """
    total = 0
    for message in messages:
        content = message.get("content")
        if not isinstance(content, list):
            total += estimate_tokens(message) + _MESSAGE_OVERHEAD
            continue
        normalized = []
        image_tokens = 0
        for part in content:
            if isinstance(part, dict) and part.get("type") == "image_url":
                image = part.get("image_url")
                if isinstance(image, dict) and isinstance(image.get("url"), str):
                    normalized.append({**part, "image_url": {**image, "url": ""}})
                    image_tokens += _IMAGE_TOKEN_ALLOWANCE
                    continue
            normalized.append(part)
        total += estimate_tokens({**message, "content": normalized}) + image_tokens + _MESSAGE_OVERHEAD
    return total


def estimate_request_tokens(
    messages: list[dict[str, Any]], extra: dict[str, Any] | None = None,
) -> int:
    """Estimate every field forwarded to a chat-completions provider.

    Tool schemas are often larger than the conversation itself.  Leaving them
    out makes a request appear safe locally and then exceed a provider TPM cap
    upstream.  Count only request-shaping fields; transport flags such as
    ``stream`` do not consume model tokens.
    """
    total = estimate_messages_tokens(messages)
    if not extra:
        return total

    model_payload = {
        key: value
        for key, value in extra.items()
        if key in {"tools", "tool_choice", "response_format", "parallel_tool_calls"}
        and value is not None
    }
    if model_payload:
        total += estimate_tokens(model_payload) + _MESSAGE_OVERHEAD
    return total


def split_text_preserving_content(text: str, max_tokens: int) -> list[str]:
    """Split at paragraph/word boundaries without discarding a character."""
    if max_tokens <= 0:
        raise ValueError("max_tokens must be positive")
    if estimate_tokens(text) <= max_tokens:
        return [text]

    # A Unicode character can use several tokenizer bytes. A fixed character
    # cap alone does not bound Vietnamese, CJK, emoji, or code safely.
    max_chars = max(1, int(max_tokens * _CHARS_PER_TOKEN))
    paragraphs = text.splitlines(keepends=True)
    pieces: list[str] = []
    current = ""

    def flush() -> None:
        nonlocal current
        if current:
            if estimate_tokens(current) <= max_tokens:
                pieces.append(current)
            else:
                remaining = current
                while remaining:
                    low, high = 0, len(remaining)
                    while low < high:
                        mid = (low + high + 1) // 2
                        if estimate_tokens(remaining[:mid]) <= max_tokens:
                            low = mid
                        else:
                            high = mid - 1
                    if low == 0:
                        raise ValueError("Token budget cannot hold one Unicode character")
                    cut = remaining.rfind(" ", 0, low + 1)
                    cut = cut if cut > low // 2 else low
                    pieces.append(remaining[:cut])
                    remaining = remaining[cut:]
            current = ""

    for paragraph in paragraphs:
        if len(paragraph) <= max_chars:
            if current and len(current) + len(paragraph) > max_chars:
                flush()
            current += paragraph
            continue
        flush()
        # An unbroken paragraph is split on whitespace where possible, then
        # only as a last resort on a character boundary. Nothing is removed.
        remaining = paragraph
        while len(remaining) > max_chars:
            cut = remaining.rfind(" ", 0, max_chars + 1)
            if cut <= 0:
                cut = max_chars
            current = remaining[:cut]
            flush()
            remaining = remaining[cut:]
        current = remaining
    flush()
    return pieces


def pack_by_token_budget(items: Iterable[Any], max_tokens: int) -> list[list[Any]]:
    """Pack ordered items into bounded batches; oversized strings are split."""
    if max_tokens <= 0:
        raise ValueError("max_tokens must be positive")
    batches: list[list[Any]] = []
    current: list[Any] = []
    current_tokens = 0
    for item in items:
        expanded: list[Any]
        if isinstance(item, str) and estimate_tokens(item) > max_tokens:
            expanded = split_text_preserving_content(item, max_tokens)
        else:
            expanded = [item]
        for part in expanded:
            cost = estimate_tokens(part)
            if cost > max_tokens:
                raise ValueError("Structured item exceeds batch token budget; split it explicitly")
            if current and current_tokens + cost > max_tokens:
                batches.append(current)
                current, current_tokens = [], 0
            current.append(part)
            current_tokens += cost
    if current:
        batches.append(current)
    return batches
