from __future__ import annotations

import logging
import re
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from aiogram import BaseMiddleware, F, Router
from aiogram.filters import Command
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import (BotCommand, CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup,
                           KeyboardButton, Message, ReplyKeyboardMarkup)

from .core import sales_focus
from .service import DISCOVERY_GROUPS, EMPLOYMENT_LABELS, JOB_STATUS_LABELS
from .telegram import parse_public_channel
from .cards import NO_PREVIEW, OrderCards, card_keyboard

log = logging.getLogger(__name__)

MENU_SECTIONS = {
    "📋 Заказы": ("direct", "platformjobs", "waiting", "unreviewed", "latest", "top", "followed"),
    "📡 Каналы": ("sources", "channelstats", "pending", "discover", "insights", "platforms"),
    "📊 Бот": ("status", "check", "today", "stats", "analytics", "outreach", "settings"),
}
MENU_LABELS = {
    "direct": "✉️ Прямые контакты",
    "platformjobs": "🌐 Заявки на площадках",
    "waiting": "💬 Ждут моего ответа",
    "unreviewed": "🕓 Без разбора ИИ",
    "latest": "📋 Последние",
    "top": "⭐ Лучшие",
    "followed": "👀 Отслеживаемые",
    "sources": "📡 Мои каналы",
    "channelstats": "📊 По каналам",
    "pending": "🕓 Кандидаты",
    "discover": "🔎 Найти чаты сейчас",
    "platforms": "🏪 Площадки",
    "insights": "📡 Эффективность поиска",
    "status": "📊 Статус",
    "check": "🩺 Проверить",
    "today": "🔄 Проверить сегодня",
    "stats": "📈 Статистика",
    "analytics": "📊 Отклики",
    "outreach": "✉️ Автоотклики",
    "settings": "⚙️ Настройки",
}
ADD_CHANNEL_LABEL = "➕ Добавить канал"
BACK_LABEL = "← Назад"

# Keep accepting taps from keyboards sent before the menu update.
MENU_ACTIONS = {
    "📡 Источники": "sources",
    "✨ Панель": "status",
    "✨ Карточки заказов": "latest",
    "✨ Виджет источников": "sources",
    "📡 Мои каналы": "sources",
    "📊 По каналам": "channelstats",
    "🕓 Кандидаты": "pending",
    "🔎 Найти чаты сейчас": "discover",
    "🏪 Площадки": "platforms",
    "➕ Добавить канал": "add",
    "📋 Заказы": "latest",
    "⭐ Лучшие": "top",
    "📊 Статус": "status",
    "🩺 Проверить": "check",
    "🔄 Проверить сегодня": "today",
    "📈 Статистика": "stats",
    "📊 Отклики": "analytics",
    "📡 Эффективность поиска": "insights",
    "⚙️ Настройки": "settings",
}


def main_menu() -> ReplyKeyboardMarkup:
    labels = ["📋 Заказы", "📡 Каналы", "📡 Мои каналы", ADD_CHANNEL_LABEL, "📊 Бот"]
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text=label) for label in labels[i:i + 2]]
                  for i in range(0, len(labels), 2)],
        resize_keyboard=True, is_persistent=True,
    )


def section_menu(section: str) -> ReplyKeyboardMarkup:
    labels = [MENU_LABELS[action] for action in MENU_SECTIONS[section]]
    rows = [[KeyboardButton(text=label) for label in labels[i:i + 2]]
            for i in range(0, len(labels), 2)]
    rows.append([KeyboardButton(text=BACK_LABEL)])
    return ReplyKeyboardMarkup(keyboard=rows, resize_keyboard=True, is_persistent=True)


def bot_commands() -> list[BotCommand]:
    return [BotCommand(command=name, description=description) for name, description in (
        ("menu", "Показать кнопки"), ("status", "Состояние бота"),
        ("check", "Проверить работу бота"),
        ("today", "Проверить публикации за сегодня"),
        ("sources", "Отслеживаемые каналы"), ("channels", "Мои каналы"),
        ("channelstats", "Статистика по каналам"),
        ("pending", "Каналы на подтверждении"), ("add", "Добавить канал"),
        ("latest", "Последние заказы"), ("top", "Лучшие заказы"),
        ("stats", "Статистика"), ("settings", "Настройки"),
        ("analytics", "Аналитика откликов"), ("outreach", "Автоотклики за сегодня"),
    )]


def parse_channel_list(text: str) -> list[str]:
    parts = text.replace(",", " ").split()
    if any(not part.startswith(("@", "https://t.me/")) for part in parts):
        raise ValueError("Укажите каналы в виде @имя или https://t.me/имя")
    channels = [parse_public_channel(part) for part in parts]
    if not channels or len(channels) > 20:
        raise ValueError("Укажите от 1 до 20 публичных каналов через пробел")
    return list(dict.fromkeys(channels))


def channel_intent(text: str) -> tuple[str, str] | None:
    value = text.strip().lower().rstrip(".!? ")
    if re.search(r"(?:покажи|список|какие).*(?:канал|источник)", value):
        mode = "paused" if "отключ" in value else "approved" if "активн" in value else "all"
        return "list", mode
    patterns = (
        ("off", r"^(?:больше не следи за|перестань мониторить|не следи за|отключи)\s+"),
        ("on", r"^(?:включи обратно|включи|возобнови|следи за)\s+"),
    )
    for action, pattern in patterns:
        match = re.match(pattern, value)
        if match:
            target = value[match.end():].removesuffix(" канал").strip()
            return (action, target) if target else None
    return None


