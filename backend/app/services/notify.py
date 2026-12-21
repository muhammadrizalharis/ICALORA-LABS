"""Notifikasi ke pemilik lewat Telegram (best-effort, tidak pernah memblokir permintaan).

Memakai TELEGRAM_BOT_TOKEN + TELEGRAM_ALLOWED_CHAT_IDS yang sudah ada untuk bot. Bila salah
satunya kosong, notifikasi dilewati. Token bot tidak pernah ikut tercatat di log.
"""

from __future__ import annotations

import logging
import threading

import httpx

from app.core.config import get_settings

logger = logging.getLogger("icalora.notify")


def _chat_ids() -> list[str]:
    raw = get_settings().telegram_allowed_chat_ids or ""
    return [c.strip() for c in raw.split(",") if c.strip()]


def _send(token: str, chats: list[str], text: str) -> None:
    for chat in chats:
        try:
            httpx.post(
                f"https://api.telegram.org/bot{token}/sendMessage",
                json={"chat_id": chat, "text": text, "disable_web_page_preview": True},
                timeout=10,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("Notifikasi Telegram gagal (%s).", type(exc).__name__)


def notify_owner(text: str) -> bool:
    """Kirim pesan teks polos ke chat pemilik di thread latar. False bila tidak dikonfigurasi."""
    token = (get_settings().telegram_bot_token or "").strip()
    chats = _chat_ids()
    if not token or not chats:
        return False
    threading.Thread(target=_send, args=(token, chats, text[:3500]), daemon=True).start()
    return True
