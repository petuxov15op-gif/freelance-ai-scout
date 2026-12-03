from __future__ import annotations

import asyncio
import hashlib
import logging
import re
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from aiogram.types import LinkPreviewOptions
from telethon.errors import PeerFloodError, RPCError

from .ai import draft_problem
from .core import TELEGRAM_CONTACT_LABEL, contact_options, review_conditions, synthetic_contact
from .models import utcnow
from .portfolio import CASES, KWORK_PROFILE_URL, relevant_cases
from .repository import OUTREACH_UNCONFIRMED
from .telegram import USERNAME

log = logging.getLogger(__name__)
SETTINGS_KEY = "outreach_enabled_at"
LOCAL_ZONE = ZoneInfo("Asia/Yekaterinburg")
NO_PREVIEW = LinkPreviewOptions(is_disabled=True)
INVITATION = re.compile(
    r"\b(?:пишите|напишите|написать|контакт\w*|связаться|отклик\w*|в\s+личк\w*|dm|apply|contact)\b"
    r"|(?:для\s+связи|связь\s*:|➡)|" + TELEGRAM_CONTACT_LABEL, re.I
)
HANDLE = re.compile(r"(?<![\w/])(?:@|https://t\.me/)([A-Za-z][A-Za-z0-9_]{4,31})\b(?![?#]|/[^\s.,)])", re.I)
NO_DMS = re.compile(r"\bне\s+(?:пишите|писать|откликайтесь|беспокойте|связывайтесь)\b", re.I)
UNAPPROVED_LINK = re.compile(r"(?:\w+://|\b(?:www|t)\.|\b[\w-]+\.(?:ru|com|org|net|app|io)\b)", re.I)


