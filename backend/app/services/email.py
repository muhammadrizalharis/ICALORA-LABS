"""Pengiriman email via SMTP (stdlib). Dipakai untuk pemberitahuan akun (TANPA kata sandi)
dan tautan atur-sandi sekali pakai. Aman gagal: pemanggil menangani bila SMTP belum
dikonfigurasi.

Kata sandi polos tidak pernah dikirim lewat email: salinannya akan tertinggal di folder
"Terkirim" akun pengirim dan kotak masuk penerima.
"""

from __future__ import annotations

import html
import smtplib
import ssl
from email.message import EmailMessage
from email.utils import formataddr

from app.core.config import get_settings

settings = get_settings()


def smtp_configured() -> bool:
    return bool(settings.smtp_host and settings.smtp_user and settings.smtp_password)


def _from_header() -> str:
    if settings.smtp_from:
        return settings.smtp_from
    return formataddr(("ICALORA-LABS", settings.smtp_user))


def send_email(to: str, subject: str, text_body: str, html_body: str | None = None) -> None:
    """Kirim email. Melempar exception bila gagal (pemanggil menangani)."""
    if not smtp_configured():
        raise RuntimeError("SMTP belum dikonfigurasi.")
    msg = EmailMessage()
    msg["From"] = _from_header()
    msg["To"] = to
    msg["Subject"] = subject
    msg.set_content(text_body)
    if html_body:
        msg.add_alternative(html_body, subtype="html")

    ctx = ssl.create_default_context()
    if settings.smtp_port == 465:
        with smtplib.SMTP_SSL(settings.smtp_host, settings.smtp_port, context=ctx, timeout=20) as s:
            s.login(settings.smtp_user, settings.smtp_password)
            s.send_message(msg)
    else:
        with smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=20) as s:
            s.ehlo()
            s.starttls(context=ctx)
            s.ehlo()
            s.login(settings.smtp_user, settings.smtp_password)
            s.send_message(msg)


def _greeting(name: str | None) -> tuple[str, str]:
    greet = (name or "Pengguna").strip()[:80] or "Pengguna"
    return greet, html.escape(greet)


def send_password_changed_notice(to: str, name: str | None) -> None:
    """Beri tahu pemilik akun bahwa kata sandinya baru dibuat/diubah (tanpa sandinya)."""
    greet, greet_html = _greeting(name)
    text_body = (
        f"Halo {greet},\n\n"
        "Kata sandi masuk akun ICALORA-LABS Anda baru saja dibuat/diubah dari halaman Akun. "
        "Kata sandi tidak dikirim lewat email; kata sandi hanya ditampilkan satu kali di "
        "layar perangkat yang memintanya. Semua sesi lain telah dikeluarkan.\n\n"
        "Bila bukan Anda yang melakukannya, segera masuk lewat Google, buat kata sandi "
        "baru di halaman Akun, dan hubungi admin.\n\n"
        "— Tim ICALORA-LABS"
    )
    html_body = (
        f"<p>Halo {greet_html},</p>"
        "<p>Kata sandi masuk akun <b>ICALORA-LABS</b> Anda baru saja dibuat/diubah dari "
        "halaman Akun. Kata sandi <b>tidak</b> dikirim lewat email; kata sandi hanya "
        "ditampilkan satu kali di layar perangkat yang memintanya. Semua sesi lain telah "
        "dikeluarkan.</p>"
        "<p>Bila bukan Anda yang melakukannya, segera masuk lewat Google, buat kata sandi "
        "baru di halaman Akun, dan hubungi admin.</p>"
        "<p>— Tim ICALORA-LABS</p>"
    )
    send_email(to, "Kata sandi akun ICALORA-LABS diubah", text_body, html_body)


def send_password_setup_link(to: str, name: str | None, url: str, expires_hours: int) -> None:
    """Kirim tautan atur-sandi SEKALI PAKAI (bukan kata sandi) dari reset oleh Super Admin."""
    greet, greet_html = _greeting(name)
    url_html = html.escape(url, quote=True)
    text_body = (
        f"Halo {greet},\n\n"
        "Admin ICALORA-LABS mengatur ulang kata sandi akun Anda. Buat kata sandi baru "
        f"lewat tautan berikut (sekali pakai, berlaku {expires_hours} jam):\n\n"
        f"    {url}\n\n"
        "Kata sandi lama sudah tidak berlaku dan semua sesi telah dikeluarkan. Admin tidak "
        "pernah meminta kata sandi atau kode OTP Anda. Abaikan email ini bila Anda tidak "
        "meminta reset, lalu hubungi admin.\n\n"
        "— Tim ICALORA-LABS"
    )
    html_body = (
        f"<p>Halo {greet_html},</p>"
        "<p>Admin <b>ICALORA-LABS</b> mengatur ulang kata sandi akun Anda. Buat kata sandi "
        f"baru lewat tautan berikut (sekali pakai, berlaku {expires_hours} jam):</p>"
        f'<p><a href="{url_html}">{url_html}</a></p>'
        "<p>Kata sandi lama sudah tidak berlaku dan semua sesi telah dikeluarkan. Admin "
        "tidak pernah meminta kata sandi atau kode OTP Anda. Abaikan email ini bila Anda "
        "tidak meminta reset, lalu hubungi admin.</p>"
        "<p>— Tim ICALORA-LABS</p>"
    )
    send_email(to, "Atur kata sandi akun ICALORA-LABS", text_body, html_body)
