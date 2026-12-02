from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from scout.ai import OpenRouter, ProviderPaused, draft_problem
from scout.cards import card_text
from scout.core import offline_draft, review_conditions
from scout.models import Setting
from scout.service import ScoutService


def service_and_lead(repo):
    channel = repo.candidate(913, "jobsfeed", "Jobs", "", None, 60, "", [])
    repo.transition_channel(channel.id, "approved")
    body = "Нужен ремонт сайта. На телефоне сломалась форма. Напишите со стоимостью. Контакт: @client12345"
    now = datetime.now(timezone.utc)
    msg = repo.save_message(channel.id, 9, body, "https://t.me/jobsfeed/9", now, {})
    source = SimpleNamespace(outreach_recipient=AsyncMock(return_value=SimpleNamespace(id=555)),
                             send_outreach=AsyncMock(return_value=SimpleNamespace(id=20, date=now)))
    bot = SimpleNamespace(send_message=AsyncMock(return_value=SimpleNamespace(message_id=90)))
    return ScoutService(repo, source, SimpleNamespace(ask=AsyncMock()), bot, 1), channel, msg


@pytest.mark.asyncio
async def test_offline_lead_owner_preview_and_reply_lifecycle(repo):
    service, channel, msg = service_and_lead(repo)
    repo.set_setting("ai_retry_at", (datetime.now(timezone.utc) + timedelta(minutes=15)).isoformat())
    await service.process_pending()
    await service.process_pending()
    service.ai.ask.assert_not_awaited()
    service.source.send_outreach.assert_not_awaited()
    assert service.bot.send_message.await_count == 2  # One outage alert and one actionable card.
    assert [m.id for m in service.unreviewed_leads("direct")] == [msg.id]
    assert service.unreviewed_leads("platformjobs") == []
    job = service.open_unreviewed(msg.id)
    assert "Заказчик просит цену" in card_text(repo, job.id)
    assert service.outreach.target(channel, msg, {"status": "direct_free"}) is None
    before = service.outreach.manual_preview(job.id)
    repo.save_analysis(job.id, "draft_saved", "owner", {"draft": "Добрый день! Можно ссылку на форму?"})
    assert "изменился" in await service.outreach.send_reviewed(job.id, before[3])
    service.source.send_outreach.assert_not_awaited()
    after = service.outreach.manual_preview(job.id)
    assert "подтвердил" in await service.outreach.send_reviewed(job.id, after[3])
    await service.outreach.send_reviewed(job.id, after[3])
    service.source.send_outreach.assert_awaited_once()
    assert service.source.send_outreach.await_args.args[1] == after[2]
    assert repo.pilot_results() == (1, 0, 0, 0)
    for n in [21, 22]:
        repo.record_outreach_reply(555, n, datetime.now(timezone.utc), "Текст", 20)
    assert len(repo.awaiting_replies()) == 1
    repo.handle_replies(555, 21)
    newest, _, _ = repo.awaiting_replies()[0]
    assert newest.message_id == 22
    repo.handle_reply_by_id(newest.id)
    assert not repo.awaiting_replies()
    repo.add_feedback(job.id, "estimate")
    repo.add_feedback(job.id, "paid")
    assert repo.pilot_results() == (1, 1, 1, 1)


@pytest.mark.asyncio
async def test_provider_conflict_pauses_across_instances(repo):
    calls = []
    def respond(request):
        calls.append(request)
        return httpx.Response(409, json={"error": {"message": "Токены в пакете закончились."}})
    for kind in ["prefilter", "draft", "deep"]:
        ai = OpenRouter("test", "model", repo, 1)
        await ai.client.aclose()
        ai.client = httpx.AsyncClient(transport=httpx.MockTransport(respond), base_url="https://test.invalid")
        try:
            with pytest.raises(ProviderPaused):
                await ai.ask(kind, "Нужен бот")
        finally:
            await ai.close()
    assert len(calls) == 1
    assert "закончились" in repo.setting("ai_pause_reason")


def test_manual_pilot_survives_restart_and_explicit_opt_in(repo):
    with repo.factory.begin() as db:
        db.delete(db.get(Setting, "review_pilot_started_at"))
    repo.set_setting("outreach_enabled_at", "old")
    repo.seed()
    assert not repo.setting("outreach_enabled_at")
    repo.set_setting("outreach_enabled_at", "new")
    repo.seed()
    assert repo.setting("outreach_enabled_at") == "new"


def test_first_contact_constraints_and_natural_text():
    assert review_conditions("Только Бишкек. Напишите в лс со стоимостью")
    assert len(review_conditions("Только Самара. Напишите в лс со стоимостью")) == 2
    assert review_conditions("Пришлите примеры работ")
    assert not review_conditions("Нужен только сайт")
    assert draft_problem("Пришлите ссылку и доступ к админке.")
    for text in ["У нас сломалась форма", "Нужен бот для заявок", "Каталог товаров с фото"]:
        assert draft_problem(offline_draft(text), text) is None


@pytest.mark.asyncio
async def test_menu_routes_pending_and_reviewed_leads(repo):
    from scout.bot import MENU_LABELS, create_router
    service, channel, message = service_and_lead(repo)
    job = service.open_unreviewed(message.id)
    repo.save_analysis(job.id, "deep", "test", {"score": 70, "title": "Починка формы"})
    repo.mark_message(message.id, "linked")
    project = repo.candidate(914, "freelancers_kwork", "Kwork", "", None, 50, "", [])
    repo.transition_channel(project.id, "approved")
    repo.set_setting("platform_sources_enabled", "true")
    url = "https://kwork.ru/projects/987654/view"
    raw = repo.save_message(project.id, 11, "Заказ Kwork: нужен бот для записи клиентов", url,
                            datetime.now(timezone.utc), {"outbound_links": [{"url": url}]})
    router = create_router(service)
    press = next(x.callback for x in router.message.handlers if x.callback.__name__ == "menu_action")
    for kind, button in (("direct", f"card:home:{job.id}"), ("platformjobs", f"rawlead:{raw.id}"),
                         ("unreviewed", f"rawlead:{raw.id}")):
        tap = SimpleNamespace(text=MENU_LABELS[kind], from_user=None, answer=AsyncMock())
        await press(tap)
        keyboard = tap.answer.await_args.kwargs["reply_markup"].inline_keyboard
        assert [b.callback_data for row in keyboard for b in row] == [button]
    assert service.outreach.manual_preview(job.id)[1] == "client12345"