def candidate_keyboard(channel_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Добавить", callback_data=f"channel:approved:{channel_id}"),
         InlineKeyboardButton(text="Отклонить", callback_data=f"channel:rejected:{channel_id}")],
        [InlineKeyboardButton(text="Заблокировать", callback_data=f"channel:blocked:{channel_id}"),
         InlineKeyboardButton(text="Посмотреть примеры", callback_data=f"examples:{channel_id}")],
    ])


def candidate_digest_keyboard(channel_ids: list[int]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=f"{number} Добавить", callback_data=f"channel:approved:{channel_id}"),
         InlineKeyboardButton(text=f"{number} Отклонить", callback_data=f"channel:rejected:{channel_id}")]
        for number, channel_id in enumerate(channel_ids, 1)
    ])


def job_keyboard(job_id: int, link: str | None, status: str = "new", editing: bool = False) -> InlineKeyboardMarkup:
    return card_keyboard(job_id, link, status, view="statuses" if editing else "home")


async def health_text(service) -> str:
    lines = ["Проверка бота", "Бот отвечает: да"]
    problems = []
    try:
        stats = service.repo.stats()
        activity = service.repo.health_activity()
        pending = len(service.repo.pending_messages())
        lines.append(f"База данных: работает; одобренных каналов: {stats['approved']}; объявлений в очереди: {pending}")
        lines.append(f"За 24 часа: прочитано сообщений {activity['messages']}, отправлено уведомлений {activity['notifications']}")
        if activity["last_notification"]:
            sent = activity["last_notification"].astimezone(ZoneInfo("Asia/Yekaterinburg")).strftime("%d.%m %H:%M")
            lines.append(f"Последнее уведомление: {sent} (Екб)")
        if not stats["approved"]:
            problems.append("Нет одобренных каналов для мониторинга")
    except Exception as exc:
        log.exception("Проверка базы данных")
        problems.append(f"База данных: ошибка {type(exc).__name__}")

    try:
        connected = service.source.client.is_connected()
        lines.append(f"Чтение Telegram-каналов: {'подключено' if connected else 'отключено'}")
        if not connected:
            problems.append("Сессия Telegram для чтения каналов отключена")
    except Exception as exc:
        log.exception("Проверка сессии Telegram")
        problems.append(f"Сессия Telegram: ошибка {type(exc).__name__}")

    started = service.last_monitor_started
    if service.repo.setting("monitoring_paused", "false") == "true":
        lines.append("Мониторинг: на паузе по решению владельца")
    elif started is None:
        lines.append("Мониторинг: после запуска ещё не выполнялся")
        problems.append("Мониторинг ещё не запускался")
    else:
        local_time = started.astimezone(ZoneInfo("Asia/Yekaterinburg")).strftime("%d.%m %H:%M")
        running = service.monitor_lock.locked()
        lines.append(f"Мониторинг: {'идёт сейчас' if running else 'последний запуск'} {local_time} (Екб)")
        if not running and (datetime.now(timezone.utc) - started).total_seconds() > 25 * 60:
            problems.append("Мониторинг не запускался более 25 минут")
        if service.last_monitor_errors:
            errors = service.last_monitor_errors
            problems.append(f"Ошибки последнего прохода ({len(errors)}): " + "; ".join(errors[:3]))

    try:
        ai_ok, ai_detail = await service.ai.check_health()
        label = "OpenRouter" if getattr(service.ai, "provider", "openrouter") == "openrouter" else "Сторонний API"
        lines.append(label + ": " + ai_detail)
        if not ai_ok:
            problems.append("Проверка ИИ не прошла")
        if getattr(service.ai, "provider", "openrouter") == "openrouter":
            lines.append(f"Расход по учёту бота сегодня: ${service.repo.cost_today():.4f}")
    except Exception as exc:
        log.exception("Проверка ИИ")
        problems.append(f"Проверка ИИ: ошибка {type(exc).__name__}")

    lines.append("Итог: " + ("обнаружены проблемы" if problems else "основные проверки прошли"))
    lines.extend("• " + problem for problem in problems)
    return "\n".join(lines)


class OwnerMiddleware(BaseMiddleware):
    def __init__(self, owner_id: int):
        self.owner_id = owner_id

    async def __call__(self, handler, event, data):
        user = getattr(event, "from_user", None)
        if user is None or user.id != self.owner_id:
            if isinstance(event, CallbackQuery):
                await event.answer("Доступ запрещён", show_alert=True)
            elif isinstance(event, Message):
                await event.answer("Доступ запрещён")
            return None
        return await handler(event, data)


