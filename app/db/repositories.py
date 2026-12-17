from calendar import monthrange
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from math import asin, cos, radians, sin, sqrt
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

from sqlalchemy import and_, delete, exists, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.core.errors import ApiError
from app.core.i18n import REJECTION_MESSAGES as I18N_REJECTION_MESSAGES
from app.db.models import (
    Block,
    DeviceToken,
    Match,
    MatchParticipant,
    ModerationAuditEvent,
    Notification,
    NotificationSetting,
    Photo,
    PhotoEmbedding,
    PhotoEmbeddingJob,
    PhotoValidation,
    Postcard,
    PostcardTranslationJob,
    Report,
    User,
    UserTerm,
)
from app.notifications.templates import TEMPLATES
from app.postcards.content import validate_postcard_content


def _visible_match_filters(user_id, partner, partner_photo):
    return (
        MatchParticipant.hidden_at.is_(None),
        Photo.deleted_at.is_(None),
        partner_photo.c.deleted_at.is_(None),
        partner_photo.c.status != "DELETED",
        ~exists(
            select(Block.blocked_id).where(
                or_(
                    and_(
                        Block.blocker_id == user_id,
                        Block.blocked_id == partner.c.user_id,
                    ),
                    and_(
                        Block.blocker_id == partner.c.user_id,
                        Block.blocked_id == user_id,
                    ),
                )
            )
        ),
        ~exists(
            select(Report.id).where(
                Report.reporter_id == user_id,
                or_(
                    and_(
                        Report.target_type == "PHOTO",
                        Report.target_id == partner.c.photo_id,
                    ),
                    and_(
                        Report.target_type == "USER",
                        Report.target_id == partner.c.user_id,
                    ),
                ),
            )
        ),
    )

def approximate_distance_km(
    first_latitude: int | None, first_longitude: int | None,
    second_latitude: int | None, second_longitude: int | None,
) -> int | None:
    if (
        first_latitude is None or first_longitude is None
        or second_latitude is None or second_longitude is None
    ):
        return None
    first_lat, second_lat = radians(first_latitude / 10), radians(second_latitude / 10)
    longitude_delta = radians((second_longitude - first_longitude) / 10)
    haversine = sin((second_lat - first_lat) / 2) ** 2 + (
        cos(first_lat) * cos(second_lat) * sin(longitude_delta / 2) ** 2
    )
    return round(12742 * asin(sqrt(min(1.0, haversine))) / 10) * 10


def _postcard_between(first_id, second_id):
    return or_(
        and_(Postcard.sender_id == first_id, Postcard.receiver_id == second_id),
        and_(Postcard.sender_id == second_id, Postcard.receiver_id == first_id),
    )


def _postcard_blocked():
    return exists().where(or_(
        and_(Block.blocker_id == Postcard.sender_id, Block.blocked_id == Postcard.receiver_id),
        and_(Block.blocker_id == Postcard.receiver_id, Block.blocked_id == Postcard.sender_id),
    ))


async def _hide_postcards_between(session: AsyncSession, first_id: UUID, second_id: UUID) -> None:
    await session.execute(
        update(Postcard).where(_postcard_between(first_id, second_id)).values(
            sender_hidden_at=func.coalesce(Postcard.sender_hidden_at, func.now()),
            receiver_hidden_at=func.coalesce(Postcard.receiver_hidden_at, func.now()),
        )
    )


class UserRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def dashboard_stats(self) -> dict[str, object]:
        midnight = datetime.now(ZoneInfo("Asia/Seoul")).replace(
            hour=0, minute=0, second=0, microsecond=0
        )
        first_day = midnight - timedelta(days=13)
        daily_counts = [
            func.count().filter(
                User.created_at >= first_day + timedelta(days=i),
                User.created_at < first_day + timedelta(days=i + 1),
            ).label(f"day_{i}")
            for i in range(14)
        ]
        activity = []
        for name, timestamp in (
            ("photos", Photo.registered_at),
            ("matches", Match.matched_at),
            ("postcards", Postcard.sent_at),
        ):
            activity.append(select(
                func.count().label(name),
                func.count().filter(timestamp >= midnight).label(f"{name}_today"),
            ).select_from(timestamp.class_).cte(name + "_counts"))
        result = await self._session.execute(
            select(
                func.count().label("total"),
                func.count().filter(User.status == "ACTIVE").label("active"),
                func.count().filter(User.status == "RESTRICTED").label("restricted"),
                func.count().filter(User.status == "WITHDRAWN").label("withdrawn"),
                *daily_counts,
                *(select(column).scalar_subquery().label(column.name)
                  for counts in activity for column in counts.c),
            ).select_from(User)
        )
        stats = dict(result.mappings().one())
        stats["daily"] = [
            {"date": first_day.date() + timedelta(days=i), "count": stats.pop(f"day_{i}")}
            for i in range(14)
        ]
        return stats

    async def get_by_kakao_id(self, kakao_id: str) -> User | None:
        result = await self._session.execute(select(User).where(User.kakao_id == kakao_id))
        return result.scalar_one_or_none()

    async def create_from_kakao(self, kakao_id: str) -> User:
        user = User(kakao_id=kakao_id)
        self._session.add(user)
        try:
            await self._session.commit()
        except IntegrityError:
            await self._session.rollback()
            existing = await self.get_by_kakao_id(kakao_id)
            if existing is None:
                raise
            return existing
        await self._session.refresh(user)
        return user

    async def get_by_apple_id(self, apple_id: str) -> User | None:
        result = await self._session.execute(select(User).where(User.apple_id == apple_id))
        return result.scalar_one_or_none()

    async def create_from_apple(self, apple_id: str) -> User:
        user = User(apple_id=apple_id)
        self._session.add(user)
        try:
            await self._session.commit()
        except IntegrityError:
            await self._session.rollback()
            existing = await self.get_by_apple_id(apple_id)
            if existing is None:
                raise
            return existing
        await self._session.refresh(user)
        return user

    async def get_by_id(self, user_id: UUID) -> User | None:
        result = await self._session.execute(select(User).where(User.id == user_id))
        return result.scalar_one_or_none()

    async def complete_onboarding(
        self,
        user_id: UUID,
        *,
        nickname: str,
        bio: str | None,
        marketing_agreed: bool,
        service_terms_version: str,
        privacy_policy_version: str,
    ) -> User:
        user = await self.get_by_id(user_id)
        if user is None or user.status == "WITHDRAWN":
            raise ApiError(404, "USER_NOT_FOUND", "사용자를 찾을 수 없습니다.")
        if not user.onboarding_required:
            raise ApiError(409, "ONBOARDING_ALREADY_COMPLETED", "이미 온보딩을 완료했습니다.")
        user.nickname = nickname
        user.bio = bio
        user.marketing_agreed = marketing_agreed
        terms = (
            ("SERVICE", service_terms_version, True),
            ("PRIVACY", privacy_policy_version, True),
            ("AGE_14", "1", True),
            ("MARKETING", "1", marketing_agreed),
        )
        self._session.add_all(
            UserTerm(user_id=user_id, term_type=kind, term_version=version, agreed=agreed)
            for kind, version, agreed in terms
        )
        await self._commit_profile_change()
        await self._session.refresh(user)
        return user

    async def update_profile(
        self, user_id: UUID, *, nickname: str | None, bio: str | None, update_bio: bool
    ) -> User:
        user = await self.get_by_id(user_id)
        if user is None or user.status == "WITHDRAWN":
            raise ApiError(404, "USER_NOT_FOUND", "사용자를 찾을 수 없습니다.")
        if user.onboarding_required:
            raise ApiError(409, "ONBOARDING_REQUIRED", "온보딩을 먼저 완료해주세요.")
        if nickname is not None:
            user.nickname = nickname
        if update_bio:
            user.bio = bio
        await self._commit_profile_change()
        await self._session.refresh(user)
        return user

    async def withdraw(self, user_id: UUID) -> None:
        user = await self._session.get(User, user_id, with_for_update=True)
        if user is None:
            raise ApiError(404, "USER_NOT_FOUND", "사용자를 찾을 수 없습니다.")
        if user.status == "WITHDRAWN":
            return
        now = datetime.now(UTC)
        user.status = "WITHDRAWN"
        user.nickname = None
        user.bio = None
        user.profile_image_key = None
        user.marketing_agreed = False
        user.withdrawn_at = now
        await self._session.execute(
            update(Photo).where(Photo.user_id == user_id, Photo.status != "DELETED")
            .values(
                status="DELETED", deleted_at=now, purge_available_at=now,
                latitude_cell=None, longitude_cell=None, ai_title=None, ai_title_translations=None,
                checksum=None,
                search_candidate_count=None, rejection_code=None, rejection_message=None,
            )
        )
        await self._session.execute(
            update(Postcard).where(Postcard.sender_id == user_id)
            .values(content="삭제된 엽서", sender_deleted_at=now, receiver_deleted_at=now)
        )
        await self._session.execute(
            update(Postcard).where(Postcard.receiver_id == user_id)
            .values(receiver_deleted_at=now)
        )
        await self._session.execute(delete(DeviceToken).where(DeviceToken.user_id == user_id))
        await self._session.execute(
            delete(NotificationSetting).where(NotificationSetting.user_id == user_id)
        )
        await self._session.execute(delete(Notification).where(Notification.user_id == user_id))
        await self._session.commit()

    async def get_stats(self, user_id: UUID) -> tuple[int, int, int]:
        photo_count = int(
            (
                await self._session.execute(
                    select(func.count(Photo.id)).where(
                        Photo.user_id == user_id, Photo.status != "DELETED"
                    )
                )
            ).scalar_one()
        )
        match_count = int(
            (
                await self._session.execute(
                    select(func.count(MatchParticipant.match_id)).where(
                        MatchParticipant.user_id == user_id,
                        MatchParticipant.hidden_at.is_(None),
                    )
                )
            ).scalar_one()
        )
        received_postcard_count = await PostcardRepository(self._session).count(
            user_id, mailbox="received"
        )
        return photo_count, match_count, received_postcard_count

    async def _commit_profile_change(self) -> None:
        try:
            await self._session.commit()
        except IntegrityError as exc:
            await self._session.rollback()
            raise ApiError(409, "NICKNAME_CONFLICT", "이미 사용 중인 닉네임입니다.") from exc


