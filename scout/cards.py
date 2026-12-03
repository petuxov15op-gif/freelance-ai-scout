"""Native Telegram order cards: one message, persistent choices, no web view."""
from __future__ import annotations

import logging
import re
from datetime import datetime, timezone
from html import escape
from zoneinfo import ZoneInfo

from aiogram.exceptions import TelegramBadRequest
from aiogram.types import BufferedInputFile, CopyTextButton, InlineKeyboardButton, InlineKeyboardMarkup, LinkPreviewOptions

from .ai import draft_needs_refresh
from .portfolio import relevant_cases
from .core import kwork_project_url, offline_draft, permanent_role, review_conditions, synthetic_contact
from .service import CONTACT_LABELS, EMPLOYMENT_LABELS, JOB_STATUS_LABELS, PRIORITY_CHANNEL

log = logging.getLogger(__name__)
NO_PREVIEW = LinkPreviewOptions(is_disabled=True)
KWORK_DESIRED_BUDGET = re.compile(
    r"\bжелаемый\s+бюджет\s*:\s*(?:до\s+)?([0-9]+(?:[ \u00a0\u202f][0-9]{3})*)\s*(?:₽|руб\.?(?!\w))",
    re.IGNORECASE,
)


def safe(value, limit=300):
    text = str(value or "")
    return escape(text[:limit] + ("…" if len(text) > limit else ""))


def source_links(repo, job_id):
    message = repo.job_message(job_id)
    channel = repo.get_channel(message.channel_id) if message else None
    link = repo.job_link(job_id)
    kwork = kwork_project_url([{"url": link}]) if link else None
    if not kwork or not channel or not channel.username or not message:
        return link, None, None
    return (f"https://t.me/{channel.username}/{message.telegram_message_id}",
            f"https://t.me/{channel.username}", kwork)


