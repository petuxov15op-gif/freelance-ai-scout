"""Owner's public work that can substantiate a first reply."""

import re

KWORK_PROFILE_URL = "https://kwork.ru/user/petuxov15"

CASES = {
    "freelance_ai_scout": {
        "description": (
            "Telegram-бот для поиска IT-заказов: читает одобренные каналы, "
            "отбирает подходящие объявления и присылает их владельцу. "
            "Владелец может запросить черновик отклика."
        ),
        "url": "https://github.com/petuxov15op-gif/freelance-ai-scout",
        "reply_line": "Похожий бот уже делал:",
    },
    "luna_booking": {
        "description": (
            "LUNA — интерактивное браузерное демо записи для nail-мастера: выбор услуги и времени, "
            "перенос и отмена. Окна демонстрационные. Telegram и календарь не подключены."
        ),
        "url": "https://luna-nails-bot-demo.epiclarch.chatgpt.site",
        "reply_line": "Демо записи для nail-мастера:",
    },
    "voice_typer": {
        "description": "VoiceTyper — приложение для диктовки на macOS, вставляет распознанный текст в активное поле.",
        "url": "https://github.com/petuxov15op-gif/VoiceTyper",
        "reply_line": "Мой пример диктовки на Mac:",
    },
    "faktum": {
        "description": "Фактум — личный помощник в Telegram с делами, напоминаниями и голосовым вводом.",
        "url": "https://github.com/petuxov15op-gif/faktum",
        "reply_line": "Мой Telegram-помощник:",
    },
}

# Each group represents an independent part of the use case.
MATCH_GROUPS = {
    "freelance_ai_scout": (
        r"\b(?:бот\w*|telegram)\b", r"\b(?:канал|объявлен|заказ)\w*",
        r"\b(?:монитор|отслеж|поиск|фильтр|собира)\w*",
    ),
    "luna_booking": (
        r"\b(?:маникюр|ногт|нейл|nail|барбершоп|парикмахер|бьюти)\w*|\bсалон\w*\s+красоты",
        r"\b(?:онлайн[ -]?запис|запис\w*\s+(?:онлайн|клиент|к\s+мастер|на\s+(?:при[её]м|услуг|маникюр))|бронирован\w*\s+(?:окон|времени|слот))",
    ),
    "voice_typer": (
        r"\b(?:macos|mac|маке|мака|макос|макбук\w*)\b",
        r"\b(?:диктовк\w*|голосов\w*\s+ввод|распознаван\w*\s+речи|транскрибац\w*)",
    ),
    "faktum": (
        r"\b(?:telegram|телеграм\w*|тг)\b",
        r"\b(?:помощник|ассистент)\w*",
        r"\b(?:напоминан|задач|заметк|расход|голосов)\w*",
    ),
}


def relevant_cases(announcement: str) -> dict:
    text = announcement.lower()
    return {
        key: CASES[key] for key, groups in MATCH_GROUPS.items()
        if all(re.search(pattern, text) for pattern in groups)
    }