@dataclass(frozen=True)
class MatchCardRow:
    match_id: UUID
    my_photo_id: UUID
    my_image_url: str
    partner_image_url: str
    ai_title: str | None
    matched_at: datetime
    distance_km: int | None = None
    viewed_at: datetime | None = None
    ai_title_translations: dict[str, str] | None = None


@dataclass(frozen=True)
class MomentRow:
    photo_id: UUID
    image_url: str
    ai_title: str | None
    status: str
    registered_at: datetime
    search_expires_at: datetime | None
    match_id: UUID | None
    matched_at: datetime | None
    hidden: bool
    postcard_permission: str | None
    search_candidate_count: int | None = None
    ai_title_translations: dict[str, str] | None = None


@dataclass(frozen=True)
class MomentCounts:
    searching: int
    matched: int
    expired: int
    hidden: int


@dataclass(frozen=True)
class MatchDetailRow:
    match_id: UUID
    my_photo_id: UUID
    my_image_url: str
    my_registered_at: datetime
    my_deleted: bool
    partner_photo_id: UUID
    partner_image_url: str
    partner_registered_at: datetime
    partner_deleted: bool
    partner_id: UUID
    partner_nickname: str
    explanation: str
    matched_at: datetime
    hidden: bool
    postcard_permission: str
    similarity_scores: dict[str, float] | None = None
    distance_km: int | None = None
    explanation_translations: dict[str, str] | None = None
    partner_language: str | None = None


def resolve_postcard_permission(
    *,
    blocked: bool,
    user_is_first_sender: bool,
    last_sender_id: UUID | None,
    user_id: UUID,
) -> str:
    if blocked:
        return "BLOCKED"
    if last_sender_id is None:
        if user_is_first_sender:
            return "CAN_SEND"
        return "WAITING_FOR_FIRST"
    if last_sender_id == user_id:
        return "WAITING_FOR_REPLY"
    return "CAN_SEND"


class ReportRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def create(
        self,
        *,
        reporter_id: UUID,
        target_type: str,
        target_id: UUID,
        reason_code: str,
        detail: str | None,
    ) -> Report:
        if target_type == "USER":
            if target_id == reporter_id:
                raise ApiError(422, "CANNOT_REPORT_SELF", "본인은 신고할 수 없습니다.")
            exists_target = (
                await self._session.execute(
                    select(User.id).where(User.id == target_id, User.status != "WITHDRAWN")
                )
            ).scalar_one_or_none()
        elif target_type == "PHOTO":
            exists_target = (
                await self._session.execute(
                    select(Photo.id).where(Photo.id == target_id, Photo.deleted_at.is_(None))
                )
            ).scalar_one_or_none()
        else:
            exists_target = (
                await self._session.execute(
                    update(Postcard)
                    .where(
                        Postcard.id == target_id,
                        Postcard.receiver_id == reporter_id,
                        Postcard.receiver_deleted_at.is_(None),
                    )
                    .values(receiver_hidden_at=func.coalesce(Postcard.receiver_hidden_at, func.now()))
                    .returning(Postcard.id)
                )
            ).scalar_one_or_none()
        if exists_target is None:
            raise ApiError(404, "REPORT_TARGET_NOT_FOUND", "신고 대상을 찾을 수 없습니다.")

        report = Report(
            reporter_id=reporter_id,
            target_type=target_type,
            target_id=target_id,
            reason_code=reason_code,
            detail=detail,
            status="PENDING",
        )
        self._session.add(report)
        if target_type == "USER":
            already_blocked = await self._session.get(Block, (reporter_id, target_id))
            if already_blocked is None:
                self._session.add(Block(blocker_id=reporter_id, blocked_id=target_id))
        elif target_type == "PHOTO":
            target_participant = aliased(MatchParticipant)
            participant = (
                (
                    await self._session.execute(
                        select(MatchParticipant)
                        .join(
                            target_participant,
                            target_participant.match_id == MatchParticipant.match_id,
                        )
                        .where(
                            MatchParticipant.user_id == reporter_id,
                            target_participant.photo_id == target_id,
                        )
                    )
                )
                .scalars()
                .first()
            )
            if participant is not None:
                participant.hidden_at = datetime.now(UTC)

        try:
            if target_type == "USER":
                await _hide_postcards_between(self._session, reporter_id, target_id)
            await self._session.commit()
        except IntegrityError as exc:
            await self._session.rollback()
            raise ApiError(409, "REPORT_ALREADY_EXISTS", "이미 접수한 신고입니다.") from exc
        await self._session.refresh(report)
        return report


    async def list(
        self, reporter_id: UUID | None, *, size: int,
        cursor: tuple[datetime, UUID] | None, status: str | None = None,
    ) -> list[Report]:
        query = (
            select(Report)
            .order_by(Report.created_at.desc(), Report.id.desc())
            .limit(size + 1)
        )
        if reporter_id is not None:
            query = query.where(Report.reporter_id == reporter_id)
        if status is not None:
            query = query.where(Report.status == status)
        if cursor:
            created_at, report_id = cursor
            query = query.where(
                (Report.created_at < created_at)
                | ((Report.created_at == created_at) & (Report.id < report_id))
            )
        return list((await self._session.scalars(query)).all())

    async def get(self, reporter_id: UUID, report_id: UUID) -> Report | None:
        return await self._session.scalar(
            select(Report).where(Report.id == report_id, Report.reporter_id == reporter_id)
        )

    async def audit(self, operator_id: str, action: str, report_id: UUID | None = None) -> None:
        self._session.add(ModerationAuditEvent(
            operator_id=operator_id, action=action, report_id=report_id,
        ))
        await self._session.commit()

    async def moderation_target(self, report_id: UUID, *, lock: bool = False):
        report = await self._session.get(Report, report_id, with_for_update=lock)
        if report is None:
            raise ApiError(404, "REPORT_NOT_FOUND", "신고를 찾을 수 없습니다.")
        target_type = {"PHOTO": Photo, "POSTCARD": Postcard, "USER": User}[report.target_type]
        target = await self._session.get(target_type, report.target_id, with_for_update=lock)
        return report, target

    async def enforce(self, report_id: UUID, operator_id: str, action: str) -> UUID | None:
        report, target = await self.moderation_target(report_id, lock=True)
        if target is None:
            raise ApiError(404, "REPORT_TARGET_NOT_FOUND", "신고 대상을 찾을 수 없습니다.")
        if report.status not in {"REVIEWING", "RESOLVED"}:
            raise ApiError(409, "REPORT_NOT_IN_REVIEW", "검토 중이거나 조치 완료한 신고에서만 제재할 수 있습니다.")
        now = datetime.now(UTC)
        restricted_user_id = None
        if action == "RESTRICT_USER":
            if isinstance(target, User):
                user = target
            else:
                owner_id = target.user_id if isinstance(target, Photo) else target.sender_id
                user = await self._session.get(User, owner_id, with_for_update=True)
            if user is None or user.status == "WITHDRAWN":
                raise ApiError(409, "ACCOUNT_WITHDRAWN", "탈퇴한 계정에는 제재를 적용할 수 없습니다.")
            user.status = "RESTRICTED"
            restricted_user_id = user.id
        elif isinstance(target, Photo):
            target.status = "DELETED"
            target.deleted_at = target.deleted_at or now
            target.latitude_cell = target.longitude_cell = None
        elif isinstance(target, Postcard):
            target.sender_deleted_at = target.sender_deleted_at or now
            target.receiver_deleted_at = target.receiver_deleted_at or now
        else:
            raise ApiError(422, "CONTENT_REQUIRED", "사진 또는 엽서 신고에만 콘텐츠를 제한할 수 있습니다.")
        await self.audit(operator_id, action, report_id)
        return restricted_user_id

    async def update_status(self, report_id: UUID, status: str, operator_id: str) -> None:
        report = await self._session.get(Report, report_id, with_for_update=True)
        if report is None:
            raise ApiError(404, "REPORT_NOT_FOUND", "신고를 찾을 수 없습니다.")
        if report.status == status:
            return
        now = datetime.now(UTC)
        if report.status == "PENDING" and status == "REVIEWING":
            report.review_started_at = now
        elif report.status == "REVIEWING" and status in {"RESOLVED", "REJECTED"}:
            report.resolved_at = now
            self._session.add(Notification(
                user_id=report.reporter_id,
                type="REPORT_RESOLVED",
                title="신고 검토가 완료됐어요",
                message="신고 내역에서 처리 결과를 확인해 주세요.",
                target_type="REPORT",
                target_id=report.id,
            ))
        else:
            raise ApiError(409, "INVALID_REPORT_TRANSITION", "신고를 현재 상태에서 변경할 수 없습니다.")
        report.status = status
        await self.audit(operator_id, f"STATUS_{status}", report.id)

    async def count(self, reporter_id: UUID) -> int:
        return (await self._session.execute(
            select(func.count(Report.id)).where(Report.reporter_id == reporter_id)
        )).scalar_one()


