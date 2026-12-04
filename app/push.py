"""Deliver committed notification events through Firebase Cloud Messaging."""

import asyncio
import json
import logging
import os
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from app.database import Database
from app.models import DeviceToken, Notification, NotificationSetting, User

logger = logging.getLogger(__name__)
PREFERENCES = {
    "VALIDATION_PASSED": "validation_enabled",
    "PHOTO_REJECTED": "validation_enabled",
    "MATCHED": "match_enabled",
    "POSTCARD_RECEIVED": "postcard_enabled",
    "SEARCH_EXPIRED": "search_expired_enabled",
    "SYSTEM": "system_enabled",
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
                await deliver_next(database, messaging, firebase, exceptions.FirebaseError)
            except SQLAlchemyError as exc:
                logger.warning("Push delivery paused (%s)", type(exc).__name__)
                await asyncio.sleep(15)
            else:
                await asyncio.sleep(1)
    finally:
        firebase_admin.delete_app(firebase)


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
                Notification.created_at >= now - timedelta(hours=1),
            )
            .order_by(Notification.push_available_at, Notification.id)
            .limit(1)
            .with_for_update(of=Notification, skip_locked=True)
        )
        if event is None:
            return

        preferences = await session.get(NotificationSetting, event.user_id)
        setting = PREFERENCES.get(event.type)
        if setting and (preferences is None or getattr(preferences, setting)):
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
                                title=event.title, body=event.message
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


def push_credentials() -> str | None:
    return os.getenv("DALM_FCM_CREDENTIALS_JSON") or None
