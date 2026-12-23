"""Summarize clickbait-style articles with a local Ollama model."""

from __future__ import annotations

import logging
from pathlib import Path

import httpx

from . import config
from .ollama_util import resolve_ollama_model

logger = logging.getLogger(__name__)


def load_prompt(path: Path | None = None) -> str:
    """Load the ClickBaitDeflate instruction prompt from disk."""
    prompt_path = path or config.CLICKBAITDEFLATE_PROMPT_FILE
    text = prompt_path.read_text(encoding="utf-8").strip()
    if not text:
        raise RuntimeError(f"ClickBaitDeflate prompt file is empty: {prompt_path}")
    return text


def deflate_article(
    *,
    title: str | None,
    text: str,
    url: str,
    ollama_host: str | None = None,
    ollama_model: str | None = None,
    timeout_seconds: float | None = None,
    max_article_chars: int | None = None,
    prompt_path: Path | None = None,
) -> tuple[str, str | None]:
    """
    Produce a ClickBaitDeflate brief from extracted article text.

    Returns (brief_markdown, ollama_warning).
    """
    body = (text or "").strip()
    if not body:
        raise ValueError("No article text to summarize.")

    host = (ollama_host or config.OLLAMA_HOST).rstrip("/")
    requested_model = (ollama_model or config.OLLAMA_MODEL).strip()
    timeout = timeout_seconds or float(config.CLICKBAITDEFLATE_OLLAMA_TIMEOUT)
    max_chars = max_article_chars or int(config.CLICKBAITDEFLATE_MAX_ARTICLE_CHARS)

    model, warning = resolve_ollama_model(host, requested_model)
    if model is None:
        raise RuntimeError(warning or "Ollama model is not available.")

    if len(body) > max_chars:
        body = body[:max_chars] + "…"

    instructions = load_prompt(prompt_path)
    display_title = (title or "").strip() or "(untitled)"
    prompt = (
        f"{instructions}\n\n"
        f"---\n"
        f"Article title: {display_title}\n"
        f"URL: {url}\n\n"
        f"Article text:\n{body}\n"
    )

    api_url = f"{host}/api/generate"
    payload = {"model": model, "prompt": prompt, "stream": False}
    logger.info("Calling Ollama model %s for ClickBaitDeflate", model)
    with httpx.Client(timeout=timeout) as client:
        resp = client.post(api_url, json=payload)
        resp.raise_for_status()
        raw = (resp.json().get("response") or "").strip()
    if not raw:
        raise RuntimeError("Ollama returned an empty ClickBaitDeflate brief.")
    return raw, warning