@dataclass(frozen=True)
class BlockedUserRow:
    user_id: UUID
    nickname: str
    profile_image_url: str | None
    blocked_at: datetime


class SafetyRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def list_blocks(
        self,
        blocker_id: UUID,
        *,
        size: int,
        cursor: tuple[datetime, UUID] | None,
    ) -> list[BlockedUserRow]:
        query = (
            select(Block.blocked_id, User.nickname, Block.created_at)
            .join(User, User.id == Block.blocked_id)
            .where(Block.blocker_id == blocker_id, User.status != "WITHDRAWN")
            .order_by(Block.created_at.desc(), Block.blocked_id.desc())
            .limit(size + 1)
        )
        if cursor:
            blocked_at, user_id = cursor
            query = query.where(
                (Block.created_at < blocked_at)
                | ((Block.created_at == blocked_at) & (Block.blocked_id < user_id))
            )
        rows = (await self._session.execute(query)).all()
        return [BlockedUserRow(row[0], row[1] or "알 수 없는 사용자", None, row[2]) for row in rows]

    async def count_blocks(self, blocker_id: UUID) -> int:
        return (await self._session.execute(
            select(func.count(Block.blocked_id))
            .join(User, User.id == Block.blocked_id)
            .where(Block.blocker_id == blocker_id, User.status != "WITHDRAWN")
        )).scalar_one()

    async def block(self, blocker_id: UUID, blocked_id: UUID) -> None:
        if blocker_id == blocked_id:
            raise ApiError(409, "CANNOT_BLOCK_SELF", "본인은 차단할 수 없습니다.")
        target = (
            await self._session.execute(
                select(User.id).where(User.id == blocked_id, User.status != "WITHDRAWN")
            )
        ).scalar_one_or_none()
        if target is None:
            raise ApiError(404, "USER_NOT_FOUND", "사용자를 찾을 수 없습니다.")
        self._session.add(Block(blocker_id=blocker_id, blocked_id=blocked_id))
        try:
            await _hide_postcards_between(self._session, blocker_id, blocked_id)
            await self._session.commit()
        except IntegrityError as exc:
            await self._session.rollback()
            raise ApiError(409, "USER_ALREADY_BLOCKED", "이미 차단한 사용자입니다.") from exc

    async def unblock(self, blocker_id: UUID, blocked_id: UUID) -> None:
        removed = await self._session.execute(
            delete(Block).where(Block.blocker_id == blocker_id, Block.blocked_id == blocked_id)
            .returning(Block.blocker_id)
        )
        if removed.scalar_one_or_none() is not None:
            await _hide_postcards_between(self._session, blocker_id, blocked_id)
        await self._session.commit()


class NotificationRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def create(
        self,
        *,
        user_id: UUID,
        type: str,
        title: str,
        message: str,
        target_type: str | None,
        target_id: UUID | None,
    ) -> Notification:
        notification = Notification(
            user_id=user_id,
            type=type,
            title=title,
            message=message,
            target_type=target_type,
            target_id=target_id,
        )
        self._session.add(notification)
        await self._session.commit()
        await self._session.refresh(notification)
        return notification

    async def list(
        self,
        user_id: UUID,
        *,
        unread_only: bool,
        size: int,
        cursor: tuple[datetime, UUID] | None,
    ) -> tuple[list[tuple[Notification, str | None, str | None]], int]:
        filters = [Notification.user_id == user_id, Notification.deleted_at.is_(None)]
        if unread_only:
            filters.append(Notification.read_at.is_(None))
        partner = MatchParticipant.__table__.alias("partner")
        partner_photo = Photo.__table__.alias("partner_photo")
        query = (
            select(Notification, Photo.image_url, partner_photo.c.image_url)
            .outerjoin(
                Postcard,
                and_(
                    Notification.type == "POSTCARD_RECEIVED",
                    Notification.target_type == "POSTCARD",
                    Notification.target_id == Postcard.id,
                    Postcard.receiver_id == user_id,
                ),
            )
            .outerjoin(
                MatchParticipant,
                and_(
                    MatchParticipant.user_id == user_id,
                    or_(
                        and_(
                            Notification.type == "MATCHED",
                            Notification.target_type == "MATCH",
                            MatchParticipant.match_id == Notification.target_id,
                        ),
                        MatchParticipant.match_id == Postcard.match_id,
                    ),
                ),
            )
            .outerjoin(
                Photo,
                and_(
                    Photo.user_id == user_id,
                    Photo.deleted_at.is_(None),
                    Photo.status != "DELETED",
                    or_(
                        Photo.id == MatchParticipant.photo_id,
                        and_(
                            Notification.type.in_(("VALIDATION_PASSED", "SEARCH_EXPIRED")),
                            Notification.target_type == "PHOTO",
                            Photo.id == Notification.target_id,
                        ),
                    ),
                ),
            )
            .outerjoin(
                partner,
                and_(
                    partner.c.match_id == MatchParticipant.match_id,
                    partner.c.user_id != user_id,
                    or_(Postcard.id.is_(None), partner.c.user_id == Postcard.sender_id),
                ),
            )
            .outerjoin(
                partner_photo,
                and_(
                    partner_photo.c.id == partner.c.photo_id,
                    *_visible_match_filters(user_id, partner, partner_photo),
                ),
            )
            .where(*filters)
            .order_by(Notification.created_at.desc(), Notification.id.desc())
            .limit(size + 1)
        )
        if cursor:
            created_at, notification_id = cursor
            query = query.where(
                (Notification.created_at < created_at)
                | ((Notification.created_at == created_at) & (Notification.id < notification_id))
            )
        items = [(item, mine, partner) for item, mine, partner in await self._session.execute(query)]
        unread_count = int(
            (
                await self._session.execute(
                    select(func.count(Notification.id)).where(
                        Notification.user_id == user_id,
                        Notification.deleted_at.is_(None),
                        Notification.read_at.is_(None),
                    )
                )
            ).scalar_one()
        )
        return items, unread_count

    async def mark_read(self, user_id: UUID, notification_id: UUID) -> Notification:
        notification = (
            await self._session.execute(
                select(Notification).where(
                    Notification.id == notification_id,
                    Notification.user_id == user_id,
                    Notification.deleted_at.is_(None),
                )
            )
        ).scalar_one_or_none()
        if notification is None:
            raise ApiError(404, "NOTIFICATION_NOT_FOUND", "알림을 찾을 수 없습니다.")
        if notification.read_at is None:
            notification.read_at = datetime.now(UTC)
            await self._session.commit()
        return notification

    async def mark_all_read(self, user_id: UUID) -> None:
        await self._session.execute(
            update(Notification)
            .where(
                Notification.user_id == user_id,
                Notification.deleted_at.is_(None),
                Notification.read_at.is_(None),
            )
            .values(read_at=datetime.now(UTC))
        )
        await self._session.commit()

    async def delete(self, user_id: UUID, notification_id: UUID) -> None:
        result = await self._session.execute(
            update(Notification)
            .where(Notification.id == notification_id, Notification.user_id == user_id)
            .values(deleted_at=func.coalesce(Notification.deleted_at, datetime.now(UTC)))
            .returning(Notification.id)
        )
        if result.scalar_one_or_none() is None:
            raise ApiError(404, "NOTIFICATION_NOT_FOUND", "알림을 찾을 수 없습니다.")
        await self._session.commit()