def create_router(service) -> Router:
    router = Router()
    router.message.middleware(OwnerMiddleware(service.owner_id))
    router.callback_query.middleware(OwnerMiddleware(service.owner_id))
    repo = service.repo
    cards = OrderCards(service)
    shown_channels: dict[int, tuple[datetime, list[int]]] = {}

    def channel_page(mode: str, page: int, user_id: int) -> tuple[str, InlineKeyboardMarkup]:
        all_channels = repo.monitored_channels()
        channels = [channel for channel in all_channels if mode == "all" or channel.status == mode]
        total_pages = max(1, (len(channels) + 4) // 5)
        page = min(max(page, 1), total_pages)
        selected = channels[(page - 1) * 5:page * 5]
        shown_channels[user_id] = (datetime.now(timezone.utc), [channel.id for channel in selected])
        active = sum(channel.status == "approved" for channel in all_channels)
        lines = ["📡 Мои каналы", f"Всего: {len(all_channels)} · ✅ активных: {active} · ⏸ отключённых: {len(all_channels) - active}",
                 f"Страница {page}/{total_pages} · " + {"all": "Все", "approved": "Активные", "paused": "Отключённые"}[mode]]
        rows = []
        for number, channel in enumerate(selected, 1):
            lines.append(f"\n{number}. {channel.title[:120]}\n" +
                         (f"@{channel.username}" if channel.username else "Приватный канал") + "\n" +
                         ("💤 Общая пауза площадок" if channel.status == "approved" and service.source_paused(channel)
                          else "✅ Мониторинг активен" if channel.status == "approved" else "⏸ Мониторинг отключён"))
            buttons = []
            if channel.username and re.fullmatch(r"[A-Za-z0-9_]{5,32}", channel.username):
                buttons.append(InlineKeyboardButton(text=f"{number}. 🔗 Открыть", url=f"https://t.me/{channel.username}"))
            else:
                buttons.append(InlineKeyboardButton(text=f"{number}. 🔗 Нет ссылки", callback_data="my:unavailable"))
            action = "off" if channel.status == "approved" else "on"
            buttons.append(InlineKeyboardButton(text="⏸ Не следить" if action == "off" else "▶️ Следить",
                                                callback_data=f"my:{action}:{channel.id}:{mode}:{page}"))
            rows.append(buttons)
        if not selected:
            lines.append("\nКаналов здесь пока нет.")
        rows.append([InlineKeyboardButton(text=("✅ " if mode == key else "") + label,
                                          callback_data=f"my:list:{key}:1") for key, label in
                     (("all", "Все"), ("approved", "Активные"), ("paused", "Отключённые"))])
        navigation = []
        if page > 1:
            navigation.append(InlineKeyboardButton(text="⬅️ Назад", callback_data=f"my:list:{mode}:{page - 1}"))
        if page < total_pages:
            navigation.append(InlineKeyboardButton(text="➡️ Далее", callback_data=f"my:list:{mode}:{page + 1}"))
        if navigation:
            rows.append(navigation)
        rows.append([InlineKeyboardButton(text="🏠 Главное меню", callback_data="my:menu")])
        return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows)

    async def show_channels(message: Message, mode: str = "all", page: int = 1, edit: bool = False,
                            user_id: int | None = None) -> None:
        text, keyboard = channel_page(mode, page, user_id or service.owner_id)
        if edit:
            try:
                await message.edit_text(text, reply_markup=keyboard)
            except TelegramBadRequest as exc:
                if "message is not modified" not in str(exc).lower():
                    raise
        else:
            await message.answer(text, reply_markup=keyboard)

    def channel_stats_page(page: int) -> tuple[str, InlineKeyboardMarkup]:
        def local_time(value) -> str:
            if value is None:
                return "нет"
            value = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
            return value.astimezone(ZoneInfo("Asia/Yekaterinburg")).strftime("%d.%m %H:%M")

        rows = repo.channel_report()
        rows.sort(key=lambda row: (row["channel"].status != "approved",
                                   -row["conversations"], -row["contacts"], service.channel_interval(row), -row["positive_30d"],
                                   -row["alerts"], -row["posts"]))
        total_pages = max(1, (len(rows) + 7) // 8)
        page = min(max(page, 1), total_pages)
        selected = rows[(page - 1) * 8:page * 8]
        active_rows = [row for row in rows if row["channel"].status == "approved"]
        totals = (sum(row["posts"] for row in active_rows), sum(row["alerts"] for row in active_rows),
                  sum(row["applied"] for row in active_rows))
        lines = [f"📊 Каналы · 7 дней · {page}/{total_pages}",
                 f"Отслеживается: {sum(row['channel'].status == 'approved' for row in rows)} из {len(rows)}",
                 f"Постов: {totals[0]} · карточек: {totals[1]} · твоих откликов: {totals[2]}"]
        for row in selected:
            channel = row["channel"]
            name = f"@{channel.username}" if channel.username else channel.title
            interval = service.channel_interval(row)
            frequency = ("пауза" if channel.status != "approved" else
                         "площадки на паузе" if service.source_paused(channel) else
                         "30 с" if interval == .5 else f"{int(interval)} мин")
            lines.append(f"\n{name} · {frequency}\n"
                         f"Прямых контактов {row['contacts']} · предметных диалогов {row['conversations']}\n"
                         f"Постов {row['posts']} · карточек {row['alerts']} · не подошло {row['rejected']} · откликов {row['applied']} · "
                         f"ответов {row['replied']} · интересно {row['liked']} · сохранено {row['saved']}\n"
                         f"Последний пост: {local_time(row['last_post'])} · проверен: {local_time(row['checked_at'])} (Екб)")
        navigation = []
        if page > 1:
            navigation.append(InlineKeyboardButton(text="⬅️ Назад", callback_data=f"channelstats:{page - 1}"))
        if page < total_pages:
            navigation.append(InlineKeyboardButton(text="➡️ Далее", callback_data=f"channelstats:{page + 1}"))
        keyboard = [navigation] if navigation else []
        keyboard.append([InlineKeyboardButton(text="📡 Мои каналы", callback_data="menu:sources")])
        return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=keyboard)

    async def show_channel_stats(message: Message, page: int = 1, edit: bool = False) -> None:
        text, keyboard = channel_stats_page(page)
        if edit:
            await message.edit_text(text, reply_markup=keyboard)
        else:
            await message.answer(text, reply_markup=keyboard)

    def resolve_channel(target: str, user_id: int, enabled: bool) -> list:
        channels = [channel for channel in repo.monitored_channels()
                    if channel.status == ("paused" if enabled else "approved")]
        ordinals = {"первый": 1, "первого": 1, "второй": 2, "второго": 2,
                    "третий": 3, "третьего": 3, "четвёртый": 4, "четвертого": 4,
                    "пятый": 5, "пятого": 5}
        number = ordinals.get(target.split()[0]) if target else None
        if number is not None:
            shown = shown_channels.get(user_id)
            if not shown or (datetime.now(timezone.utc) - shown[0]).total_seconds() > 1800 or number > len(shown[1]):
                return []
            return [channel for channel in channels if channel.id == shown[1][number - 1]]
        target = target.lstrip("@").casefold()
        exact = [channel for channel in channels if (channel.username or "").casefold() == target
                 or channel.title.casefold() == target]
        return exact or [channel for channel in channels if target in channel.title.casefold()]

    async def change_channel(channel_id: int, enabled: bool) -> str:
        channel = repo.get_channel(channel_id)
        if channel is None or channel.status not in {"approved", "paused"}:
            return "Канал не найден в списке отслеживаемых."
        if channel.status == ("approved" if enabled else "paused"):
            return "Статус уже установлен."
        try:
            changed = await service.set_channel_monitoring(channel_id, enabled)
        except Exception:
            log.exception("Переключение канала %s", channel_id)
            return "Не удалось проверить доступ к каналу. Мониторинг не изменён."
        if not changed:
            return "Статус уже изменился. Обнови список."
        return (f"✅ Мониторинг «{channel.title}» возобновлён." if enabled else
                f"✅ Канал «{channel.title}» отключён. Новые заказы из него не отслеживаю.")
    def settings_text() -> str:
        return "Уведомления: подходящие IT-варианты с доступным откликом. Для начальных AI-вакансий форму с неизвестной стоимостью помечаю отдельно. Выбери категории и группы поиска:"

    def settings_keyboard() -> InlineKeyboardMarkup:
        rows = []
        for key, label in EMPLOYMENT_LABELS.items():
            enabled = repo.setting("employment_" + key, "false" if key == "full_time_role" else "true") == "true"
            rows.append([InlineKeyboardButton(text=("✅ " if enabled else "⬜ ") + label,
                                              callback_data=f"toggle:employment:{key}")])
        beginner_enabled = repo.setting("employment_beginner_ai_role", "true") == "true"
        rows.append([InlineKeyboardButton(text=("✅ " if beginner_enabled else "⬜ ") + "Начинающий AI-специалист (штат)",
                                          callback_data="toggle:employment:beginner_ai_role")])
        for key, label in (("development", "Разработка"), ("telegram_automation", "Telegram и автоматизация"),
                           ("project_work", "Проектная работа"), ("english", "English"),
                           ("vibe_work", "Вайбкодинг и AI-вакансии")):
            enabled = repo.setting("search_group_" + key, "true") == "true"
            rows.append([InlineKeyboardButton(text=("✅ " if enabled else "⬜ ") + "Поиск: " + label,
                                              callback_data=f"toggle:search:{key}")])
        return InlineKeyboardMarkup(inline_keyboard=rows)

    def analytics_text(days: int | None) -> str:
        values = repo.analytics(days)
        applied, replied, won = values["applied"], values["replied"], values["won"]
        response_rate = f"{values['replied_from_applied'] / applied:.0%}" if applied else "Недостаточно данных"
        win_rate = f"{values['won_from_applied'] / applied:.0%}" if applied else "Недостаточно данных"
        sources = repo.top_channels(3, days)
        queries = repo.top_queries(days)
        return (f"Аналитика: {days or 'всё время'} дн.\n"
                f"Публикаций найдено: {values['found']}\n"
                f"Уникальных заказов: {values['jobs']}\n"
                f"Подходящих с бесплатным откликом: {values['unique']}\n"
                f"Откликнулся: {applied} · Ответов: {replied} · Получил заказ: {won}\n"
                f"Доля ответов: {response_rate} · Доля выигранных: {win_rate}\n"
                "Полезные источники: " + (", ".join(f"@{name} ({count})" for name, count, *_ in sources) or "Недостаточно данных") + "\n"
                "Поисковые запросы: " + (", ".join(f"{phrase} ({count})" for phrase, count in queries) or "Недостаточно данных"))

    def analytics_keyboard() -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="7 дней", callback_data="analytics:7"),
            InlineKeyboardButton(text="30 дней", callback_data="analytics:30"),
            InlineKeyboardButton(text="Всё время", callback_data="analytics:all")]])

    async def switch_menu(message: Message, keyboard: ReplyKeyboardMarkup, title: str) -> None:
        await message.answer(title, reply_markup=keyboard, disable_notification=True)
        try:
            await message.delete()
        except Exception:
            log.exception("Не удалось удалить нажатие кнопки меню")

    async def add_channels(message: Message, raw: str) -> None:
        try:
            usernames = parse_channel_list(raw)
        except ValueError as exc:
            await message.answer(f"{exc}. Пример: @channel_name")
            return
        results = []
        for username in usernames:
            try:
                channel = await service.add_channel("@" + username)
                results.append(f"@{username}: проверьте карточку и нажмите «Добавить»" if channel
                               else f"@{username}: канал уже известен")
            except ValueError as exc:
                results.append(f"@{username}: {exc}")
            except Exception as exc:
                log.exception("Ручное добавление канала %s", username)
                results.append(f"@{username}: не удалось добавить ({type(exc).__name__})")
        await message.answer("\n".join(results)[:4000])

    @router.message(Command("start"))
    async def start(message: Message):
        await message.answer("Выберите действие на кнопках ниже.", reply_markup=main_menu())

    @router.message(Command("menu"))
    async def menu(message: Message):
        await message.answer("Главное меню", reply_markup=main_menu())

    @router.message(Command("status"))
    async def status(message: Message):
        stats = repo.stats()
        monitoring = ("на паузе" if repo.setting("monitoring_paused", "false") == "true" else
                      "по результатам: 2–30 минут; @program_job каждые 30 секунд")
        telegram_status = "подключён" if service.source.client.is_connected() else "отключён"
        provider_status = (f"OpenRouter: {service.ai.last_status}, модель {service.ai.model}, учтено сегодня ${repo.cost_today():.4f}"
                           if service.ai.provider == "openrouter" else
                           f"Сторонний API: {service.ai.last_status}, модель {service.ai.model}; остаток и расходы смотри у продавца")
        await message.answer(f"Источники: {stats['approved']} · кандидаты: {stats['pending']}\n"
                             f"Поиск новых чатов: по бесплатному лимиту Telegram\nМониторинг: {monitoring}\n"
                             "Присылаю: разовые IT-заказы и IT-работу/подработку с явным вайбкодингом\n"
                             "Уведомления: без порога рейтинга\n"
                             f"{provider_status}\n"
                             f"Telegram: {telegram_status}")

    @router.message(Command("check"))
    async def check(message: Message):
        await message.answer(await health_text(service))

    @router.message(Command("today"))
    async def today(message: Message):
        if service.monitor_lock.locked():
            await message.answer("Проверка уже идёт. Попробуй ещё раз после её завершения.")
            return
        await message.answer("Проверяю все публикации за сегодня в одобренных каналах. Подходящие предложения пришлю отдельно.")
        try:
            channels, scanned, new, sent, errors = await service.backfill_today()
        except Exception:
            log.exception("Ручная проверка публикаций за сегодня")
            await message.answer("Проверка прервалась. Подробности записаны в журнал бота.")
            return
        await message.answer(f"Проверка за сегодня завершена: каналов {channels}, публикаций {scanned}, "
                             f"новых для базы {new}, карточек отправлено {sent}."
                             + (" Если контакт не подтверждён, это указано в карточке." if sent else
                                " Новых подходящих вариантов для отправки не осталось." if not errors else "")
                             + (f" Ошибки в {len(errors)} случаях; попробуй позже ещё раз." if errors else ""))

    @router.message(Command("sources", "channels"))
    async def sources(message: Message):
        parts = (message.text or "").split()
        try:
            page = int(parts[1]) if len(parts) > 1 else 1
        except ValueError:
            page = 1
        await show_channels(message, page=page, user_id=message.from_user.id if message.from_user else None)

    @router.message(Command("channelstats"))
    async def channelstats(message: Message):
        await show_channel_stats(message)

    @router.message(Command("platforms"))
    async def platforms(message: Message):
        channels = [channel for channel in repo.list_channels("approved")
                    if service.platform_source(channel)]
        enabled = service.platforms_enabled()
        label = "⏸ Выключить площадки" if enabled else "▶️ Включить площадки"
        text = (f"Площадки: {'включены' if enabled else 'на паузе'}\n"
                f"Объявления без прямого Telegram-контакта {'проверяются' if enabled else 'не присылаются'}.\n"
                f"Источники без прямого отклика ({len(channels)}):\n"
                + ("\n".join(f"• @{c.username} — {c.title}" for c in channels) or "Пока нет"))
        await message.answer(text[:4000], reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text=label, callback_data=f"platforms:{'off' if enabled else 'on'}")]]))

    @router.message(Command("pending"))
    async def pending(message: Message):
        channels = []
        for channel in repo.list_channels("pending"):
            candidate = repo.get_candidate(channel.id)
            if not service.source_paused(channel):
                channels.append(channel)
        if not channels:
            await message.answer("Нет каналов на подтверждении")
            return
        parts = (message.text or "").split()
        try:
            page = max(1, int(parts[1])) if len(parts) > 1 else 1
        except ValueError:
            page = 1
        selected = channels[(page - 1) * 20:page * 20]
        if not selected:
            await message.answer("На этой странице нет каналов")
            return
        await message.answer(f"Кандидаты: страница {page} из {(len(channels) + 19) // 20}. Следующая: /pending {page + 1}")
        for channel in selected:
            candidate = repo.get_candidate(channel.id)
            if candidate and not candidate.owner_notified:
                await service.notify_candidate(channel)
            else:
                await message.answer(f"{channel.title} · @{channel.username}", reply_markup=candidate_keyboard(channel.id))

    @router.message(Command("add"))
    async def add(message: Message):
        parts = (message.text or "").split(maxsplit=1)
        if len(parts) != 2:
            await message.answer("Пример: /add @channel_name или /add @first @second")
            return
        await add_channels(message, parts[1])

    @router.message(Command("latest"))
    async def latest(message: Message):
        jobs = repo.jobs()
        await job_list(message, jobs, "Последние заказы")

    @router.message(Command("top"))
    async def top(message: Message):
        jobs = sorted(repo.jobs(60, 50), key=lambda item: item.score or 0, reverse=True)[:10]
        await job_list(message, jobs, "Лучшие заказы")

    async def followed(message: Message):
        await job_list(message, repo.followed_jobs(), "Отслеживаемые заказы")

    async def show_queue(message, kind, page=0, edit=False):
        lines = [MENU_LABELS[kind]]
        buttons = []
        size = 6
        if kind == "waiting":
            items = repo.awaiting_replies()
        elif kind == "unreviewed":
            items = service.unreviewed_leads()
        else:
            raw = service.unreviewed_leads(kind)
            items = [*raw, *service.lead_queue(kind)]
            items.sort(key=lambda item: (sales_focus(item.text), item.published_at.replace(tzinfo=timezone.utc))
                       if not isinstance(item, tuple) else (item[1], item[0].created_at.replace(tzinfo=timezone.utc)),
                       reverse=True)
        page = min(max(0, page), max(0, (len(items) - 1) // size))
        if kind == "direct":
            count, talks, estimates, paid = repo.pilot_results()
            lines.append(f"Первые 10 разных адресатов: {count}/10. Предметных диалогов {talks}, "
                         f"запросов оценки {estimates}, оплат {paid}.")
            lines.append("Вверху боты, автоматизация и ремонт сайтов. Этап сделки отметь в карточке.")
        if kind == "waiting":
            lines.append("Входящие по отправкам через бота. Отметь обработанные старые сообщения вручную.")
        if kind == "unreviewed":
            lines.append("Публикации с IT-признаками. Можно открыть оригинал, пока ИИ ещё проверяет заказ.")
        for item in items[page * size:(page + 1) * size]:
            if kind == "waiting":
                reply, username, title = item
                lines.append(f"#{reply.job_id} · {title or 'Заказ'}\n{reply.text[:240]}")
                buttons.append([InlineKeyboardButton(text=f"Чат @{username}", url=f"https://t.me/{username}"),
                                InlineKeyboardButton(text="Обработано", callback_data=f"handled:{reply.id}:{page}"),
                                InlineKeyboardButton(text="Карточка", callback_data=f"card:home:{reply.job_id}")])
            elif kind == "unreviewed" or not isinstance(item, tuple):
                buttons.append([InlineKeyboardButton(text="🕓 " + " ".join(item.text.split())[:58],
                                                     callback_data=f"rawlead:{item.id}")])
            else:
                job, focus = item
                label = ("★ " if focus else "") + f"#{job.id} {job.title or 'Заказ'}"
                buttons.append([InlineKeyboardButton(text=label[:64], callback_data=f"card:home:{job.id}")])
        if not items:
            lines.append("Сейчас здесь пусто.")
        nav = []
        if page:
            nav.append(InlineKeyboardButton(text="← Назад", callback_data=f"queue:{kind}:{page-1}"))
        if (page + 1) * size < len(items):
            nav.append(InlineKeyboardButton(text="Дальше →", callback_data=f"queue:{kind}:{page+1}"))
        if nav:
            buttons.append(nav)
        send = message.edit_text if edit else message.answer
        await send("\n\n".join(lines), reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons) if buttons else None,
                   link_preview_options=NO_PREVIEW)

    async def job_list(message, jobs, title):
        if not jobs:
            await message.answer("Отслеживаемых заказов пока нет. Нажми «Отслеживать заказ» в карточке."
                                 if title == "Отслеживаемые заказы" else "Заказов пока нет")
            return
        rows = [[InlineKeyboardButton(text=f"#{j.id} · {j.score}/100 · {j.title or 'Заказ'}"[:64],
                                      callback_data=f"card:home:{j.id}")] for j in jobs]
        await message.answer(title + " — выбери карточку:", reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))

    @router.message(Command("stats"))
    async def stats(message: Message):
        values = repo.stats()
        await message.answer("\n".join(f"{key}: {value}" for key, value in values.items()))

    @router.message(Command("analytics"))
    async def analytics(message: Message):
        await message.answer(analytics_text(30), reply_markup=analytics_keyboard())

    @router.message(Command("outreach"))
    async def outreach(message: Message):
        enabled = service.outreach.enabled()
        button = InlineKeyboardButton(text="⏸ Пауза" if enabled else "▶️ Включить",
                                      callback_data="outreach:off" if enabled else "outreach:on")
        keyboard = InlineKeyboardMarkup(inline_keyboard=[[button]])
        for index, page in enumerate(service.outreach.report()):
            await message.answer(page, reply_markup=keyboard if index == 0 else None, link_preview_options=NO_PREVIEW)

    @router.message(Command("insights"))
    async def insights(message: Message):
        queries = sorted(repo.search_queries(), key=lambda item: (item.suitable_jobs, item.new_sources, item.applications), reverse=True)[:5]
        lines = ["Эффективность поиска:"]
        lines.extend(f"• {q.phrase}: поисков {q.searches}, источников {q.new_sources}, подходящих {q.suitable_jobs}, дублей {q.duplicates}, откликов {q.applications}, ответов {q.replies}" for q in queries)
        lines.append("Полезные каналы:")
        lines.extend(f"• @{name}: {count} заказов, {apps} откликов, {replies} ответов, {wins} побед"
                     for name, count, apps, replies, wins in repo.top_channels())
        rejected = repo.rejection_counts()
        if rejected:
            lines.append("Причины отклонения: " + ", ".join(f"{reason} — {count}" for reason, count in rejected))
        retry = repo.setting("discovery_retry_at")
        if retry:
            try:
                until = datetime.fromisoformat(retry)
                if until > datetime.now(timezone.utc):
                    lines.append(f"Поиск ждёт лимит Telegram до {until.astimezone(ZoneInfo('Asia/Yekaterinburg')).strftime('%d.%m %H:%M')} (Екб)")
            except ValueError:
                pass
        errors = [(q.phrase, q.last_error) for q in repo.search_queries() if q.last_error]
        if errors:
            lines.append("Последняя ошибка: " + errors[-1][0] + " — " + errors[-1][1])
        await message.answer("\n".join(lines)[:4000])

    @router.message(Command("settings"))
    async def settings(message: Message):
        await message.answer(settings_text(), reply_markup=settings_keyboard())

    @router.message(Command("note"))
    async def note(message: Message):
        parts = (message.text or "").split(maxsplit=2)
        if len(parts) < 3 or not parts[1].isdigit() or not repo.set_job_note(int(parts[1]), parts[2]):
            await message.answer("Пример: /note 12 Созвон в пятницу")
            return
        await message.answer("Заметка сохранена")

    @router.message(Command("amount"))
    async def amount(message: Message):
        parts = (message.text or "").split(maxsplit=2)
        if len(parts) < 3 or not parts[1].isdigit() or not repo.set_job_amount(int(parts[1]), parts[2]):
            await message.answer("Пример: /amount 12 25000 ₽")
            return
        await message.answer("Сумма сохранена")

    @router.message(Command("discover"))
    async def discover(message: Message):
        if service.discovery_lock.locked():
            await message.answer("Поиск уже идёт. Подожди итоговое сообщение.")
            return
        await message.answer("Запускаю поиск IT-чатов. Когда проверка закончится, пришлю итог и карточки подходящих чатов.")
        try:
            status, found, errors, retry = await service.discover()
        except Exception:
            log.exception("Ручной поиск чатов")
            await message.answer("Поиск завершился с ошибкой. Подробности записаны в журнал бота.")
            return
        if status == "running":
            await message.answer("Поиск уже идёт. Подожди итоговое сообщение.")
        elif status == "wait":
            time = retry.astimezone(ZoneInfo("Asia/Yekaterinburg")).strftime("%d.%m %H:%M") if retry else "позже"
            await message.answer(f"Бесплатный поиск Telegram пока недоступен. Повторю после {time} (Екб)."
                                 + (f" Новых чатов на рассмотрение: {found}." if found else ""))
        elif status == "error":
            await message.answer("Поиск остановлен: нет соединения с Telegram для чтения каналов. "
                                 "Бот попробует подключиться заново при следующей проверке.")
        else:
            await message.answer(f"Поиск завершён. Новых чатов на рассмотрение: {found}."
                                 + (f" Ошибок при проверке: {errors}." if errors else ""))

    @router.message(F.text.in_({*MENU_SECTIONS, ADD_CHANNEL_LABEL, BACK_LABEL,
                                *MENU_LABELS.values(), *MENU_ACTIONS}))
    async def menu_action(message: Message):
        user = getattr(message, "from_user", None)
        if user:
            cards.pending.pop(user.id, None)
        if message.text in MENU_SECTIONS:
            await switch_menu(message, section_menu(message.text), "Выбери действие")
            return
        if message.text == BACK_LABEL:
            await switch_menu(message, main_menu(), "Главное меню")
            return
        if message.text == ADD_CHANNEL_LABEL:
            await message.answer("Пришлите @имя канала или ссылку t.me. Можно несколько через пробел.")
            return
        action = next((action for action, label in MENU_LABELS.items() if label == message.text), None)
        if action is None:
            action = MENU_ACTIONS[message.text]
        if action == "add":
            await message.answer("Пришлите @имя канала или ссылку t.me. Можно несколько через пробел.")
            return
        if action in {"direct", "platformjobs", "waiting", "unreviewed"}:
            await show_queue(message, action)
            return
        handlers = {"sources": sources, "channelstats": channelstats, "pending": pending, "platforms": platforms,
                    "latest": latest, "top": top, "followed": followed,
                    "status": status, "check": check, "today": today, "discover": discover,
                    "stats": stats, "analytics": analytics, "outreach": outreach, "insights": insights, "settings": settings}
        await handlers[action](message)

    @router.message()
    async def channel_list(message: Message):
        if await cards.accept_input(message):
            return
        raw = (message.text or "").strip()
        intent = channel_intent(raw)
        if intent:
            action, target = intent
            if action == "list":
                await show_channels(message, mode=target, user_id=message.from_user.id)
                return
            matches = resolve_channel(target, message.from_user.id, action == "on")
            if len(matches) == 1:
                await message.answer(await change_channel(matches[0].id, action == "on"))
                await show_channels(message, user_id=message.from_user.id)
            elif len(matches) > 1:
                await message.answer("Нашёл несколько каналов. Выбери нужный:", reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text=f"{channel.title[:35]} · @{channel.username or channel.id}",
                                          callback_data=f"my:{action}:{channel.id}:all:1")]
                    for channel in matches[:20]]))
            else:
                await message.answer("Канал не найден в нужном статусе. Открой «📡 Мои каналы» и выбери его кнопкой.")
            return
        if raw.startswith("@") or raw.startswith("https://t.me/"):
            await add_channels(message, raw)

    @router.callback_query()
    async def callbacks(callback: CallbackQuery):
        parts = (callback.data or "").split(":")
        try:
            if parts[0] == "queue" and len(parts) == 3 and parts[1] in {"direct", "platformjobs", "waiting", "unreviewed"}:
                await callback.answer()
                await show_queue(callback.message, parts[1], int(parts[2]), edit=True)
                return
            if parts[0] == "rawlead" and len(parts) == 2:
                job = service.open_unreviewed(int(parts[1]))
                if not job:
                    await callback.answer("Объявление уже проверено или источник на паузе.", show_alert=True)
                    return
                await callback.answer()
                await cards.show(callback.message, job.id)
                return
            if parts[0] == "handled" and len(parts) == 3:
                repo.handle_reply_by_id(int(parts[1]))
                await callback.answer("Обработано")
                await show_queue(callback.message, "waiting", int(parts[2]), edit=True)
                return
            if parts[0] == "send" and len(parts) == 3:
                await callback.answer()
                result = await service.outreach.send_reviewed(int(parts[1]), parts[2])
                await cards.show(callback.message, int(parts[1]), notice=result)
                return
            if parts in (["outreach", "on"], ["outreach", "off"]):
                service.outreach.set_enabled(parts[1] == "on")
                await callback.answer("Настройка сохранена")
                await callback.message.edit_reply_markup(reply_markup=None)
                await outreach(callback.message)
                return
            if parts[0] in {"card", "feedback", "field", "plan", "draft"}:
                await cards.handle(callback)
                return
            if parts[0] == "demo":
                from .demo_widget import handle_widget
                await handle_widget(callback, repo)
                return
            if parts[0] == "my":
                if parts == ["my", "unavailable"]:
                    await callback.answer("У этого канала нет доступной публичной ссылки", show_alert=True)
                    return
                if parts == ["my", "menu"]:
                    await callback.message.answer("Главное меню", reply_markup=main_menu())
                    await callback.answer()
                    return
                if len(parts) == 4 and parts[1] == "list" and parts[2] in {"all", "approved", "paused"}:
                    await show_channels(callback.message, parts[2], int(parts[3]), edit=True,
                                        user_id=callback.from_user.id)
                    await callback.answer()
                    return
                if len(parts) == 5 and parts[1] in {"on", "off"} and parts[3] in {"all", "approved", "paused"}:
                    result = await change_channel(int(parts[2]), parts[1] == "on")
                    await show_channels(callback.message, parts[3], int(parts[4]), edit=True,
                                        user_id=callback.from_user.id)
                    await callback.answer(result, show_alert=True)
                    return
            if len(parts) == 2 and parts[0] == "channelstats":
                await show_channel_stats(callback.message, int(parts[1]), edit=True)
                await callback.answer()
                return
            if len(parts) == 2 and parts[0] == "menu" and parts[1] in MENU_LABELS:
                action = parts[1]
                await callback.answer()
                if action in {"direct", "platformjobs", "waiting", "unreviewed"}:
                    await show_queue(callback.message, action)
                    return
                handlers = {"sources": sources, "channelstats": channelstats, "pending": pending, "platforms": platforms, "latest": latest,
                            "top": top, "followed": followed,
                            "status": status, "check": check, "today": today,
                            "discover": discover, "stats": stats, "analytics": analytics,
                            "insights": insights, "settings": settings}
                await handlers[action](callback.message)
                return
            if len(parts) == 3 and parts[0] == "toggle":
                family, key = parts[1:]
                if family == "employment" and key in {*EMPLOYMENT_LABELS, "beginner_ai_role"}:
                    setting = "employment_" + key
                elif family == "search" and key in DISCOVERY_GROUPS:
                    setting = "search_group_" + key
                else:
                    await callback.answer("Неизвестная настройка", show_alert=True)
                    return
                current = repo.setting(setting, "false" if key == "full_time_role" else "true") == "true"
                repo.set_setting(setting, "false" if current else "true")
                await callback.message.edit_reply_markup(reply_markup=settings_keyboard())
                await callback.answer("Настройка сохранена")
                return
            if len(parts) == 2 and parts[0] == "analytics" and parts[1] in {"7", "30", "all"}:
                days = None if parts[1] == "all" else int(parts[1])
                await callback.message.edit_text(analytics_text(days), reply_markup=analytics_keyboard())
                await callback.answer()
                return
            if len(parts) == 3 and parts[0] == "settings":
                await callback.answer("Порог отключён: присылаются все подходящие IT-варианты", show_alert=True)
                return
            if len(parts) == 2 and parts[0] == "platforms" and parts[1] in {"on", "off"}:
                await service.set_platforms_enabled(parts[1] == "on")
                await callback.answer("Площадки включены" if parts[1] == "on" else "Площадки на паузе")
                await platforms(callback.message)
                return
            if len(parts) == 3 and parts[0] == "channel":
                channel_id = int(parts[2])
                initial_cursor = 0
                if parts[1] == "approved":
                    channel = repo.get_channel(channel_id)
                    if channel is None or channel.status != "pending":
                        await callback.answer("Канал уже обработан", show_alert=True)
                        return
                    initial_cursor = await service.source.latest_message_id(channel)
                changed = repo.transition_channel(channel_id, parts[1], initial_cursor)
                if changed and (getattr(callback.message, "text", "") or "").startswith("Новые чаты на рассмотрение"):
                    rows = [row for row in callback.message.reply_markup.inline_keyboard
                            if not any(button.callback_data == f"channel:{parts[1]}:{channel_id}" or
                                       button.callback_data == f"channel:{'rejected' if parts[1] == 'approved' else 'approved'}:{channel_id}"
                                       for button in row)]
                    await callback.message.edit_reply_markup(
                        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows) if rows else None)
                await callback.answer("Статус обновлён" if changed else "Канал уже обработан", show_alert=not changed)
                return
            if len(parts) == 2 and parts[0] == "examples":
                candidate = repo.get_candidate(int(parts[1]))
                examples = candidate.examples if candidate else []
                await callback.message.answer("\n\n".join(examples)[:4000] or "Примеры не найдены")
                await callback.answer()
                return
        except Exception:
            log.exception("Действие кнопки")
            await callback.answer("Не удалось выполнить действие; попробуйте позже", show_alert=True)
            return
        await callback.answer("Неизвестное действие", show_alert=True)

    return router