def utc(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def outreach_username(message, channel, contact: dict) -> str | None:
    if contact["status"] == "paid" or synthetic_contact(message.text) or NO_DMS.search(message.text):
        return None
    metadata = message.metadata_json or {}
    names = set()
    previous = ""
    for line in message.text.splitlines():
        if INVITATION.search(line) or (INVITATION.search(previous) and HANDLE.fullmatch(line.strip())):
            names.update(name.lower() for name in HANDLE.findall(line))
        previous = line.strip()
    for link in metadata.get("outbound_links", ()):
        if INVITATION.search(link.get("label", "")):
            name = USERNAME.fullmatch(link.get("url", ""))
            if name and link.get("url", "").startswith("https://t.me/"):
                names.add(name[1].lower())
    if re.search(r"\b(?:пишите|напишите|обращайтесь)\s+автору\b", message.text, re.I):
        author = metadata.get("author_username")
        if author:
            names.add(author.lower())
    names.discard((channel.username or "").lower())
    name = next(iter(names)) if len(names) == 1 else None
    return name if name and not name.endswith("bot") else None


class OutreachService:
    def __init__(self, repo, source, bot, owner_id: int, portfolio_urls: tuple[str, ...]):
        self.repo, self.source, self.bot, self.owner_id = repo, source, bot, owner_id
        self.portfolio_urls = portfolio_urls
        self.lock = asyncio.Lock()
        self.notification_lock = asyncio.Lock()

    def enabled(self) -> bool:
        return bool(self.repo.setting(SETTINGS_KEY))

    def set_enabled(self, enabled: bool) -> None:
        if self.enabled() != enabled:
            self.repo.set_setting(SETTINGS_KEY, utcnow().isoformat() if enabled else "")

    def target(self, channel, message, contact: dict) -> str | None:
        enabled_at = self.repo.setting(SETTINGS_KEY)
        if not enabled_at or channel.status != "approved":
            return None
        cutoff = max(datetime.fromisoformat(enabled_at), utcnow() - timedelta(minutes=30))
        if utc(message.published_at) < cutoff or review_conditions(message.text):
            return None
        return outreach_username(message, channel, contact)

    async def apply(self, job_id: int, channel, message, contact: dict, draft: dict | None) -> None:
        raw = draft.get("draft") if isinstance(draft, dict) else None
        if not isinstance(raw, str):
            return
        raw = raw.strip()
        for case in CASES.values():
            raw = raw.removesuffix("\n" + case["reply_line"] + " " + case["url"]).strip()
        if not raw or UNAPPROVED_LINK.search(raw) or draft_problem(raw, message.text):
            return
        text = raw
        case = relevant_cases(message.text).get(draft.get("case_id"))
        if case and (not self.portfolio_urls or case["url"] in self.portfolio_urls):
            text += "\n" + case["reply_line"] + " " + case["url"]
        text += "\nМой профиль на Kwork: " + KWORK_PROFILE_URL
        async with self.lock:
            username = self.target(channel, message, contact)
            if username:
                await self._send(job_id, message.id, username, text, automatic=True)

    def manual_preview(self, job_id: int):
        job = self.repo.job(job_id)
        saved = self.repo.analysis(job_id, "draft_saved")
        if (not job or job.applied_at or job.status not in {"new", "interesting"}
                or self.repo.has_outreach(job_id) or not saved):
            return None
        text = saved.result.get("draft", "").strip()
        if not text or len(text) > 1800:
            return None
        for message, channel in self.repo.job_sources(job_id):
            meta = message.metadata_json or {}
            contact = contact_options(message.text, meta.get("outbound_links"), channel.username, meta.get("author_username"))
            username = outreach_username(message, channel, contact)
            if channel.status == "approved" and username and contact["status"] == "direct_free":
                token = hashlib.sha256(f"{job_id}|{message.id}|{username}|{text}".encode()).hexdigest()[:16]
                return message, username, text, token
        return None

    async def send_reviewed(self, job_id: int, token: str) -> str:
        async with self.lock:
            preview = self.manual_preview(job_id)
            if not preview or preview[3] != token:
                return "Отклик изменился или уже обработан. Открой предпросмотр заново."
            message, username, text, _ = preview
            return await self._send(job_id, message.id, username, text, automatic=False)

    async def _send(self, job_id: int, source_id: int, username: str, text: str, automatic: bool) -> str:
        if self.repo.setting("monitoring_paused") == "true":
            return "Мониторинг на паузе."
        if not self.repo.start_outreach(job_id, source_id, username, text):
            return "Этот заказ уже обработан."
        peer_id = None
        try:
            recipient = await asyncio.wait_for(self.source.outreach_recipient(username), timeout=15)
            if (automatic and not self.enabled()) or self.repo.setting("monitoring_paused") == "true":
                self.repo.finish_outreach(job_id, None, problem="Отправка на паузе")
                return "Отправка на паузе"
            if not self.repo.reserve_outreach_recipient(job_id, recipient.id):
                log.info("Повторный автоотклик по заказу %s пропущен", job_id)
                return "Этому получателю уже писали по такой заявке."
            peer_id = recipient.id
            sent = await asyncio.wait_for(self.source.send_outreach(recipient, text), timeout=20)
        except (RPCError, ValueError) as exc:
            problem = "Telegram отклонил отправку" if peer_id else "Контакт недоступен"
            self.repo.finish_outreach(job_id, peer_id, problem=problem)
            log.warning("Автоотклик по заказу %s отклонён: %s", job_id, type(exc).__name__)
            if isinstance(exc, PeerFloodError):
                self.set_enabled(False)
                await self.bot.send_message(self.owner_id, "Telegram ограничил отправку. Автоотклики на паузе.")
        except Exception as exc:
            problem = OUTREACH_UNCONFIRMED if peer_id else "Контакт временно недоступен"
            self.repo.finish_outreach(job_id, peer_id, problem=problem)
            log.warning("Автоотклик по заказу %s: %s", job_id, type(exc).__name__)
        else:
            self.repo.finish_outreach(job_id, peer_id, sent.id, sent.date)
            return "Telegram подтвердил отправку."
        return problem

    async def on_reply(self, event) -> None:
        if not event.is_private or event.sender_id is None:
            return
        message = event.message
        async with self.lock:
            recorded = self.repo.record_outreach_reply(
                event.sender_id, message.id, message.date,
                (message.raw_text or "Вложение или голосовое сообщение. Открой чат, чтобы посмотреть.")[:1500],
                message.reply_to_msg_id,
            )
        if recorded:
            await self.notify_replies()

    async def notify_replies(self) -> None:
        async with self.notification_lock:
            for reply, username, title in self.repo.pending_outreach_replies():
                await self.bot.send_message(
                    self.owner_id,
                    f"💬 Входящее по отклику от @{username}\n"
                    f"Заказ #{reply.job_id} · {title or 'Без названия'}\n"
                    f"https://t.me/{username}\n\n{reply.text}",
                    link_preview_options=NO_PREVIEW,
                )
                self.repo.finish_outreach_reply(reply.id)

    def report(self, now: datetime | None = None, include_empty: bool = True) -> list[str]:
        now = (now or utcnow()).astimezone(LOCAL_ZONE)
        start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        rows, replies = self.repo.outreach_today(utc(start), utc(start + timedelta(days=1)))
        if not include_empty and not rows and not replies:
            return []
        sent = sum(row.sent_at is not None for row, _, _, _ in rows)
        status = "включены" if self.enabled() else "на паузе"
        heading = (f"✉️ Отправки через бота за {start:%d.%m} (Екб)\n"
                   f"Отправлено {sent} · ответов получено {replies} · без подтверждения отправки {len(rows) - sent}")
        pages = [heading + f"\nАвтоотклики {status}."]
        for row, title, link, reply_count in rows:
            when = utc(row.sent_at or row.started_at).astimezone(LOCAL_ZONE).strftime("%H:%M")
            outcome = f"отправлено · ответов {reply_count}" if row.sent_at else row.problem or OUTREACH_UNCONFIRMED
            entry = f"\n\n{when} · @{row.username} · {outcome}\n#{row.job_id} {title or 'Без названия'}"
            if link:
                entry += "\n" + link
            if len(pages[-1]) + len(entry) > 1900:
                pages.append(heading)
            pages[-1] += entry
        return pages

    async def daily_report(self) -> None:
        for page in self.report(include_empty=self.enabled()):
            await self.bot.send_message(self.owner_id, page, link_preview_options=NO_PREVIEW)