@dataclass(frozen=True)
class PostcardRow:
    id: UUID
    match_id: UUID
    sender_id: UUID
    sender_nickname: str
    receiver_id: UUID
    receiver_nickname: str
    content: str
    read_at: datetime | None
    sent_at: datetime
    moment_thumbnail_url: str
    sender_locale: str | None = None
    source_language: str | None = None
    content_translations: dict[str, str] | None = None
    translation_job_status: str | None = None


def latest_device_locale(user_id):
    """그 사용자 기기 토큰 중 가장 최근에 쓴 것의 locale(스칼라 서브쿼리). 기기가 없으면 null."""
    return (
        select(DeviceToken.locale)
        .where(DeviceToken.user_id == user_id)
        .order_by(DeviceToken.last_used_at.desc(), DeviceToken.id.desc())
        .limit(1)
        .scalar_subquery()
    )


class PostcardRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    def _row_query(self, user_id: UUID):
        sender = aliased(User)
        receiver = aliased(User)
        viewer_participant = aliased(MatchParticipant)
        viewer_photo = aliased(Photo)
        return (
            select(
                Postcard.id,
                Postcard.match_id,
                Postcard.sender_id,
                sender.nickname,
                Postcard.receiver_id,
                receiver.nickname,
                Postcard.content,
                Postcard.read_at,
                Postcard.sent_at,
                viewer_photo.image_url,
                Postcard.sender_locale,
                Postcard.source_language,
                Postcard.content_translations,
                PostcardTranslationJob.status,
            )
            .join(sender, sender.id == Postcard.sender_id)
            .join(receiver, receiver.id == Postcard.receiver_id)
            .join(
                viewer_participant,
                and_(
                    viewer_participant.match_id == Postcard.match_id,
                    viewer_participant.user_id == user_id,
                ),
            )
            .join(viewer_photo, viewer_photo.id == viewer_participant.photo_id)
            .outerjoin(
                PostcardTranslationJob, PostcardTranslationJob.postcard_id == Postcard.id
            )
        )

    async def send(
        self,
        user_id: UUID,
        match_id: UUID,
        content: str,
        idempotency_key: UUID | None,
        *,
        sender_locale: str | None = None,
    ) -> PostcardRow:
        if idempotency_key is not None:
            existing_id = (
                await self._session.execute(
                    select(Postcard.id).where(
                        Postcard.sender_id == user_id,
                        Postcard.idempotency_key == idempotency_key,
                    )
                )
            ).scalar_one_or_none()
            if existing_id is not None:
                return await self.get(user_id, existing_id)
        validate_postcard_content(content)
        participants = list(
            (
                await self._session.execute(
                    select(MatchParticipant, Photo)
                    .join(Photo, Photo.id == MatchParticipant.photo_id)
                    .join(User, User.id == MatchParticipant.user_id)
                    .where(
                        MatchParticipant.match_id == match_id,
                        User.status == "ACTIVE",
                        Photo.deleted_at.is_(None),
                    )
                    .order_by(Photo.registered_at.asc(), Photo.id.asc())
                    .with_for_update()
                )
            ).all()
        )
        if len(participants) != 2 or user_id not in {row[0].user_id for row in participants}:
            raise ApiError(404, "MATCH_NOT_FOUND", "매칭을 찾을 수 없습니다.")
        first_id = participants[0][0].user_id
        receiver_id = next(row[0].user_id for row in participants if row[0].user_id != user_id)
        blocked = (
            await self._session.execute(
                select(Block.blocker_id).where(
                    or_(
                        and_(Block.blocker_id == user_id, Block.blocked_id == receiver_id),
                        and_(Block.blocker_id == receiver_id, Block.blocked_id == user_id),
                    )
                )
            )
        ).first()
        if blocked:
            raise ApiError(409, "USER_BLOCKED", "차단 관계에서는 엽서를 보낼 수 없습니다.")
        last_sender_id = (
            await self._session.execute(
                select(Postcard.sender_id)
                .where(Postcard.match_id == match_id)
                .order_by(Postcard.sent_at.desc(), Postcard.id.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        if last_sender_id is None:
            if user_id != first_id:
                raise ApiError(409, "POSTCARD_ORDER_NOT_ALLOWED", "첫 엽서를 기다리고 있습니다.")
        elif last_sender_id == user_id:
            raise ApiError(409, "POSTCARD_REPLY_NOT_RECEIVED", "상대의 답 엽서를 기다리고 있습니다.")
        postcard = Postcard(
            id=uuid4(),
            match_id=match_id,
            sender_id=user_id,
            receiver_id=receiver_id,
            content=content,
            idempotency_key=idempotency_key,
            sender_locale=sender_locale,
        )
        self._session.add(postcard)
        if sender_locale is not None:
            receiver_locale = (
                await self._session.execute(select(latest_device_locale(receiver_id)))
            ).scalar_one_or_none()
            if receiver_locale is not None and receiver_locale != sender_locale:
                # 받는 사람이 열기 전에 번역이 준비되도록 보낼 때 바로 작업을 만든다.
                self._session.add(
                    PostcardTranslationJob(
                        postcard_id=postcard.id, status="PENDING", attempt_count=0
                    )
                )
        template = TEMPLATES["POSTCARD_RECEIVED"]
        self._session.add(
            Notification(
                user_id=receiver_id,
                type="POSTCARD_RECEIVED",
                title=template.title,
                message=template.message,
                target_type=template.target_type,
                target_id=postcard.id,
            )
        )
        try:
            await self._session.commit()
        except IntegrityError as exc:
            await self._session.rollback()
            raise ApiError(409, "POSTCARD_ALREADY_SENT", "이미 엽서를 보냈습니다.") from exc
        return await self.get(user_id, postcard.id)

    @staticmethod
    def _mailbox_filters(user_id: UUID, mailbox: str, hidden: bool):
        if mailbox == "received":
            owner, deleted, hidden_at = (
                Postcard.receiver_id, Postcard.receiver_deleted_at, Postcard.receiver_hidden_at
            )
        else:
            owner, deleted, hidden_at = (
                Postcard.sender_id, Postcard.sender_deleted_at, Postcard.sender_hidden_at
            )
        visibility = hidden_at.is_not(None) if hidden else hidden_at.is_(None)
        return owner == user_id, deleted.is_(None), visibility, ~_postcard_blocked()

    async def count(
        self, user_id: UUID, *, mailbox: str, hidden: bool = False,
        month: date | None = None, match_id: UUID | None = None,
    ) -> int:
        query = select(func.count(Postcard.id)).where(*self._mailbox_filters(user_id, mailbox, hidden))
        if match_id is not None:
            query = query.where(Postcard.match_id == match_id)
        if month is not None:
            seoul = ZoneInfo("Asia/Seoul")
            next_month = (month.replace(day=28) + timedelta(days=4)).replace(day=1)
            query = query.where(
                Postcard.sent_at >= datetime.combine(month, time.min, seoul),
                Postcard.sent_at < datetime.combine(next_month, time.min, seoul),
            )
        return (await self._session.execute(query)).scalar_one()

    async def list(
        self,
        user_id: UUID,
        *,
        mailbox: str,
        size: int,
        cursor: tuple[datetime, UUID] | None,
        hidden: bool = False,
        match_id: UUID | None = None,
    ) -> list[PostcardRow]:
        query = (
            self._row_query(user_id)
            .where(*self._mailbox_filters(user_id, mailbox, hidden))
            .order_by(Postcard.sent_at.desc(), Postcard.id.desc())
            .limit(size + 1)
        )
        if match_id is not None:
            query = query.where(Postcard.match_id == match_id)
        if cursor:
            sent_at, postcard_id = cursor
            query = query.where(
                (Postcard.sent_at < sent_at)
                | ((Postcard.sent_at == sent_at) & (Postcard.id < postcard_id))
            )
        return [PostcardRow(*row) for row in (await self._session.execute(query)).all()]

    async def get(self, user_id: UUID, postcard_id: UUID) -> PostcardRow:
        row = (
            await self._session.execute(
                self._row_query(user_id).where(
                    Postcard.id == postcard_id,
                    ~_postcard_blocked(),
                    or_(
                        and_(Postcard.sender_id == user_id, Postcard.sender_deleted_at.is_(None)),
                        and_(
                            Postcard.receiver_id == user_id, Postcard.receiver_deleted_at.is_(None)
                        ),
                    ),
                )
            )
        ).first()
        if row is None:
            raise ApiError(404, "POSTCARD_NOT_FOUND", "엽서를 찾을 수 없습니다.")
        return PostcardRow(*row)

    async def ensure_translation_jobs(self, postcard_ids: Sequence[UUID]) -> None:
        """작업이 없는 엽서에만 번역 작업을 만든다. 이미 있으면(실패 포함) 그대로 둔다."""
        if not postcard_ids:
            return
        await self._session.execute(
            insert(PostcardTranslationJob)
            .values(
                [
                    {"id": uuid4(), "postcard_id": postcard_id, "status": "PENDING",
                     "attempt_count": 0}
                    for postcard_id in dict.fromkeys(postcard_ids)
                ]
            )
            .on_conflict_do_nothing(index_elements=[PostcardTranslationJob.postcard_id])
        )
        await self._session.commit()

    async def set_visibility(self, user_id: UUID, postcard_id: UUID, *, hidden: bool) -> None:
        postcard = await self._session.scalar(
            select(Postcard).where(Postcard.id == postcard_id, ~_postcard_blocked())
            .with_for_update()
        )
        if postcard is None:
            raise ApiError(404, "POSTCARD_NOT_FOUND", "엽서를 찾을 수 없습니다.")
        hidden_at = datetime.now(UTC) if hidden else None
        if postcard.sender_id == user_id and postcard.sender_deleted_at is None:
            postcard.sender_hidden_at = hidden_at
        elif postcard.receiver_id == user_id and postcard.receiver_deleted_at is None:
            postcard.receiver_hidden_at = hidden_at
        else:
            raise ApiError(404, "POSTCARD_NOT_FOUND", "엽서를 찾을 수 없습니다.")
        await self._session.commit()

    async def mark_read(self, user_id: UUID, postcard_id: UUID) -> PostcardRow:
        postcard = await self._session.scalar(
            select(Postcard).where(Postcard.id == postcard_id, ~_postcard_blocked())
            .with_for_update()
        )
        if postcard is None or postcard.receiver_id != user_id or postcard.receiver_deleted_at:
            raise ApiError(404, "POSTCARD_NOT_FOUND", "엽서를 찾을 수 없습니다.")
        if postcard.read_at is None:
            postcard.read_at = datetime.now(UTC)
            await self._session.commit()
        return await self.get(user_id, postcard_id)

    async def delete(self, user_id: UUID, postcard_id: UUID) -> None:
        postcard = await self._session.get(Postcard, postcard_id)
        if postcard is None:
            raise ApiError(404, "POSTCARD_NOT_FOUND", "엽서를 찾을 수 없습니다.")
        now = datetime.now(UTC)
        if postcard.sender_id == user_id and postcard.sender_deleted_at is None:
            postcard.sender_deleted_at = now
        elif postcard.receiver_id == user_id and postcard.receiver_deleted_at is None:
            postcard.receiver_deleted_at = now
        else:
            raise ApiError(404, "POSTCARD_NOT_FOUND", "엽서를 찾을 수 없습니다.")
        await self._session.commit()


class NotificationPreferenceRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def register_device(
        self, user_id: UUID, token: str, platform: str, *, locale: str = "ko"
    ) -> None:
        item = (
            await self._session.execute(select(DeviceToken).where(DeviceToken.token == token))
        ).scalar_one_or_none()
        if item is None:
            item = DeviceToken(user_id=user_id, token=token, platform=platform, locale=locale)
            self._session.add(item)
        else:
            item.user_id = user_id
            item.platform = platform
            item.locale = locale
            item.last_used_at = datetime.now(UTC)
        await self._session.commit()

    async def unregister_device(self, user_id: UUID, token: str) -> None:
        await self._session.execute(
            delete(DeviceToken).where(DeviceToken.user_id == user_id, DeviceToken.token == token)
        )
        await self._session.commit()

    async def get_settings(self, user_id: UUID) -> NotificationSetting:
        settings = await self._session.get(NotificationSetting, user_id)
        if settings is None:
            await self._session.execute(
                insert(NotificationSetting).values(user_id=user_id)
                .on_conflict_do_nothing(index_elements=[NotificationSetting.user_id])
            )
            await self._session.commit()
            settings = await self._session.get_one(NotificationSetting, user_id)
        return settings

    async def update_settings(self, user_id: UUID, values: dict[str, bool | str | None]) -> NotificationSetting:
        await self.get_settings(user_id)
        settings = await self._session.get_one(
            NotificationSetting, user_id, with_for_update=True, populate_existing=True,
        )
        if "quiet_start" in values or "quiet_end" in values:
            start = values.get("quiet_start", settings.quiet_start)
            end = values.get("quiet_end", settings.quiet_end)
            if (start is None) != (end is None) or (start is not None and start == end):
                raise ApiError(422, "INVALID_QUIET_HOURS", "서로 다른 시작·종료 시각을 모두 지정해주세요.")
        for name, value in values.items():
            setattr(settings, name, value)
        await self._session.commit()
        return settings


class HomeRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def expire_stale_validations(self, user_id: UUID) -> None:
        # Recover even when the validation worker is unavailable. Conditional updates
        # preserve results committed by a worker before this statement obtains its lock.
        result = await self._session.execute(
            update(Photo)
            .where(
                Photo.user_id == user_id,
                Photo.status == "VALIDATING",
                Photo.registered_at <= datetime.now(UTC) - timedelta(minutes=15),
            )
            .values(
                status="REJECTED",
                latitude_cell=None,
                longitude_cell=None,
                rejection_code="VALIDATION_TIMEOUT",
                rejection_message="사진 확인이 지연됐습니다. 다시 등록해주세요.",
            )
        )
        if result.rowcount:
            await self._session.commit()

    async def get_today_photo(self, user_id: UUID, today: date) -> Photo | None:
        await self.expire_stale_validations(user_id)
        result = await self._session.execute(
            select(Photo)
            .where(Photo.user_id == user_id, Photo.registered_date == today)
            .where(Photo.status != "DELETED")
            .order_by(Photo.registered_at.desc(), Photo.id.desc())
            .limit(1)
        )
        return result.scalar_one_or_none()

    async def get_photo(self, photo_id: UUID) -> Photo | None:
        return await self._session.get(Photo, photo_id)

    async def create_photo(
        self,
        *,
        photo_id: UUID,
        user_id: UUID,
        image_url: str,
        storage_key: str,
        checksum: str,
        registered_date: date,
        mock_passed: bool = False,
        latitude_cell: int | None = None,
        longitude_cell: int | None = None,
        image_variants: dict[str, dict] | None = None,
    ) -> Photo:
        await self.expire_stale_validations(user_id)
        user = await self._session.get(User, user_id, with_for_update=True)
        if user is None or user.status != "ACTIVE":
            raise ApiError(
                403, "ACCOUNT_NOT_ACTIVE", "활성 상태의 사용자만 사진을 등록할 수 있습니다."
            )
        if user.onboarding_required:
            raise ApiError(409, "ONBOARDING_REQUIRED", "온보딩을 먼저 완료해주세요.")

        active_photo = (
            await self._session.execute(
                select(Photo.id).where(
                    Photo.user_id == user_id,
                    Photo.registered_date == registered_date,
                    Photo.status.in_({"VALIDATING", "SEARCHING", "MATCHED", "EXPIRED"}),
                )
            )
        ).scalar_one_or_none()
        if active_photo is not None:
            raise ApiError(409, "TODAY_PHOTO_ALREADY_EXISTS", "오늘 등록한 사진이 이미 있습니다.")
        # The historical row retains its image, but must release the unique
        # checksum so a failed or cancelled upload can be submitted again.
        await self._session.execute(
            update(Photo)
            .where(
                Photo.user_id == user_id,
                Photo.checksum == checksum,
                Photo.status.in_({"REJECTED", "DELETED"}),
            )
            .values(checksum=None)
        )
        duplicate = (
            await self._session.execute(
                select(Photo.id).where(
                    Photo.user_id == user_id,
                    Photo.checksum == checksum,
                    Photo.status.not_in({"REJECTED", "DELETED"}),
                )
            )
        ).scalar_one_or_none()
        if duplicate is not None:
            raise ApiError(409, "DUPLICATE_PHOTO", "이미 등록한 사진입니다.")

        now = datetime.now(UTC)
        photo = Photo(
            id=photo_id,
            user_id=user_id,
            image_url=image_url,
            storage_key=storage_key,
            checksum=checksum,
            status="SEARCHING" if mock_passed else "VALIDATING",
            registered_date=registered_date,
            registered_at=now,
            latitude_cell=latitude_cell,
            longitude_cell=longitude_cell,
            search_expires_at=now + timedelta(days=7) if mock_passed else None,
            image_variants=image_variants,
        )
        self._session.add(photo)
        if mock_passed:
            # Commit photo and mock validation together, with no worker/HTTP polling.
            self._session.add(PhotoValidation(
                photo_id=photo_id, status="PASSED", model_name="dalm-mock-validator",
                model_version="1", processing_time_ms=0, attempt_count=1,
                completed_at=now,
            ))
            self._session.add(PhotoEmbeddingJob(photo_id=photo_id, status="PENDING"))
            template = TEMPLATES["VALIDATION_PASSED"]
            self._session.add(Notification(
                user_id=user_id, type="VALIDATION_PASSED", title=template.title,
                message=template.message, target_type=template.target_type, target_id=photo_id,
            ))
        else:
            self._session.add(PhotoValidation(photo_id=photo_id, status="PENDING"))
        try:
            await self._session.commit()
        except IntegrityError as exc:
            await self._session.rollback()
            raise ApiError(
                409, "PHOTO_CONFLICT", "사진을 등록할 수 없습니다. 다시 확인해주세요."
            ) from exc
        await self._session.refresh(photo)
        return photo

    async def can_access_photo(self, user_id: UUID, photo_id: UUID) -> bool:
        owned = (
            await self._session.execute(
                select(Photo.id).where(
                    Photo.id == photo_id,
                    Photo.user_id == user_id,
                    Photo.deleted_at.is_(None),
                )
            )
        ).scalar_one_or_none()
        if owned is not None:
            return True
        viewer = MatchParticipant
        partner = MatchParticipant.__table__.alias("partner")
        partner_photo = Photo.__table__.alias("partner_photo")
        shared_match = (
            await self._session.execute(
                select(viewer.match_id)
                .join(Photo, Photo.id == viewer.photo_id)
                .join(
                    partner,
                    and_(partner.c.match_id == viewer.match_id, partner.c.user_id != user_id),
                )
                .join(partner_photo, partner_photo.c.id == partner.c.photo_id)
                .where(
                    viewer.user_id == user_id,
                    partner.c.photo_id == photo_id,
                    *_visible_match_filters(user_id, partner, partner_photo),
                )
                .limit(1)
            )
        ).scalar_one_or_none()
        return shared_match is not None

    async def delete_photo(self, user_id: UUID, photo_id: UUID) -> None:
        photo = (
            await self._session.execute(
                select(Photo).where(Photo.id == photo_id).with_for_update()
            )
        ).scalar_one_or_none()
        if photo is None or photo.status == "DELETED":
            raise ApiError(404, "PHOTO_NOT_FOUND", "사진을 찾을 수 없습니다.")
        if photo.user_id != user_id:
            raise ApiError(403, "PHOTO_NOT_OWNED", "본인의 사진만 삭제할 수 있습니다.")
        if photo.status not in {"VALIDATING", "REJECTED", "SEARCHING", "EXPIRED"}:
            code = (
                "PHOTO_ALREADY_MATCHED" if photo.status == "MATCHED" else "PHOTO_DELETE_NOT_ALLOWED"
            )
            raise ApiError(409, code, "현재 상태에서는 사진을 삭제할 수 없습니다.")
        photo.status = "DELETED"
        photo.latitude_cell = photo.longitude_cell = None
        photo.deleted_at = datetime.now(UTC)
        photo.purge_available_at = photo.deleted_at
        photo.ai_title = None
        photo.ai_title_translations = None
        photo.checksum = None
        photo.search_candidate_count = None
        photo.rejection_code = None
        photo.rejection_message = None
        await self._session.commit()

    async def get_match_card_for_photo(self, user_id: UUID, photo_id: UUID) -> MatchCardRow | None:
        mine = MatchParticipant
        partner = MatchParticipant.__table__.alias("partner")
        partner_photo = Photo.__table__.alias("partner_photo")
        result = await self._session.execute(
            select(
                Match.id,
                Photo.id,
                Photo.image_url,
                partner_photo.c.image_url,
                Match.explanation,
                Match.matched_at,
                Photo.latitude_cell,
                Photo.longitude_cell,
                partner_photo.c.latitude_cell,
                partner_photo.c.longitude_cell,
                mine.viewed_at,
                Match.explanation_translations,
            )
            .join(mine, mine.match_id == Match.id)
            .join(Photo, Photo.id == mine.photo_id)
            .join(
                partner,
                (partner.c.match_id == Match.id) & (partner.c.user_id != user_id),
            )
            .join(partner_photo, partner_photo.c.id == partner.c.photo_id)
            .where(
                mine.user_id == user_id,
                mine.photo_id == photo_id,
                *_visible_match_filters(user_id, partner, partner_photo),
            )
        )
        row = result.one_or_none()
        if row is None:
            return None
        return MatchCardRow(
            *row[:6], distance_km=approximate_distance_km(*row[6:10]), viewed_at=row[10],
            ai_title_translations=row[11],
        )

    async def list_searching_photos(
        self,
        user_id: UUID,
        *,
        today: date,
        exclude_today: bool,
        size: int,
        cursor: tuple[datetime, UUID] | None,
    ) -> list[Photo]:
        query = (
            select(Photo)
            .where(
                Photo.user_id == user_id,
                Photo.status == "SEARCHING",
                Photo.deleted_at.is_(None),
            )
            .order_by(Photo.registered_at.desc(), Photo.id.desc())
            .limit(size + 1)
        )
        if exclude_today:
            query = query.where(Photo.registered_date != today)
        if cursor:
            registered_at, photo_id = cursor
            query = query.where(
                (Photo.registered_at < registered_at)
                | ((Photo.registered_at == registered_at) & (Photo.id < photo_id))
            )
        result = await self._session.execute(query)
        return list(result.scalars().all())

    @staticmethod
    def _filter_moment_month(query, month: date | None):
        if month is None:
            return query
        month_end = month.replace(day=monthrange(month.year, month.month)[1])
        return query.where(Photo.registered_date.between(month, month_end))

    async def list_monthly_photo_features(
        self, user_id: UUID, month: date
    ) -> list[tuple[datetime, dict[str, list[str]] | None]]:
        query = (
            select(Photo.registered_at, PhotoEmbedding.labels)
            .outerjoin(PhotoEmbedding, PhotoEmbedding.photo_id == Photo.id)
            .where(
                Photo.user_id == user_id,
                Photo.deleted_at.is_(None),
                Photo.status.in_(("SEARCHING", "MATCHED", "EXPIRED")),
            )
        )
        rows = (await self._session.execute(self._filter_moment_month(query, month))).all()
        return [(registered_at, labels) for registered_at, labels in rows]

    async def count_monthly_received_postcards(self, user_id: UUID, month: date) -> int:
        return await PostcardRepository(self._session).count(user_id, mailbox="received", month=month)

    async def list_moments(
        self,
        user_id: UUID,
        *,
        status: str,
        today: date,
        exclude_today: bool,
        month: date | None = None,
        size: int,
        cursor: tuple[datetime, UUID] | None,
    ) -> list[MomentRow]:
        participant = aliased(MatchParticipant)
        partner = aliased(MatchParticipant)
        partner_photo = aliased(Photo)
        match = aliased(Match)
        query = (
            select(
                Photo.id,
                Photo.image_url,
                Photo.ai_title,
                Photo.status,
                Photo.registered_at,
                Photo.search_expires_at,
                participant.match_id,
                match.matched_at,
                participant.hidden_at,
                partner_photo.registered_at,
                partner_photo.id,
                exists(
                    select(Block.blocker_id).where(
                        or_(
                            and_(Block.blocker_id == user_id, Block.blocked_id == partner.user_id),
                            and_(Block.blocker_id == partner.user_id, Block.blocked_id == user_id),
                        )
                    )
                ),
                select(Postcard.sender_id)
                .where(Postcard.match_id == participant.match_id)
                .order_by(Postcard.sent_at.desc(), Postcard.id.desc())
                .limit(1)
                .scalar_subquery(),
                Photo.search_candidate_count,
                Photo.ai_title_translations,
            )
            .outerjoin(
                participant,
                and_(participant.photo_id == Photo.id, participant.user_id == user_id),
            )
            .outerjoin(
                partner,
                and_(
                    partner.match_id == participant.match_id,
                    partner.user_id != user_id,
                ),
            )
            .outerjoin(partner_photo, partner_photo.id == partner.photo_id)
            .outerjoin(match, match.id == participant.match_id)
            .where(Photo.user_id == user_id, Photo.deleted_at.is_(None))
            .order_by(Photo.registered_at.desc(), Photo.id.desc())
            .limit(size + 1)
        )
        query = self._filter_moment_list(
            query, participant, status=status, today=today, exclude_today=exclude_today, month=month,
        )
        if cursor:
            registered_at, photo_id = cursor
            query = query.where(
                (Photo.registered_at < registered_at)
                | ((Photo.registered_at == registered_at) & (Photo.id < photo_id))
            )
        rows = (await self._session.execute(query)).all()
        return [
            MomentRow(
                photo_id=row[0],
                image_url=row[1],
                ai_title=row[2],
                status=row[3],
                registered_at=row[4],
                search_expires_at=row[5],
                match_id=row[6],
                matched_at=row[7],
                hidden=row[8] is not None,
                search_candidate_count=row[13],
                ai_title_translations=row[14],
                postcard_permission=(
                    resolve_postcard_permission(
                        blocked=bool(row[11]),
                        user_is_first_sender=(row[4], row[0]) <= (row[9], row[10]),
                        last_sender_id=row[12],
                        user_id=user_id,
                    )
                    if row[3] == "MATCHED" and row[6] is not None
                    else None
                ),
            )
            for row in rows
        ]

    def _filter_moment_list(self, query, participant, *, status, today, exclude_today, month):
        if status == "HIDDEN":
            query = query.where(participant.hidden_at.is_not(None))
        elif status != "ALL":
            query = query.where(Photo.status == status, participant.hidden_at.is_(None))
        else:
            query = query.where(participant.hidden_at.is_(None))
        query = self._filter_moment_month(query, month)
        if exclude_today:
            query = query.where(Photo.registered_date != today)
        return query

    async def count_moment_list(
        self, user_id: UUID, *, status: str, today: date, exclude_today: bool, month: date | None,
    ) -> int:
        participant = aliased(MatchParticipant)
        query = (
            select(func.count()).select_from(Photo)
            .outerjoin(
                participant,
                and_(participant.photo_id == Photo.id, participant.user_id == user_id),
            )
            .where(Photo.user_id == user_id, Photo.deleted_at.is_(None))
        )
        return (await self._session.execute(self._filter_moment_list(
            query, participant, status=status, today=today, exclude_today=exclude_today, month=month,
        ))).scalar_one()

    async def count_moments(
        self,
        user_id: UUID,
        *,
        today: date,
        exclude_today: bool,
        month: date | None = None,
    ) -> MomentCounts:
        participant = aliased(MatchParticipant)
        visible = participant.hidden_at.is_(None)
        query = (
            select(
                func.count().filter(Photo.status == "SEARCHING", visible),
                func.count().filter(Photo.status == "MATCHED", visible),
                func.count().filter(Photo.status == "EXPIRED", visible),
                func.count().filter(participant.hidden_at.is_not(None)),
            )
            .select_from(Photo)
            .outerjoin(
                participant,
                and_(participant.photo_id == Photo.id, participant.user_id == user_id),
            )
            .where(
                Photo.user_id == user_id,
                Photo.deleted_at.is_(None),
            )
        )
        query = self._filter_moment_month(query, month)
        if exclude_today:
            query = query.where(Photo.registered_date != today)
        row = (await self._session.execute(query)).one()
        return MomentCounts(searching=row[0], matched=row[1], expired=row[2], hidden=row[3])

    async def get_match_detail(self, user_id: UUID, match_id: UUID) -> MatchDetailRow | None:
        mine = aliased(MatchParticipant)
        partner = aliased(MatchParticipant)
        my_photo = aliased(Photo)
        partner_photo = aliased(Photo)
        partner_user = aliased(User)
        row = (
            await self._session.execute(
                select(
                    Match.id,
                    my_photo.id,
                    my_photo.image_url,
                    my_photo.registered_at,
                    my_photo.deleted_at,
                    partner_photo.id,
                    partner_photo.image_url,
                    partner_photo.registered_at,
                    partner_photo.deleted_at,
                    partner_user.id,
                    partner_user.nickname,
                    Match.explanation,
                    Match.matched_at,
                    mine.hidden_at,
                    exists(
                        select(Block.blocker_id).where(
                            or_(
                                and_(
                                    Block.blocker_id == user_id, Block.blocked_id == partner.user_id
                                ),
                                and_(
                                    Block.blocker_id == partner.user_id, Block.blocked_id == user_id
                                ),
                            )
                        )
                    ),
                    select(Postcard.sender_id)
                    .where(Postcard.match_id == Match.id)
                    .order_by(Postcard.sent_at.desc(), Postcard.id.desc())
                    .limit(1)
                    .scalar_subquery(),
                    Match.similarity_scores,
                    my_photo.latitude_cell,
                    my_photo.longitude_cell,
                    partner_photo.latitude_cell,
                    partner_photo.longitude_cell,
                    Match.explanation_translations,
                    latest_device_locale(partner.user_id),
                )
                .join(mine, and_(mine.match_id == Match.id, mine.user_id == user_id))
                .join(partner, and_(partner.match_id == Match.id, partner.user_id != user_id))
                .join(my_photo, my_photo.id == mine.photo_id)
                .join(partner_photo, partner_photo.id == partner.photo_id)
                .join(partner_user, partner_user.id == partner.user_id)
                .where(Match.id == match_id)
            )
        ).one_or_none()
        if row is None:
            return None
        return MatchDetailRow(
            match_id=row[0],
            my_photo_id=row[1],
            my_image_url=row[2],
            my_registered_at=row[3],
            my_deleted=row[4] is not None,
            partner_photo_id=row[5],
            partner_image_url=row[6],
            partner_registered_at=row[7],
            partner_deleted=row[8] is not None,
            partner_id=row[9],
            partner_nickname=row[10] or "알 수 없는 사용자",
            explanation=row[11],
            matched_at=row[12],
            hidden=row[13] is not None,
            similarity_scores=row[16],
            explanation_translations=row[21],
            partner_language=row[22],
            distance_km=approximate_distance_km(*row[17:21]) if row[4] is None and row[8] is None and not row[14] else None,
            postcard_permission=resolve_postcard_permission(
                blocked=bool(row[14]),
                user_is_first_sender=(row[3], row[1]) <= (row[7], row[5]),
                last_sender_id=row[15],
                user_id=user_id,
            ),
        )

    async def set_match_rating(self, user_id: UUID, match_id: UUID, rating: str) -> bool:
        result = await self._session.execute(
            update(MatchParticipant)
            .where(
                MatchParticipant.match_id == match_id,
                MatchParticipant.user_id == user_id,
            )
            .values(rating=rating)
            .returning(MatchParticipant.match_id)
        )
        if result.scalar_one_or_none() is None:
            return False
        await self._session.commit()
        return True

    async def update_match_visibility(
        self, user_id: UUID, match_id: UUID, *, hidden: bool
    ) -> bool | None:
        participant = (
            await self._session.execute(
                select(MatchParticipant).where(
                    MatchParticipant.match_id == match_id,
                    MatchParticipant.user_id == user_id,
                )
            )
        ).scalar_one_or_none()
        if participant is None:
            return None
        participant.hidden_at = datetime.now(UTC) if hidden else None
        await self._session.commit()
        return hidden

    async def get_next_unviewed_match(
        self, user_id: UUID, today: date
    ) -> tuple[MatchCardRow | None, int]:
        mine = MatchParticipant
        partner = MatchParticipant.__table__.alias("partner")
        partner_photo = Photo.__table__.alias("partner_photo")
        filters = (
            mine.user_id == user_id,
            mine.viewed_at.is_(None),
            Photo.registered_date != today,
            *_visible_match_filters(user_id, partner, partner_photo),
        )
        base = (
            select(
                Match.id,
                Photo.id,
                Photo.image_url,
                partner_photo.c.image_url,
                Match.explanation,
                Match.matched_at,
                Photo.latitude_cell,
                Photo.longitude_cell,
                partner_photo.c.latitude_cell,
                partner_photo.c.longitude_cell,
                Match.explanation_translations,
            )
            .join(mine, mine.match_id == Match.id)
            .join(Photo, Photo.id == mine.photo_id)
            .join(
                partner,
                (partner.c.match_id == Match.id) & (partner.c.user_id != user_id),
            )
            .join(partner_photo, partner_photo.c.id == partner.c.photo_id)
            .where(*filters)
        )
        row = (
            await self._session.execute(base.order_by(Match.matched_at.asc()).limit(1))
        ).one_or_none()
        count_query = (
            select(func.count(Match.id))
            .join(mine, mine.match_id == Match.id)
            .join(Photo, Photo.id == mine.photo_id)
            .join(
                partner,
                (partner.c.match_id == Match.id) & (partner.c.user_id != user_id),
            )
            .join(partner_photo, partner_photo.c.id == partner.c.photo_id)
            .where(*filters)
        )
        count = int((await self._session.execute(count_query)).scalar_one())
        return (
            MatchCardRow(
                *row[:6], approximate_distance_km(*row[6:10]), ai_title_translations=row[10]
            ) if row else None,
            count,
        )

    async def mark_match_viewed(self, user_id: UUID, match_id: UUID) -> datetime | None:
        participant_filter = (
            MatchParticipant.match_id == match_id,
            MatchParticipant.user_id == user_id,
        )
        result = await self._session.execute(
            update(MatchParticipant)
            .where(*participant_filter, MatchParticipant.viewed_at.is_(None))
            .values(viewed_at=datetime.now(UTC))
            .returning(MatchParticipant.viewed_at)
        )
        viewed_at = result.scalar_one_or_none()
        if viewed_at is not None:
            await self._session.commit()
            return viewed_at

        result = await self._session.execute(
            select(MatchParticipant.viewed_at).where(*participant_filter)
        )
        return result.scalar_one_or_none()


# 한국어 원문은 app.core.i18n 한 곳에서 관리한다(응답 때 요청 언어로 바꿈).
REJECTION_MESSAGES = {code: texts["ko"] for code, texts in I18N_REJECTION_MESSAGES.items()}


class PhotoValidationRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def claim_next(
        self,
        *,
        worker_id: str,
        lease_seconds: int,
    ) -> tuple[PhotoValidation, Photo] | None:
        now = datetime.now(UTC)
        stale_before = now - timedelta(seconds=lease_seconds)
        validation = (
            await self._session.execute(
                select(PhotoValidation)
                .where(
                    or_(
                        and_(
                            PhotoValidation.status == "PENDING",
                            or_(
                                PhotoValidation.next_attempt_at.is_(None),
                                PhotoValidation.next_attempt_at <= now,
                            ),
                        ),
                        and_(
                            PhotoValidation.status == "PROCESSING",
                            PhotoValidation.started_at < stale_before,
                        ),
                    )
                )
                .order_by(PhotoValidation.created_at, PhotoValidation.id)
                .with_for_update(skip_locked=True)
                .limit(1)
            )
        ).scalar_one_or_none()
        if validation is None:
            await self._session.rollback()
            return None

        photo = await self._session.get(Photo, validation.photo_id)
        if photo is None or photo.status != "VALIDATING" or photo.storage_key is None:
            validation.status = "FAILED"
            validation.error_code = "PHOTO_NOT_AVAILABLE"
            validation.completed_at = now
            await self._session.commit()
            return None

        validation.status = "PROCESSING"
        validation.worker_id = worker_id
        validation.attempt_count += 1
        validation.started_at = now
        validation.next_attempt_at = None
        await self._session.commit()
        return validation, photo

    async def apply_result(
        self,
        job_id: UUID,
        *,
        status: str,
        scores: dict[str, float] | None,
        rejection_code: str | None,
        model_name: str,
        model_version: str,
        processing_time_ms: int,
        worker_id: str | None,
    ) -> PhotoValidation:
        validation = (
            await self._session.execute(
                select(PhotoValidation).where(PhotoValidation.id == job_id).with_for_update()
            )
        ).scalar_one_or_none()
        if validation is None:
            raise ApiError(404, "VALIDATION_JOB_NOT_FOUND", "사진 검증 작업을 찾을 수 없습니다.")
        if validation.status not in {"PENDING", "PROCESSING"}:
            if validation.status == status:
                return validation
            raise ApiError(409, "VALIDATION_ALREADY_COMPLETED", "이미 완료된 사진 검증 작업입니다.")
        if validation.status == "PROCESSING" and validation.worker_id != worker_id:
            raise ApiError(409, "VALIDATION_LEASE_LOST", "사진 검증 작업의 실행 권한이 만료되었습니다.")

        photo = (
            await self._session.execute(
                select(Photo).where(Photo.id == validation.photo_id).with_for_update()
            )
        ).scalar_one()
        if photo.status != "VALIDATING":
            raise ApiError(409, "PHOTO_NOT_VALIDATING", "사진이 검증 대기 상태가 아닙니다.")

        validation.status = status
        validation.scores = scores
        validation.rejection_code = rejection_code
        validation.model_name = model_name
        validation.model_version = model_version
        validation.processing_time_ms = processing_time_ms
        validation.completed_at = datetime.now(UTC)
        validation.worker_id = None
        validation.error_code = None
        validation.error_message = None
        validation.next_attempt_at = None

        notification_type = "VALIDATION_PASSED" if status == "PASSED" else "PHOTO_REJECTED"
        if status == "PASSED":
            photo.status = "SEARCHING"
            photo.search_expires_at = photo.registered_at + timedelta(days=7)
            photo.rejection_code = None
            photo.rejection_message = None
            self._session.add(PhotoEmbeddingJob(photo_id=photo.id, status="PENDING"))
        else:
            photo.status = "REJECTED"
            photo.latitude_cell = photo.longitude_cell = None
            photo.rejection_code = rejection_code
            photo.rejection_message = REJECTION_MESSAGES.get(
                rejection_code or "", "사진 검증을 통과하지 못했습니다."
            )

        template = TEMPLATES[notification_type]
        self._session.add(
            Notification(
                user_id=photo.user_id,
                type=notification_type,
                title=template.title,
                message=template.message,
                target_type=template.target_type,
                target_id=photo.id,
            )
        )
        await self._session.commit()
        return validation

    async def record_failure(
        self,
        job_id: UUID,
        *,
        error_code: str,
        error_message: str | None,
        retryable: bool,
        worker_id: str,
        max_attempts: int,
        retry_base_seconds: int,
    ) -> PhotoValidation:
        validation = (
            await self._session.execute(
                select(PhotoValidation).where(PhotoValidation.id == job_id).with_for_update()
            )
        ).scalar_one_or_none()
        if validation is None:
            raise ApiError(404, "VALIDATION_JOB_NOT_FOUND", "사진 검증 작업을 찾을 수 없습니다.")
        if validation.status in {"PASSED", "REJECTED"}:
            raise ApiError(409, "VALIDATION_ALREADY_COMPLETED", "이미 완료된 사진 검증 작업입니다.")
        if validation.status == "FAILED":
            return validation
        if validation.status != "PROCESSING":
            raise ApiError(409, "VALIDATION_NOT_PROCESSING", "실행 중인 사진 검증 작업이 아닙니다.")
        if validation.worker_id != worker_id:
            raise ApiError(409, "VALIDATION_LEASE_LOST", "사진 검증 작업의 실행 권한이 만료되었습니다.")

        now = datetime.now(UTC)
        validation.error_code = error_code
        validation.error_message = error_message
        validation.worker_id = None
        validation.started_at = None
        if retryable and validation.attempt_count < max_attempts:
            delay = retry_base_seconds * (2 ** (validation.attempt_count - 1))
            validation.status = "PENDING"
            validation.next_attempt_at = now + timedelta(seconds=delay)
        else:
            validation.status = "FAILED"
            validation.next_attempt_at = None
            validation.completed_at = now
            photo = (
                await self._session.execute(
                    select(Photo).where(Photo.id == validation.photo_id).with_for_update()
                )
            ).scalar_one()
            if photo.status == "VALIDATING":
                photo.status = "REJECTED"
                photo.latitude_cell = photo.longitude_cell = None
                photo.rejection_code = "VALIDATION_FAILED"
                photo.rejection_message = "사진을 확인하지 못했습니다. 잠시 후 다시 등록해주세요."
                template = TEMPLATES["PHOTO_REJECTED"]
                self._session.add(
                    Notification(
                        user_id=photo.user_id,
                        type="PHOTO_REJECTED",
                        title="사진 확인이 지연됐어요",
                        message="잠시 후 새로운 순간을 등록해주세요.",
                        target_type=template.target_type,
                        target_id=photo.id,
                    )
                )
        await self._session.commit()
        return validation
