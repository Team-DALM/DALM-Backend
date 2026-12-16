"""Deliver committed notification events through Firebase Cloud Messaging."""

import asyncio
import json
import logging
import os
from datetime import UTC, datetime, time, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import exists, or_, select
from sqlalchemy.exc import SQLAlchemyError

from app.core.database import Database
from app.core.i18n import normalize_locale, notification_text
from app.db.models import DeviceToken, Notification, NotificationSetting, Photo, User

SEOUL = ZoneInfo("Asia/Seoul")
logger = logging.getLogger(__name__)
PREFERENCES = {
    "VALIDATION_PASSED": "validation_enabled",
    "PHOTO_REJECTED": "validation_enabled",
    "MATCHED": "match_enabled",
    "POSTCARD_RECEIVED": "postcard_enabled",
    "SEARCH_EXPIRED": "search_expired_enabled",
    "SYSTEM": "system_enabled",
    "REPORT_RESOLVED": "system_enabled",
}


async def run_push_delivery(database: Database, credentials_json: str) -> None:
    import firebase_admin
    from firebase_admin import credentials, exceptions, messaging

    config = json.loads(credentials_json)
    options = {"httpTimeout": 10}
    if config.get("type") == "external_account":
        from google.auth import load_credentials_from_dict

        project_id = os.environ["DALM_FCM_PROJECT_ID"]
        google_credentials, _ = load_credentials_from_dict(
            config, scopes=["https://www.googleapis.com/auth/firebase.messaging"]
        )

        class FederatedCredentials(credentials.Base):
            def get_credential(self):
                return google_credentials

        credential = FederatedCredentials()
        options["projectId"] = project_id
    else:
        credential = credentials.Certificate(config)

    firebase = firebase_admin.initialize_app(credential, options, name="dalm-push")
    try:
        while True:
            try:
                await enqueue_record_reminders(database, datetime.now(UTC))
                await deliver_next(database, messaging, firebase, exceptions.FirebaseError)
            except SQLAlchemyError as exc:
                logger.warning("Push delivery paused (%s)", type(exc).__name__)
                await asyncio.sleep(15)
            else:
                await asyncio.sleep(1)
    finally:
        firebase_admin.delete_app(firebase)


def quiet_hours_end(now: datetime, start: str | None, end: str | None) -> datetime | None:
    if start is None or end is None:
        return None
    local = now.astimezone(SEOUL)
    start_time, end_time = time.fromisoformat(start), time.fromisoformat(end)
    current_time = local.time()
    end_date = local.date()
    if start_time < end_time:
        if not start_time <= current_time < end_time:
            return None
    elif current_time >= start_time:
        end_date += timedelta(days=1)
    elif current_time >= end_time:
        return None
    return datetime.combine(end_date, end_time, SEOUL)


def registered_today(user_id, today):
    return exists().where(
        Photo.user_id == user_id,
        Photo.registered_date == today,
        Photo.status.in_(("VALIDATING", "SEARCHING", "MATCHED", "EXPIRED", "DELETED")),
    )


async def enqueue_record_reminders(database: Database, now: datetime) -> None:
    local = now.astimezone(SEOUL)
    today = local.date()
    async with database.session_factory() as session:
        settings = await session.scalars(
            select(NotificationSetting)
            .join(User, User.id == NotificationSetting.user_id)
            .where(
                User.status == "ACTIVE",
                NotificationSetting.reminder_time <= local.strftime("%H:%M"),
                or_(
                    NotificationSetting.last_reminder_date.is_(None),
                    NotificationSetting.last_reminder_date < today,
                ),
                ~registered_today(NotificationSetting.user_id, today),
                exists().where(DeviceToken.user_id == NotificationSetting.user_id),
            )
            .order_by(NotificationSetting.reminder_time, NotificationSetting.user_id)
            .limit(100)
            .with_for_update(of=NotificationSetting, skip_locked=True)
        )
        for preference in settings:
            preference.last_reminder_date = today
            session.add(Notification(
                user_id=preference.user_id,
                type="RECORD_REMINDER",
                title="오늘의 장면을 남겨보세요",
                message="오늘 기억하고 싶은 사진 한 장을 기록해 보세요.",
            ))
        await session.commit()


async def deliver_next(database, messaging, firebase, firebase_error):
    now = datetime.now(UTC)
    async with database.session_factory() as session:
        event = await session.scalar(
            select(Notification)
            .join(User, User.id == Notification.user_id)
            .where(
                User.status == "ACTIVE",
                Notification.deleted_at.is_(None),
                Notification.push_finished_at.is_(None),
                Notification.push_available_at <= now,
                Notification.created_at >= now - timedelta(days=2),
                Notification.push_available_at >= now - timedelta(hours=1),
            )
            .order_by(Notification.push_available_at, Notification.id)
            .limit(1)
            .with_for_update(of=Notification, skip_locked=True)
        )
        if event is None:
            return

        preferences = await session.get(NotificationSetting, event.user_id)
        setting = PREFERENCES.get(event.type)
        enabled = setting is not None and (preferences is None or getattr(preferences, setting))
        if event.type == "RECORD_REMINDER":
            today = now.astimezone(SEOUL).date()
            enabled = (
                preferences is not None
                and preferences.reminder_time is not None
                and now.astimezone(SEOUL).strftime("%H:%M") >= preferences.reminder_time
                and event.created_at.astimezone(SEOUL).date() == today
                and not await session.scalar(select(registered_today(event.user_id, today)))
            )
        if enabled and preferences is not None:
            resume_at = quiet_hours_end(now, preferences.quiet_start, preferences.quiet_end)
            if resume_at is not None:
                event.push_available_at = resume_at
                await session.commit()
                return
        if enabled:
            devices = await session.scalars(
                select(DeviceToken).where(
                    DeviceToken.user_id == event.user_id,
                    DeviceToken.created_at <= event.created_at,
                )
            )
            retry = False
            for device in devices:
                data = {"notification_id": str(event.id), "type": event.type}
                if event.target_type:
                    data["target_type"] = event.target_type
                if event.target_id:
                    data["target_id"] = str(event.target_id)
                try:
                    await asyncio.to_thread(
                        messaging.send,
                        messaging.Message(
                            token=device.token,
                            notification=messaging.Notification(
                                **push_text(event, getattr(device, "locale", None))
                            ),
                            data=data,
                        ),
                        app=firebase,
                    )
                except messaging.UnregisteredError:
                    await session.delete(device)
                except firebase_error as exc:
                    logger.warning("FCM delivery failed (%s)", type(exc).__name__)
                    retry = True
            if retry:
                event.push_available_at = now + timedelta(seconds=60)
                await session.commit()
                return

        event.push_finished_at = now
        await session.commit()


def push_text(event, locale: str | None) -> dict[str, str]:
    """기기에 저장된 언어로 알림 제목·본문을 만든다. 모르는 문구는 저장된 원문(한국어) 그대로."""
    resolved = normalize_locale(locale) or "ko"
    return {
        "title": notification_text(event.title, resolved),
        "body": notification_text(event.message, resolved),
    }


def push_credentials() -> str | None:
    return os.getenv("DALM_FCM_CREDENTIALS_JSON") or None
