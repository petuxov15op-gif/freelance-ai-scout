from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import re

from sqlalchemy import case, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker

from .core import kwork_project_url, normalize_link, normalize_text, similar, text_hash
from .db import transaction
from .models import (AIUsage, Analysis, Channel, ChannelCandidate, Feedback, Job,
                     JobSource, Message, MonitoringState, Notification, Outreach, OutreachReply,
                     SearchQuery, Setting, utcnow)

OUTREACH_UNCONFIRMED = "Отправка не подтверждена"
TELEGRAM_MENTION = re.compile(r"(?<![\w.])@[A-Za-z][A-Za-z0-9_]{4,31}\b")


class Repository:
    def __init__(self, factory: sessionmaker):
        self.factory = factory

    def seed(self) -> None:
        with transaction(self.factory) as db:
            if not db.get(Setting, "review_pilot_started_at"):
                db.add(Setting(key="review_pilot_started_at", value=utcnow().isoformat()))
                auto = db.get(Setting, "outreach_enabled_at")
                if auto:
                    auto.value = ""
            if not db.get(Setting, "instant_notifications_start_at"):
                db.add(Setting(key="instant_notifications_start_at", value=utcnow().isoformat()))
            if not db.get(Setting, "kwork_auto_start_at"):
                db.add(Setting(key="kwork_auto_start_at", value=utcnow().isoformat()))

    def setting(self, key: str, default: str = "") -> str:
        with self.factory() as db:
            row = db.get(Setting, key)
            return row.value if row else default

    def set_setting(self, key: str, value: str) -> None:
        with transaction(self.factory) as db:
            row = db.get(Setting, key)
            if row:
                row.value = value
            else:
                db.add(Setting(key=key, value=value))

    def candidate(self, telegram_id: int, username: str | None, title: str, description: str | None,
                  query: str | None, usefulness: int, reason: str, examples: list[str]) -> Channel | None:
        with transaction(self.factory) as db:
            channel = db.scalar(select(Channel).where(Channel.telegram_id == telegram_id))
            if channel:
                if query is None and channel.status == "rejected":
                    channel.status = "pending"
                    channel.reviewed_at = None
                    channel.username = username
                    channel.title = title[:255]
                    channel.description = description
                    candidate = db.scalar(select(ChannelCandidate).where(ChannelCandidate.channel_id == channel.id))
                    if candidate:
                        candidate.query = None
                        candidate.usefulness = usefulness
                        candidate.reason = reason
                        candidate.examples = examples[:5]
                        candidate.owner_notified = False
                    return channel
                return None
            channel = Channel(telegram_id=telegram_id, username=username, title=title[:255], description=description, status="pending")
            db.add(channel)
            db.flush()
            db.add(ChannelCandidate(channel_id=channel.id, query=query, usefulness=usefulness,
                                    reason=reason, examples=examples[:5]))
            return channel

    def list_channels(self, status: str) -> list[Channel]:
        with self.factory() as db:
            return list(db.scalars(select(Channel).where(Channel.status == status).order_by(Channel.id)))

    def monitored_channels(self) -> list[Channel]:
        with self.factory() as db:
            return list(db.scalars(select(Channel).where(Channel.status.in_(("approved", "paused"))).order_by(Channel.id)))

    def get_channel(self, channel_id: int) -> Channel | None:
        with self.factory() as db:
            return db.get(Channel, channel_id)

    def approved_channel(self, telegram_id: int) -> Channel | None:
        with self.factory() as db:
            return db.scalar(select(Channel).where(Channel.telegram_id == telegram_id, Channel.status == "approved"))

    def get_candidate(self, channel_id: int) -> ChannelCandidate | None:
        with self.factory() as db:
            return db.scalar(select(ChannelCandidate).where(ChannelCandidate.channel_id == channel_id))

    def mark_candidate_notified(self, channel_id: int) -> None:
        with transaction(self.factory) as db:
            candidate = db.scalar(select(ChannelCandidate).where(ChannelCandidate.channel_id == channel_id))
            if candidate:
                candidate.owner_notified = True

    def transition_channel(self, channel_id: int, status: str, initial_cursor: int = 0) -> bool:
        if status not in {"approved", "rejected", "blocked"}:
            raise ValueError("Недопустимый статус")
        if initial_cursor < 0:
            raise ValueError("Курсор сообщения не может быть отрицательным")
        with transaction(self.factory) as db:
            channel = db.get(Channel, channel_id)
            if channel is None or channel.status != "pending":
                return False
            channel.status = status
            channel.reviewed_at = utcnow()
            if status == "approved":
                db.add(MonitoringState(channel_id=channel_id, last_message_id=initial_cursor))
            return True

    def set_monitoring(self, channel_id: int, enabled: bool, latest_cursor: int = 0) -> bool:
        if latest_cursor < 0:
            raise ValueError("Курсор сообщения не может быть отрицательным")
        with transaction(self.factory) as db:
            channel = db.get(Channel, channel_id)
            expected = "paused" if enabled else "approved"
            if channel is None or channel.status != expected:
                return False
            if enabled:
                state = db.get(MonitoringState, channel_id)
                if state is None:
                    state = MonitoringState(channel_id=channel_id, last_message_id=latest_cursor)
                    db.add(state)
                elif latest_cursor > state.last_message_id:
                    state.last_message_id = latest_cursor
            else:
                db.execute(update(Message).where(Message.channel_id == channel_id, Message.status == "pending")
                           .values(status="irrelevant", rejection_reason="channel_paused"))
            channel.status = "approved" if enabled else "paused"
            return True

    def cursor(self, channel_id: int) -> int:
        with self.factory() as db:
            state = db.get(MonitoringState, channel_id)
            return state.last_message_id if state else 0

    def advance_cursor(self, channel_id: int, message_id: int) -> None:
        with transaction(self.factory) as db:
            state = db.get(MonitoringState, channel_id)
            if state and message_id > state.last_message_id:
                state.last_message_id = message_id

    def mark_channel_checked(self, channel_id: int) -> None:
        with transaction(self.factory) as db:
            state = db.get(MonitoringState, channel_id)
            if state:
                state.checked_at = utcnow()

    def save_message(self, channel_id: int, telegram_message_id: int, text: str, link: str | None,
                     published_at: datetime, metadata: dict, advance_cursor: bool = True) -> Message:
        with transaction(self.factory) as db:
            message = db.scalar(select(Message).where(Message.channel_id == channel_id,
                                                      Message.telegram_message_id == telegram_message_id,
                                                      Message.part_number == 0))
            if message is None:
                message = Message(channel_id=channel_id, telegram_message_id=telegram_message_id,
                                  text=text, link=link, normalized_link=normalize_link(link), text_hash=text_hash(text),
                                  published_at=published_at, metadata_json=metadata)
                db.add(message)
                db.flush()
            state = db.get(MonitoringState, channel_id)
            if advance_cursor and state and telegram_message_id > state.last_message_id:
                state.last_message_id = telegram_message_id
            return message

    def split_message(self, message_id: int, parts: list[tuple[str, str | None, dict]]) -> list[Message]:
        with transaction(self.factory) as db:
            parent = db.get(Message, message_id)
            if not parent or parent.status != "pending" or parent.part_number:
                return []
            children = []
            for number, (text, link, metadata) in enumerate(parts, start=1):
                # A Telegram digest URL identifies the whole publication, not an individual job.
                project_url = kwork_project_url([{"url": link}]) if link else None
                child = Message(channel_id=parent.channel_id, telegram_message_id=parent.telegram_message_id,
                                part_number=number, text=text, link=link, normalized_link=normalize_link(project_url),
                                text_hash=text_hash(text), published_at=parent.published_at,
                                discovered_at=parent.discovered_at, metadata_json=metadata)
                children.append(child)
            db.add_all(children)
            parent.status = "split"
            return children

    def mark_message(self, message_id: int, status: str, reason: str | None = None) -> None:
        with transaction(self.factory) as db:
            message = db.get(Message, message_id)
            message.status = status
            message.rejection_reason = reason

    def pending_messages(self, limit: int | None = 500, channel_id: int | None = None) -> list[Message]:
        with self.factory() as db:
            query = select(Message).where(Message.status == "pending").order_by(Message.id)
            if channel_id is not None:
                query = query.where(Message.channel_id == channel_id)
            return list(db.scalars(query.limit(limit) if limit is not None else query))

    def previously_irrelevant(self, message: Message) -> bool:
        with self.factory() as db:
            return bool(db.scalar(select(Message.id).where(Message.text_hash == message.text_hash,
                             Message.status == "irrelevant", Message.id != message.id).limit(1)))

    def attach_job(self, message: Message) -> tuple[Job, bool]:
        with transaction(self.factory) as db:
            existing_source = db.scalar(select(JobSource).where(JobSource.message_id == message.id))
            if existing_source:
                return db.get(Job, existing_source.job_id), False
            match = self._match_job(db, message)
            created = match is None
            if created:
                identity = (message.metadata_json or {}).get("contact_url") or f"channel:{message.channel_id}"
                canonical_hash = hashlib.sha256((message.text_hash + "|" + identity).encode()).hexdigest()
                match = Job(canonical_hash=canonical_hash)
                db.add(match)
                db.flush()
            db.add(JobSource(job_id=match.id, message_id=message.id))
            return match, created

    def matching_job(self, message: Message) -> Job | None:
        with self.factory() as db:
            return self._match_job(db, message)

    @staticmethod
    def _match_job(db, message: Message) -> Job | None:
        if message.normalized_link:
            match = db.scalar(select(Job).join(JobSource).join(Message).where(
                Message.normalized_link == message.normalized_link).limit(1))
            if match:
                return match
        exact = db.execute(select(Job, Message).join(JobSource, JobSource.job_id == Job.id)
                           .join(Message, Message.id == JobSource.message_id)
                           .where(Message.text_hash == message.text_hash).limit(200)).all()
        for job, other in exact:
            old_contact = (other.metadata_json or {}).get("contact_url")
            new_contact = (message.metadata_json or {}).get("contact_url")
            if (old_contact and old_contact == new_contact) or (not old_contact and not new_contact and other.channel_id == message.channel_id):
                return job
        recent = db.execute(select(Job, Message).join(JobSource, JobSource.job_id == Job.id)
                            .join(Message, Message.id == JobSource.message_id)
                            .order_by(Job.id.desc()).limit(200)).all()
        # Similarity alone merges independent customers using the same template.
        # Require a shared, confirmed contact when links differ.
        contact = (message.metadata_json or {}).get("contact_url")
        if not contact:
            return None
        return next((job for job, other in recent if (other.metadata_json or {}).get("contact_url") == contact
                     and (other.channel_id, other.telegram_message_id) != (message.channel_id, message.telegram_message_id)
                     and similar(message.text, other.text)), None)

    def set_job_details(self, job_id: int, employment: str, contact: dict) -> None:
        with transaction(self.factory) as db:
            job = db.get(Job, job_id)
            job.employment_type = employment
            job.contact_status = contact["status"]
            job.contact_method = contact["method"]
            job.contact_url = contact.get("url")

    def save_analysis(self, job_id: int, kind: str, model: str, result: dict, *, owner_edit: bool = False) -> None:
        with transaction(self.factory) as db:
            existing = db.scalar(select(Analysis).where(Analysis.job_id == job_id, Analysis.kind == kind, Analysis.model == model))
            if existing:
                if owner_edit:
                    previous = existing.result
                    observed = previous.get("edited_before_apply")
                    has_baseline = "case_id" in previous or previous.get("offline_draft") or observed is not None
                    if db.get(Job, job_id).applied_at is None and has_baseline:
                        observed = bool(observed or previous["draft"].strip() != result["draft"].strip())
                    if observed is not None:
                        result = {**result, "edited_before_apply": observed}
                existing.result = result
            else:
                db.add(Analysis(job_id=job_id, kind=kind, model=model, result=result))
            if kind == "deep":
                job = db.get(Job, job_id)
                job.title = result["title"][:255]
                job.score = result["score"]

    def analysis(self, job_id: int, kind: str = "deep") -> Analysis | None:
        with self.factory() as db:
            return db.scalar(select(Analysis).where(Analysis.job_id == job_id, Analysis.kind == kind).order_by(Analysis.id.desc()))

    def job(self, job_id: int) -> Job | None:
        with self.factory() as db:
            return db.get(Job, job_id)

    def job_link(self, job_id: int) -> str | None:
        with self.factory() as db:
            return db.scalar(select(Message.link).join(JobSource).join(Channel, Channel.id == Message.channel_id)
                             .where(JobSource.job_id == job_id)
                             .order_by(case((Channel.status == "approved", 0), else_=1), Message.id).limit(1))

    def job_original(self, job_id: int) -> str | None:
        with self.factory() as db:
            return db.scalar(select(Message.text).join(JobSource).where(JobSource.job_id == job_id).limit(1))

    def job_message(self, job_id: int) -> Message | None:
        with self.factory() as db:
            return db.scalar(select(Message).join(JobSource).where(JobSource.job_id == job_id).limit(1))

    def job_channel(self, job_id: int) -> Channel | None:
        with self.factory() as db:
            return db.scalar(select(Channel).join(Message).join(JobSource)
                             .where(JobSource.job_id == job_id)
                             .order_by(case((Channel.status == "approved", 0), else_=1), Message.id).limit(1))

    def jobs(self, minimum_score: int = 0, limit: int = 10) -> list[Job]:
        with self.factory() as db:
            return list(db.scalars(select(Job).where(Job.score >= minimum_score).order_by(Job.created_at.desc()).limit(limit)))

    def pending_review_rows(self, channel_id=None, since=None):
        with self.factory() as db:
            closed = select(JobSource.message_id).join(Job).where(
                or_(Job.status.not_in(("new", "interesting")), Job.applied_at.is_not(None)))
            query = select(Message, Channel).join(Channel).where(
                Message.status == "pending", Channel.status == "approved", Message.id.not_in(closed))
            if channel_id is not None:
                query = query.where(Message.channel_id == channel_id)
            if since is not None:
                query = query.where(Message.published_at >= since)
            return db.execute(query.order_by(Message.published_at.desc(), Message.id.desc())).all()

    def source_message(self, message_id: int):
        with self.factory() as db:
            return db.get(Message, message_id)

    def job_sources(self, job_id: int):
        with self.factory() as db:
            return db.execute(select(Message, Channel).join(Channel).join(JobSource)
                              .where(JobSource.job_id == job_id).order_by(Message.id)).all()

    def open_leads(self):
        with self.factory() as db:
            return db.execute(select(Job, Message, Channel).select_from(Job)
                              .join(JobSource, JobSource.job_id == Job.id).join(Message, Message.id == JobSource.message_id)
                              .join(Channel, Channel.id == Message.channel_id)
                              .where(Job.status.in_(("new", "interesting")), Job.applied_at.is_(None),
                                     Job.score.is_not(None), Channel.status == "approved")
                              .order_by(Message.published_at.desc(), Job.id.desc())).all()

    def awaiting_replies(self):
        with self.factory() as db:
            rows = db.execute(select(OutreachReply, Outreach.username, Job.title)
                              .join(Outreach, Outreach.job_id == OutreachReply.job_id)
                              .join(Job, Job.id == Outreach.job_id)
                              .where(OutreachReply.handled.is_(False),
                                     Job.status.not_in(("irrelevant", "rejected", "won", "paid")))
                              .order_by(OutreachReply.received_at.desc(), OutreachReply.id.desc()))
            newest = {}
            for reply, username, title in rows:
                newest.setdefault(reply.peer_id, (reply, username, title))
            return list(newest.values())

    def handle_reply_by_id(self, reply_id: int):
        with self.factory() as db:
            reply = db.get(OutreachReply, reply_id)
            if reply:
                self.handle_replies(reply.peer_id, reply.message_id)

    def handle_replies(self, peer_id: int, through: int):
        with transaction(self.factory) as db:
            db.execute(update(OutreachReply).where(OutreachReply.peer_id == peer_id,
                       OutreachReply.message_id <= through, OutreachReply.handled.is_(False)).values(handled=True))

    def pilot_results(self):
        start = datetime.fromisoformat(self.setting("review_pilot_started_at"))
        with self.factory() as db:
            rows = db.execute(select(Job, Outreach.peer_id).outerjoin(Outreach)
                              .where(Job.applied_at >= start, Job.contact_status == "direct_free",
                                     Job.contact_url.is_not(None)).order_by(Job.applied_at, Job.id)).all()
            known = {job.contact_url.lower(): peer for job, peer in rows if peer}
            cohort = {}
            for job, peer in rows:
                identity = known.get(job.contact_url.lower()) or job.contact_url.lower()
                if identity in cohort or len(cohort) < 10:
                    cohort.setdefault(identity, []).append(job.id)
            actions = {}
            for job_id, action in db.execute(select(Feedback.job_id, Feedback.action)
                                              .where(Feedback.created_at >= start)):
                actions.setdefault(job_id, set()).add(action)
            stages = [set().union(*(actions.get(i, set()) for i in ids)) for ids in cohort.values()]
            return (len(stages), sum(bool(s & {"negotiating", "estimate", "won", "paid"}) for s in stages),
                    sum("estimate" in s for s in stages), sum("paid" in s for s in stages))

    def followed_jobs(self, limit: int = 20) -> list[Job]:
        with self.factory() as db:
            return list(db.scalars(select(Job).where(Job.saved.is_(True)).order_by(Job.created_at.desc()).limit(limit)))

    def set_job_following(self, job_id: int, following: bool) -> None:
        with transaction(self.factory) as db:
            job = db.get(Job, job_id)
            if job:
                job.saved = following

    def pending_instant_jobs(self, minimum_score: int, channel_id: int | None = None) -> list[Job]:
        started_at = datetime.fromisoformat(self.setting("instant_notifications_start_at"))
        with self.factory() as db:
            query = select(Job).where(Job.score >= minimum_score, Job.created_at >= started_at,
                                      ~Job.id.in_(select(Notification.job_id).where(Notification.kind == "instant")))
            if channel_id is not None:
                source_jobs = select(JobSource.job_id).join(Message).where(Message.channel_id == channel_id)
                query = query.where(Job.id.in_(source_jobs))
            return list(db.scalars(query.limit(100)))

    def today_unsent_job_ids(self, since: datetime) -> list[int]:
        with self.factory() as db:
            query = (select(Job.id).join(JobSource, JobSource.job_id == Job.id)
                     .join(Message, Message.id == JobSource.message_id)
                     .join(Channel, Channel.id == Message.channel_id)
                     .where(Channel.status == "approved", Job.status != "irrelevant", Message.published_at >= since,
                            ~Job.id.in_(select(Notification.job_id).where(Notification.kind == "instant")))
                     .distinct().order_by(Job.id))
            return list(db.scalars(query))

    def sent_notification_count(self) -> int:
        with self.factory() as db:
            return db.scalar(select(func.count()).select_from(Notification).where(Notification.sent_at.is_not(None)))

    def claim_notification(self, job_id: int, kind: str) -> bool:
        try:
            with transaction(self.factory) as db:
                db.add(Notification(job_id=job_id, kind=kind))
            return True
        except IntegrityError:
            return False

    def finish_notification(self, job_id: int, kind: str, telegram_message_id: int) -> None:
        with transaction(self.factory) as db:
            note = db.scalar(select(Notification).where(Notification.job_id == job_id, Notification.kind == kind))
            note.telegram_message_id = telegram_message_id
            note.sent_at = utcnow()

    def release_notification(self, job_id: int, kind: str) -> None:
        with transaction(self.factory) as db:
            note = db.scalar(select(Notification).where(Notification.job_id == job_id, Notification.kind == kind))
            if note and note.sent_at is None:
                db.delete(note)

    def recover_stale_notifications(self) -> None:
        cutoff = utcnow() - timedelta(minutes=10)
        with transaction(self.factory) as db:
            stale = db.scalars(select(Notification).where(Notification.sent_at.is_(None), Notification.created_at < cutoff)).all()
            for note in stale:
                db.delete(note)

    def add_feedback(self, job_id: int, action: str) -> None:
        with transaction(self.factory) as db:
            self._record_feedback(db, db.get(Job, job_id), action)

    def _record_feedback(self, db, job: Job, action: str, at: datetime | None = None,
                         change_status: bool = True) -> None:
        at = at or utcnow()
        db.add(Feedback(job_id=job.id, action=action, created_at=at))
        if change_status:
            job.status = action
        first_application = action == "applied" and job.applied_at is None
        first_reply = action == "replied" and job.replied_at is None
        if first_application:
            job.applied_at = at
        if first_reply:
            job.replied_at = at
        candidate = db.scalar(select(ChannelCandidate).join(Channel, Channel.id == ChannelCandidate.channel_id)
                              .join(Message, Message.channel_id == Channel.id)
                              .join(JobSource, JobSource.message_id == Message.id)
                              .where(JobSource.job_id == job.id, ChannelCandidate.query.is_not(None)).limit(1))
        if candidate and (first_application or first_reply):
            query = db.scalar(select(SearchQuery).where(SearchQuery.phrase == candidate.query))
            if query:
                field = "applications" if first_application else "replies"
                setattr(query, field, getattr(query, field) + 1)

    def start_outreach(self, job_id: int, source_id: int, username: str, text: str) -> bool:
        try:
            with transaction(self.factory) as db:
                job = db.get(Job, job_id)
                if job.applied_at is not None or job.status not in {"new", "interesting"}:
                    return False
                db.add(Outreach(job_id=job_id, source_id=source_id, username=username, text=text))
            return True
        except IntegrityError:
            return False

    def has_outreach(self, job_id: int) -> bool:
        with self.factory() as db:
            return db.get(Outreach, job_id) is not None

    def reserve_outreach_recipient(self, job_id: int, peer_id: int) -> bool:
        with transaction(self.factory) as db:
            row = db.get(Outreach, job_id)
            row.peer_id = peer_id
            # Persist the recipient before Telegram is called and serialize competing writes in SQLite.
            db.flush()
            history = db.execute(
                select(Outreach, Message.text).join(Message, Message.id == Outreach.source_id)
                .where(Outreach.peer_id == peer_id, Outreach.job_id != job_id,
                       or_(Outreach.sent_at.is_not(None), Outreach.problem.is_(None),
                           Outreach.problem == OUTREACH_UNCONFIRMED))
            )
            cutoff = row.started_at - timedelta(days=1)
            post = TELEGRAM_MENTION.sub("", db.get(Message, row.source_id).text)
            draft = normalize_text(row.text)
            for previous, previous_post in history:
                if ((previous.sent_at or previous.started_at) >= cutoff or normalize_text(previous.text) == draft
                        or similar(TELEGRAM_MENTION.sub("", previous_post), post)):
                    db.delete(row)
                    return False
            return True

    def finish_outreach(self, job_id: int, peer_id: int | None, message_id: int | None = None,
                        sent_at: datetime | None = None, problem: str | None = None) -> None:
        with transaction(self.factory) as db:
            row = db.get(Outreach, job_id)
            row.peer_id, row.sent_message_id, row.sent_at, row.problem = peer_id, message_id, sent_at, problem
            if sent_at is not None:
                job = db.get(Job, job_id)
                self._record_feedback(db, job, "applied", sent_at, change_status=job.status in {"new", "interesting"})

    def record_outreach_reply(self, peer_id: int, message_id: int, received_at: datetime,
                              text: str, reply_to: int | None = None) -> bool:
        try:
            with transaction(self.factory) as db:
                query = select(Outreach).where(Outreach.peer_id == peer_id, Outreach.sent_at <= received_at,
                                               Outreach.sent_message_id < message_id)
                if reply_to is not None:
                    query = query.where(Outreach.sent_message_id <= reply_to)
                row = db.scalar(query.order_by(Outreach.sent_message_id.desc()).limit(1))
                if row is None:
                    return False
                db.add(OutreachReply(job_id=row.job_id, peer_id=peer_id, message_id=message_id,
                                     received_at=received_at, text=text))
                job = db.get(Job, row.job_id)
                if job.replied_at is None:
                    self._record_feedback(db, job, "replied", received_at, change_status=job.status == "applied")
            return True
        except IntegrityError:
            return False

    def pending_outreach_replies(self) -> list[tuple[OutreachReply, str, str | None]]:
        with self.factory() as db:
            query = (select(OutreachReply, Outreach.username, Job.title).join(Outreach, Outreach.job_id == OutreachReply.job_id)
                     .join(Job, Job.id == Outreach.job_id).where(OutreachReply.notified_at.is_(None))
                     .order_by(OutreachReply.id).limit(100))
            return [(reply, username, title) for reply, username, title in db.execute(query)]

    def finish_outreach_reply(self, reply_id: int) -> None:
        with transaction(self.factory) as db:
            db.get(OutreachReply, reply_id).notified_at = utcnow()

    def outreach_today(self, start: datetime, end: datetime) -> tuple[list, int]:
        with self.factory() as db:
            replies = (select(OutreachReply.job_id, func.count().label("count"))
                       .group_by(OutreachReply.job_id).subquery())
            rows = db.execute(
                select(Outreach, Job.title, Message.link, func.coalesce(replies.c.count, 0))
                .join(Job, Job.id == Outreach.job_id).join(Message, Message.id == Outreach.source_id)
                .outerjoin(replies, replies.c.job_id == Outreach.job_id)
                .where(func.coalesce(Outreach.sent_at, Outreach.started_at) >= start,
                       func.coalesce(Outreach.sent_at, Outreach.started_at) < end)
                .order_by(Outreach.started_at)
            ).all()
            replied = db.scalar(select(func.count()).select_from(OutreachReply).where(
                OutreachReply.received_at >= start, OutreachReply.received_at < end))
            return rows, replied

    def set_job_note(self, job_id: int, note: str) -> bool:
        with transaction(self.factory) as db:
            job = db.get(Job, job_id)
            if not job:
                return False
            job.note = note[:1000] or None
            return True

    def set_job_amount(self, job_id: int, amount: str) -> bool:
        with transaction(self.factory) as db:
            job = db.get(Job, job_id)
            if not job:
                return False
            job.amount = amount[:100] or None
            return True

    def search_queries(self, groups: set[str] | None = None) -> list[SearchQuery]:
        with self.factory() as db:
            query = select(SearchQuery).where(SearchQuery.enabled.is_(True))
            if groups is not None:
                query = query.where(SearchQuery.group.in_(groups))
            return list(db.scalars(query.order_by(SearchQuery.id)))

    def seed_search_queries(self, grouped: dict[str, tuple[str, ...]]) -> None:
        with transaction(self.factory) as db:
            existing = set(db.scalars(select(SearchQuery.phrase)))
            for group, phrases in grouped.items():
                for phrase in phrases:
                    if phrase not in existing:
                        db.add(SearchQuery(phrase=phrase, group=group))
                        existing.add(phrase)

    def record_search(self, phrase: str, **counts: int | str | None) -> None:
        with transaction(self.factory) as db:
            row = db.scalar(select(SearchQuery).where(SearchQuery.phrase == phrase))
            if not row:
                return
            for field in ("searches", "new_sources", "suitable_jobs", "duplicates"):
                setattr(row, field, getattr(row, field) + int(counts.get(field, 0) or 0))
            if counts.get("success"):
                row.last_success_at = utcnow()
                row.last_error = None
            if counts.get("error"):
                row.last_error = str(counts["error"])[:300]

    def analytics(self, days: int | None) -> dict:
        since = utcnow() - timedelta(days=days) if days else None
        with self.factory() as db:
            messages = select(func.count()).select_from(Message).where(Message.part_number == 0)
            jobs = select(func.count()).select_from(Job)
            unique = select(func.count()).select_from(Job).where(Job.score.is_not(None), Job.contact_status.in_(("direct_free", "platform_free")))
            if since:
                messages = messages.where(Message.discovered_at >= since)
                jobs = jobs.where(Job.created_at >= since)
                unique = unique.where(Job.created_at >= since)
            def action_ids(action):
                query = select(Feedback.job_id).where(Feedback.action == action)
                return query.where(Feedback.created_at >= since) if since else query
            def count_ids(query):
                return db.scalar(select(func.count(func.distinct(Job.id))).where(Job.id.in_(query))) or 0
            applied_ids = action_ids("applied")
            replied_ids = action_ids("replied")
            won_ids = action_ids("won")
            return {"found": db.scalar(messages) or 0, "jobs": db.scalar(jobs) or 0,
                    "unique": db.scalar(unique) or 0, "applied": count_ids(applied_ids),
                    "replied": count_ids(replied_ids), "won": count_ids(won_ids),
                    "replied_from_applied": db.scalar(select(func.count(func.distinct(Job.id))).where(
                        Job.id.in_(applied_ids), Job.id.in_(replied_ids))) or 0,
                    "won_from_applied": db.scalar(select(func.count(func.distinct(Job.id))).where(
                        Job.id.in_(applied_ids), Job.id.in_(won_ids))) or 0}

    def top_channels(self, limit: int = 5, days: int | None = None) -> list[tuple[str, int, int, int, int]]:
        with self.factory() as db:
            unique = func.count(func.distinct(JobSource.job_id))
            applied = func.count(func.distinct(case((Feedback.action == "applied", Job.id))))
            replied = func.count(func.distinct(case((Feedback.action == "replied", Job.id))))
            won = func.count(func.distinct(case((Feedback.action == "won", Job.id))))
            query = (select(Channel.username, unique, applied, replied, won)
                .join(Message, Message.channel_id == Channel.id)
                .join(JobSource, JobSource.message_id == Message.id)
                .join(Job, Job.id == JobSource.job_id)
                .outerjoin(Feedback, Feedback.job_id == Job.id)
                .where(Job.contact_status.in_(("direct_free", "platform_free")))
                .group_by(Channel.id).order_by((won * 10 + replied * 4 + applied * 2 + unique).desc()).limit(limit))
            if days:
                query = query.where(Job.created_at >= utcnow() - timedelta(days=days))
            return [(name or "?", count, apps, replies, wins) for name, count, apps, replies, wins in db.execute(query)]

    def top_queries(self, days: int | None = None, limit: int = 3) -> list[tuple[str, int]]:
        with self.factory() as db:
            unique = func.count(func.distinct(Job.id))
            query = (select(ChannelCandidate.query, unique)
                     .join(Channel, Channel.id == ChannelCandidate.channel_id)
                     .join(Message, Message.channel_id == Channel.id)
                     .join(JobSource, JobSource.message_id == Message.id)
                     .join(Job, Job.id == JobSource.job_id)
                     .where(ChannelCandidate.query.is_not(None), Job.contact_status.in_(("direct_free", "platform_free")))
                     .group_by(ChannelCandidate.query).order_by(unique.desc()).limit(limit))
            if days:
                query = query.where(Job.created_at >= utcnow() - timedelta(days=days))
            return list(db.execute(query))

    def rejection_counts(self, limit: int = 5) -> list[tuple[str, int]]:
        with self.factory() as db:
            return [(reason, count) for reason, count in db.execute(
                select(Message.rejection_reason, func.count()).where(Message.rejection_reason.is_not(None))
                .group_by(Message.rejection_reason).order_by(func.count().desc()).limit(limit))]

    def record_usage(self, model: str, purpose: str, usage: dict) -> None:
        with transaction(self.factory) as db:
            db.add(AIUsage(model=model, purpose=purpose, prompt_tokens=usage.get("prompt_tokens"),
                           completion_tokens=usage.get("completion_tokens"), actual_cost_usd=usage.get("cost")))

    def cost_today(self) -> float:
        today = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
        with self.factory() as db:
            return float(db.scalar(select(func.coalesce(func.sum(AIUsage.actual_cost_usd), 0)).where(AIUsage.created_at >= today)) or 0)

    def stats(self) -> dict:
        with self.factory() as db:
            return {"approved": db.scalar(select(func.count()).select_from(Channel).where(Channel.status == "approved")),
                    "pending": db.scalar(select(func.count()).select_from(Channel).where(Channel.status == "pending")),
                    "messages": db.scalar(select(func.count()).select_from(Message).where(Message.part_number == 0)),
                    "jobs": db.scalar(select(func.count()).select_from(Job))}

    def channel_report(self, days: int = 7) -> list[dict]:
        """Per-channel scans and outcomes; shared jobs belong to their first source."""
        since = utcnow() - timedelta(days=days)
        feedback_since = utcnow() - timedelta(days=30)
        with self.factory() as db:
            channels = list(db.scalars(select(Channel).where(Channel.status.in_(("approved", "paused"))).order_by(Channel.id)))
            report = {channel.id: {"channel": channel, "checked_at": None, "posts": 0,
                                   "last_post": None, "alerts": 0, "rejected": 0, "applied": 0,
                                   "replied": 0, "liked": 0, "positive_30d": 0, "saved": 0}
                      for channel in channels}
            for channel_id, checked_at in db.execute(select(MonitoringState.channel_id, MonitoringState.checked_at)):
                if channel_id in report:
                    report[channel_id]["checked_at"] = checked_at
            for channel_id, count in db.execute(select(Message.channel_id, func.count())
                                                .where(Message.part_number == 0, Message.published_at >= since).group_by(Message.channel_id)):
                if channel_id in report:
                    report[channel_id]["posts"] = count
            for channel_id, last_post in db.execute(select(Message.channel_id, func.max(Message.published_at))
                                                    .group_by(Message.channel_id)):
                if channel_id in report:
                    report[channel_id]["last_post"] = last_post
            first_source = {}
            for job_id, channel_id in db.execute(select(JobSource.job_id, Message.channel_id)
                                                 .join(Message, Message.id == JobSource.message_id)
                                                 .order_by(JobSource.job_id, JobSource.message_id)):
                first_source.setdefault(job_id, channel_id)
            jobs = {job.id: job for job in db.scalars(select(Job))}
            contacts = {channel.id: set() for channel in channels}
            conversations = {channel.id: set() for channel in channels}
            for job in jobs.values():
                source_id = first_source.get(job.id)
                if (source_id in contacts and job.contact_status == "direct_free" and job.contact_url
                        and job.created_at.replace(tzinfo=timezone.utc) >= since):
                    contacts[source_id].add(job.contact_url.lower())
            for job_id, in db.execute(select(Feedback.job_id).where(Feedback.created_at >= since,
                    Feedback.action.in_(("negotiating", "estimate", "won", "paid")))):
                source_id = first_source.get(job_id)
                job = jobs[job_id]
                if source_id in conversations and job.contact_status == "direct_free" and job.contact_url:
                    conversations[source_id].add(job.contact_url.lower())
            for key in report:
                report[key]["contacts"] = len(contacts[key])
                report[key]["conversations"] = len(conversations[key])
            for job_id, in db.execute(select(Notification.job_id).where(
                    Notification.kind == "instant", Notification.sent_at >= since)):
                channel_id = first_source.get(job_id)
                if channel_id in report:
                    report[channel_id]["alerts"] += 1
                    if jobs[job_id].status == "irrelevant":
                        report[channel_id]["rejected"] += 1
            actions = {channel.id: {"applied": set(), "replied": set(), "liked": set(),
                                    "positive_30d": set()} for channel in channels}
            positive = {"interesting", "applied", "replied", "negotiating", "won"}
            for job_id, action, created_at in db.execute(select(Feedback.job_id, Feedback.action, Feedback.created_at)
                                                         .where(Feedback.created_at >= feedback_since)):
                channel_id = first_source.get(job_id)
                if channel_id not in actions:
                    continue
                if action in positive and jobs[job_id].status in positive:
                    actions[channel_id]["positive_30d"].add(job_id)
                when = created_at if created_at.tzinfo else created_at.replace(tzinfo=timezone.utc)
                if when >= since:
                    field = "liked" if action == "interesting" else action
                    if field in {"applied", "replied", "liked"}:
                        actions[channel_id][field].add(job_id)
            for job_id, job in jobs.items():
                channel_id = first_source.get(job_id)
                if channel_id in report and job.saved and job.status != "irrelevant":
                    report[channel_id]["saved"] += 1
            for channel_id, values in actions.items():
                for field, ids in values.items():
                    report[channel_id][field] = len(ids)
            return list(report.values())

    def health_activity(self) -> dict:
        since = utcnow() - timedelta(hours=24)
        with self.factory() as db:
            return {
                "messages": db.scalar(select(func.count()).select_from(Message)
                                      .where(Message.part_number == 0, Message.discovered_at >= since)),
                "notifications": db.scalar(select(func.count()).select_from(Notification).where(Notification.sent_at >= since)),
                "last_notification": db.scalar(select(func.max(Notification.sent_at))),
            }