def card_keyboard(job_id, link=None, status="new", following=False, view="home", quick_draft=None,
                  channel_link=None, kwork_link=None, can_review=False):
    def button(text, action):
        return InlineKeyboardButton(text=text, callback_data=f"card:{action}:{job_id}")

    back = [button("← К заказу", "home")]
    if view == "statuses":
        rows = [[InlineKeyboardButton(text=("✓ " if status == key else "") + label,
                                      callback_data=f"feedback:{key}:{job_id}")]
                for key, label in JOB_STATUS_LABELS.items()]
        rows.extend([[InlineKeyboardButton(text="Снять статус", callback_data=f"feedback:new:{job_id}")], back])
    elif view == "notes":
        rows = [[InlineKeyboardButton(text="✏️ Изменить заметку", callback_data=f"field:note:{job_id}"),
                 InlineKeyboardButton(text="💰 Моя цена", callback_data=f"field:amount:{job_id}")], back]
    elif view == "draft":
        rows = [[button("📋 Показать для копирования", "copy_draft")],
                [InlineKeyboardButton(text="✏️ Изменить отклик", callback_data=f"field:draft:{job_id}")],
                [button("🔄 Новый вариант", "redraft")], back]
        if can_review:
            rows.insert(0, [button("✉️ Проверить перед отправкой", "review")])
    elif view == "copy":
        rows = [[InlineKeyboardButton(text="← К отклику", callback_data=f"draft:{job_id}")]]
    elif view == "input":
        rows = [[button("Отменить ввод", "cancel")]]
    elif view in {"plan", "source"}:
        rows = [back]
    else:
        source = (InlineKeyboardButton(text="↗ Пост в Telegram" if kwork_link else "↗ Объявление", url=link) if link
                  else button("📄 Объявление", "source"))
        rows = [
            [button("⏹ Не отслеживать" if following else "👀 Отслеживать заказ", "unfollow" if following else "follow")],
            [InlineKeyboardButton(text="✍️ Отклик", callback_data=f"draft:{job_id}"),
             InlineKeyboardButton(text="🔎 Разбор", callback_data=f"plan:{job_id}")],
            [source, InlineKeyboardButton(text="↩️ Вернуть заказ" if status == "irrelevant" else "✕ Не подходит",
                                          callback_data=f"feedback:{'new' if status == 'irrelevant' else 'irrelevant'}:{job_id}")],
            [button("📌 Статус", "statuses"), button("📝 Заметка / цена", "notes")],
        ]
        if channel_link:
            rows[2].insert(1, InlineKeyboardButton(text="↗ Канал", url=channel_link))
        if kwork_link:
            rows.insert(3, [InlineKeyboardButton(text="↗ Заказ на Kwork", url=kwork_link)])
        if quick_draft:
            copy = (InlineKeyboardButton(text="📋 Скопировать отклик", copy_text=CopyTextButton(text=quick_draft))
                    if len(quick_draft) <= 256 else button("📋 Открыть отклик", "copy_draft"))
            rows.insert(0, [copy])
    if kwork_link and view in {"draft", "copy"}:
        rows.insert(0, [InlineKeyboardButton(text="↗ Открыть заказ на Kwork", url=kwork_link)])
    if kwork_link and view in {"home", "draft", "copy"} and status in {"new", "interesting"}:
        rows.append([InlineKeyboardButton(text="✅ Я отправил", callback_data=f"feedback:applied:{job_id}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def card_text(repo, job_id, view="home", notice="", sample=False, quick_draft=None):
    if view == "copy":
        saved = repo.analysis(job_id, "draft_saved")
        return escape(saved.result.get("draft", "") if saved else "")
    job = repo.job(job_id)
    analysis = repo.analysis(job_id)
    data = analysis.result if analysis else {}
    source = repo.job_message(job_id)
    role = job.employment_type in {"part_time_role", "full_time_role"} or bool(source and permanent_role(source.text))
    heading = "🧪 Тест карточки · сохранённый заказ" if sample else "📋 Вакансия" if role else "📋 Заказ"
    title = data.get("title") or job.title or ((source.text.splitlines() or ["Заказ"])[0] if source else "Заказ")
    parts = [f"{heading} #{job.id}", f"<b>{safe(title, 180)}</b>"]
    channel = repo.job_channel(job_id)
    _, _, kwork_link = source_links(repo, job_id)
    if kwork_link and source:
        published = source.published_at.replace(tzinfo=timezone.utc) if source.published_at.tzinfo is None else source.published_at
        parts.append(f"Источник: {safe('@' + channel.username if channel and channel.username else 'Telegram')} · "
                     f"{published.astimezone(ZoneInfo('Asia/Yekaterinburg')):%d.%m.%Y %H:%M} Екб")
    if channel and (channel.username or "").lower() == PRIORITY_CHANNEL and source and synthetic_contact(source.text):
        parts.append("⚠️ Контакт похож на шаблонные объявления этого канала. Подлинность заказа не проверена — уточни детали перед откликом.")
    if not analysis:
        parts.append("🕓 ИИ ещё не проверил заказ. " + safe(source.text if source else "", 350))
    requirements = data.get("requirements") or []
    if requirements:
        parts.append(safe(" · ".join(requirements[:4]), 350))
    budget = str(data.get("budget") or "не указан")
    currency = str(data.get("currency") or "")
    currency_present = (any(unit in budget.lower() for unit in ("₽", "руб", "rub"))
                        if currency.lower() in {"₽", "руб", "rub"} else currency.lower() in budget.lower())
    if data.get("budget") and currency and not currency_present:
        budget += " " + currency
    if analysis:
        parts.append(f"💰 <b>{safe(budget, 80)}</b>   ·   ⏱ {safe(data.get('deadline') or 'срок не указан', 70)}\n"
                     f"⭐ <b>{job.score}/100</b> · ИИ-рейтинг")
    if kwork_link and source and view in {"home", "draft"}:
        desired = KWORK_DESIRED_BUDGET.search(source.text)
        if desired and not job.amount:
            rubles = int("".join(desired[1].split()))
            if rubles > 0:
                price, fraction = divmod(rubles * 70, 100)
                suggested = f"{price:,}".replace(",", " ")
                if fraction:
                    suggested += f",{fraction:02d}"
                parts.append(f"Предлагаемая цена (70% желаемого бюджета): {suggested} ₽")
        if data.get("effort"):
            parts.append("Оценка трудозатрат: " + safe(data["effort"], 100))
    parts.append("Занятость: " + EMPLOYMENT_LABELS.get(job.employment_type, job.employment_type))
    parts.append(f"{'👀 Отслеживается' if job.saved else 'Не отслеживается'}\n"
                 f"{JOB_STATUS_LABELS.get(job.status, '🆕 Новый')}\n"
                 f"Отклик: {CONTACT_LABELS.get(job.contact_status, 'Не подтверждено')}")
    if view == "home":
        if source:
            parts.extend(safe(flag) for flag in review_conditions(source.text))
            for case in relevant_cases(source.text).values():
                parts.append("Пример по теме: " + safe(case["url"], 200))
        if job.contact_url and job.contact_status in {"direct_free", "platform_free"}:
            parts.append(f"Контакт: {safe(job.contact_url, 250)}")
        elif job.contact_url and job.contact_method == "Форма":
            parts.append(f"Форма отклика (условия не подтверждены): {safe(job.contact_url, 250)}")
        if quick_draft:
            saved = repo.analysis(job_id, "draft_saved")
            label = "Запасной текст для проверки" if saved and saved.result.get("offline_draft") else "Готовый отклик"
            parts.append(f"<b>{label}</b>\n" + safe(quick_draft, 500))
        if job.amount:
            parts.append(f"<b>Моя цена:</b> {safe(job.amount, 100)}")
        if job.note:
            parts.append(f"<b>Заметка:</b> {safe(job.note, 300)}")
    elif view == "plan":
        plan = repo.analysis(job_id, "plan_card")
        result = plan.result if plan else {}
        body = "\n".join(f"{i}. {line}" for i, line in enumerate(result.get("plan", []), 1))
        if result.get("questions"):
            body += "\n\nЧто уточнить:\n" + "\n".join("• " + q for q in result["questions"])
        parts.append("<b>Разбор и план</b>\n" + safe(body or "Разбор пока не сохранён.", 2100))
    elif view == "draft":
        draft = repo.analysis(job_id, "draft_saved")
        text = draft.result.get("draft", "") if draft else "Отклик пока не подготовлен."
        if draft and draft.result.get("edited_before_apply"):
            parts.append("✏️ Текст менялся в Scout до отметки об отправке.")
        if job.replied_at:
            parts.append("💬 Ответ заказчика зафиксирован.")
        parts.append("<b>Черновик отклика</b>\n" + safe(text, 2100))
        if len(text) > 2100:
            parts.append("<i>Показаны первые 2100 символов сохранённого черновика.</i>")
        if draft and draft.result.get("offline_draft"):
            parts.append("<i>Запасной текст по типу задачи. Проверь его перед отправкой.</i>")
    elif view == "notes":
        parts.append(f"<b>Моя цена:</b> {safe(job.amount or 'не указана', 100)}\n"
                     f"<b>Заметка:</b> {safe(job.note or 'нет заметки', 1000)}")
    elif view == "source":
        parts.append("<b>Исходное объявление</b>\n" + safe(repo.job_original(job_id) or "Текст недоступен", 2100))
    elif view == "statuses":
        parts.append("<b>Выбери этап работы с заказом ↓</b>")
    if notice:
        parts.append(safe(notice, 500))
    if sample:
        parts.append("<i>Пример из базы, не новый заказ. Кнопки сохраняют твои изменения.</i>")
    return "\n\n".join(parts)


class OrderCards:
    def __init__(self, service):
        self.service = service
        self.repo = service.repo
        self.pending = {}
        self.generating = set()

    async def show(self, message, job_id, view="home", notice=""):
        job = self.repo.job(job_id)
        sample = (getattr(message, "text", "") or "").startswith("🧪")
        saved = self.repo.analysis(job_id, "draft_saved")
        quick_draft = saved.result.get("draft") if saved and not draft_needs_refresh(saved.result) else None
        try:
            link, channel_link, kwork_link = source_links(self.repo, job_id)
            await message.edit_text(card_text(self.repo, job_id, view, notice, sample, quick_draft), parse_mode="HTML",
                                    link_preview_options=NO_PREVIEW,
                                    reply_markup=card_keyboard(job_id, link, job.status, job.saved,
                                                               view, quick_draft, channel_link, kwork_link,
                                                               view == "draft" and hasattr(self.service, "outreach")
                                                               and bool(self.service.outreach.manual_preview(job_id))))
        except TelegramBadRequest as exc:
            if "message is not modified" not in str(exc).lower():
                raise

    async def accept_input(self, message):
        user_id = message.from_user.id if message.from_user else None
        pending = self.pending.get(user_id)
        if not pending:
            return False
        field, job_id, origin = pending
        raw = (message.text or "").strip()
        maximum = {"note": 1000, "amount": 100, "draft": 10000}[field]
        if not raw or len(raw) > maximum:
            await message.answer(f"Пришли текст от 1 до {maximum} символов или нажми «Отменить ввод» в карточке.")
            return True
        if not self.repo.job(job_id):
            self.pending.pop(user_id, None)
            await message.answer("Заказ не найден")
            return True
        if field == "draft":
            self.repo.save_analysis(job_id, "draft_saved", "owner", {"draft": raw}, owner_edit=True)
        elif field == "note":
            self.repo.set_job_note(job_id, "" if raw == "-" else raw)
        else:
            self.repo.set_job_amount(job_id, "" if raw == "-" else raw)
        self.pending.pop(user_id, None)
        try:
            await self.show(origin, job_id, "draft" if field == "draft" else "home", "✓ Изменения сохранены")
        except Exception:
            log.exception("Обновление карточки после ввода")
            await message.answer("Изменения сохранены. Открой заказ заново в разделе «Заказы».")
        return True

    async def handle(self, callback):
        parts = (callback.data or "").split(":")
        if len(parts) not in {2, 3}:
            await callback.answer("Неизвестная кнопка", show_alert=True)
            return
        kind = parts[0]
        action = parts[1] if len(parts) == 3 else kind
        job_id = int(parts[-1])
        job = self.repo.job(job_id)
        if not job or not callback.message:
            await callback.answer("Заказ не найден. Открой карточку заново.", show_alert=True)
            return
        self.pending.pop(callback.from_user.id, None)
        view, notice = "home", ""
        if kind == "card" and action in {"home", "statuses", "notes", "source"}:
            view = action
        elif kind == "card" and action in {"follow", "unfollow"}:
            self.repo.set_job_following(job_id, action == "follow")
            if action == "follow" and job.status == "irrelevant":
                self.repo.add_feedback(job_id, "new")
            notice = "✓ Заказ в разделе «Отслеживаемые»" if action == "follow" else "Отслеживание выключено"
        elif kind == "card" and action == "cancel":
            notice = "Ввод отменён"
        elif kind == "card" and action == "review":
            preview = self.service.outreach.manual_preview(job_id)
            if not preview:
                await callback.answer("Нет однозначного адресата или заказ уже обработан.", show_alert=True)
                return
            source, username, text, token = preview
            notes = "\n".join(review_conditions(source.text))
            await callback.answer()
            await callback.message.edit_text(
                f"Отправить @{username} с твоего аккаунта?\n{notes}\n\n{text}",
                link_preview_options=NO_PREVIEW,
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text="Подтвердить и отправить", callback_data=f"send:{job_id}:{token}")],
                    [InlineKeyboardButton(text="К черновику", callback_data=f"draft:{job_id}")]]))
            return
        elif kind == "card" and action == "copy_draft":
            saved = self.repo.analysis(job_id, "draft_saved")
            draft = saved.result.get("draft", "") if saved else ""
            if not draft:
                await callback.answer("Отклик не найден. Подготовь его заново.", show_alert=True)
                return
            await callback.answer()
            if len(draft.encode("utf-16-le")) // 2 <= 4096:
                await self.show(callback.message, job_id, "copy")
            else:
                document = BufferedInputFile(draft.encode("utf-8"), filename=f"otklik-{job_id}.txt")
                await callback.message.answer_document(document)
            return
        elif kind == "field" and action in {"note", "amount", "draft"}:
            self.pending[callback.from_user.id] = (action, job_id, callback.message)
            view = "input"
            notice = {"note": "Напиши заметку следующим сообщением. Чтобы очистить, пришли один дефис: -",
                      "amount": "Пришли свою цену и валюту следующим сообщением. Чтобы очистить, пришли: -",
                      "draft": "Пришли отредактированный отклик следующим сообщением. Он сохранится без отправки заказчику."}[action]
        elif kind == "feedback" and action in {*JOB_STATUS_LABELS, "new", "change"}:
            if action == "change":
                view = "statuses"
            else:
                if job.status != action:
                    self.repo.add_feedback(job_id, action)
                if action == "irrelevant":
                    self.repo.set_job_following(job_id, False)
                notice = "✓ Статус сохранён"
        elif kind in {"plan", "draft"} or (kind == "card" and action == "redraft"):
            view = "draft" if kind == "draft" or action == "redraft" else "plan"
            if job_id in self.generating:
                if view == "draft":
                    await callback.answer()
                else:
                    await callback.answer("Уже готовлю. Результат появится в этой карточке.")
                return
            cached = self.repo.analysis(job_id, "draft_saved" if view == "draft" else "plan_card")
            cooldown = self.repo.setting("ai_retry_at")
            offline = cooldown and datetime.fromisoformat(cooldown) > datetime.now(timezone.utc)
            if cached and action != "redraft" and (view != "draft" or not draft_needs_refresh(cached.result)
                                                   or (offline and cached.result.get("offline_draft"))):
                await callback.answer()
                await self.show(callback.message, job_id, view)
                return
            self.generating.add(job_id)
            try:
                if view == "draft":
                    await callback.answer()
                else:
                    await callback.answer("Готовлю разбор")
                    await self.show(callback.message, job_id, notice="⏳ Разбираю заказ…")
                original = self.repo.job_original(job_id)
                if not original:
                    raise ValueError("Нет исходного текста")
                result = await self.service.ai.ask(view, original)
                if view == "draft":
                    current = self.repo.analysis(job_id, "draft_saved")
                    if (current.result if current else None) == (cached.result if cached else None):
                        self.repo.save_analysis(job_id, "draft_saved", "owner", result)
                else:
                    self.repo.save_analysis(job_id, "plan_card", "owner", result)
                await self.show(callback.message, job_id, view)
            except Exception:
                log.exception("Подготовка %s для карточки %s", view, job_id)
                if view == "draft":
                    if self.repo.analysis(job_id, "draft_saved"):
                        notice = "Новый вариант не получился. Показан сохранённый отклик."
                    else:
                        fallback = ("Здравствуйте! Расскажите, пожалуйста, с какой задачи начнётся работа и как проходит отбор."
                                    if (job.employment_type in {"part_time_role", "full_time_role"}
                                        or permanent_role(self.repo.job_original(job_id) or "")) else offline_draft(self.repo.job_original(job_id) or ""))
                        self.repo.save_analysis(job_id, "draft_saved", "owner", {"draft": fallback, "offline_draft": True})
                        notice = "ИИ сейчас недоступен. Проверь запасной текст перед отправкой."
                    await self.show(callback.message, job_id, "draft", notice)
                else:
                    await self.show(callback.message, job_id, notice="Не удалось получить ответ ИИ. Попробуй ещё раз; остальные кнопки доступны.")
            finally:
                self.generating.discard(job_id)
            return
        else:
            await callback.answer("Неизвестная кнопка", show_alert=True)
            return
        await callback.answer()
        await self.show(callback.message, job_id, view, notice)
