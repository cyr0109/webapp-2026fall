from datetime import timedelta
from typing import Dict, List, Optional, Type, TypeVar

try:
    from typing import Annotated
except ImportError:  # Python 3.8 fallback
    from typing_extensions import Annotated

from fastapi import APIRouter, Depends, HTTPException
from pydantic import AwareDatetime, BaseModel, ConfigDict, StringConstraints, model_validator
from sqlalchemy import and_, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from auth import current_user, get_db
from group_access import get_group, require_active, require_admin, require_member
from inbox_stream import TAIPEI
from line_bot import QueuedLinePush, dispatch_notification_ids, send_line_pushes
from models import Availability, Chore, GarbageSchedule, Group, Member, User, now
from notifications import (
    clear_garbage_reminders, create_garbage_reminders, pop_queued_notification_ids, signal_group,
)

router = APIRouter(prefix="/groups/{group_id}")
DB = Annotated[Session, Depends(get_db)]
CurrentUser = Annotated[User, Depends(current_user)]
Label = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
GroupRow = TypeVar("GroupRow", Availability, GarbageSchedule, Chore)


class AvailabilityIn(BaseModel):
    starts_at: AwareDatetime
    ends_at: AwareDatetime

    @model_validator(mode="after")
    def validate_time_order(self):
        if self.starts_at >= self.ends_at:
            raise ValueError("結束時間須晚於開始時間")
        return self


class AvailabilityOut(AvailabilityIn):
    model_config = ConfigDict(from_attributes=True)
    id: int
    member_id: int


class GarbageScheduleIn(BaseModel):
    arrives_at: AwareDatetime
    location: Label


class GarbageScheduleOut(GarbageScheduleIn):
    id: int
    available_member_ids: List[int]
    is_past: bool


class ChoreIn(BaseModel):
    title: Label
    scheduled_at: AwareDatetime
    assigned_member_id: int
    garbage_schedule_id: Optional[int] = None
    rotation_member_ids: Optional[List[int]] = None

    @model_validator(mode="after")
    def validate_rotation(self):
        if self.rotation_member_ids is None:
            return self
        ids = set(self.rotation_member_ids)
        if len(ids) < 2 or len(ids) != len(self.rotation_member_ids):
            raise ValueError("輪值至少需要兩位不同的成員")
        if self.assigned_member_id not in ids:
            raise ValueError("當次受指派者必須在輪值名單中")
        return self


class ChoreOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    title: str
    scheduled_at: AwareDatetime
    assigned_member_id: int
    garbage_schedule_id: Optional[int]
    rotation_member_ids: Optional[List[int]]
    created_by_member_id: int
    completed_at: Optional[AwareDatetime]


def group_row(
    db: Session, model: Type[GroupRow], group_id: int, row_id: int, *, lock: bool = False
) -> GroupRow:
    query = select(model).where(model.id == row_id, model.group_id == group_id)
    row = db.scalar(query.with_for_update() if lock else query)
    if row is None:
        raise HTTPException(404, "找不到這筆資料")
    return row


def apply_values(row: GroupRow, body: BaseModel) -> None:
    for field, value in body.model_dump().items():
        setattr(row, field, value)


def save(db: Session, row: GroupRow, body: BaseModel) -> GroupRow:
    apply_values(row, body)
    db.add(row)
    signal_group(db, row.group_id)
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        if getattr(exc.orig, "sqlstate", None) == "23503":
            raise HTTPException(409, "關聯資料已變更，請重新載入後再試") from exc
        raise
    return row


@router.get("/availabilities", response_model=List[AvailabilityOut])
def list_availabilities(group_id: int, user: CurrentUser, db: DB):
    require_member(group_id, user, db)
    return db.scalars(
        select(Availability).join(Member)
        .where(Availability.group_id == group_id, Member.status != "removed")
        .order_by(Availability.starts_at, Availability.id)
    ).all()


@router.post("/availabilities", response_model=AvailabilityOut, status_code=201)
def create_availability(group_id: int, body: AvailabilityIn, user: CurrentUser, db: DB):
    me = require_member(group_id, user, db)
    require_active(me)
    return save(db, Availability(group_id=group_id, member_id=me.id), body)


def own_availability(
    group_id: int, row_id: int, user: User, db: Session, *, active: bool = False,
) -> Availability:
    me = require_member(group_id, user, db)
    if active:
        require_active(me)
    row = group_row(db, Availability, group_id, row_id, lock=True)
    if row.member_id != me.id:
        raise HTTPException(403, "只能維護自己的空檔")
    return row


@router.put("/availabilities/{row_id}", response_model=AvailabilityOut)
def update_availability(group_id: int, row_id: int, body: AvailabilityIn, user: CurrentUser, db: DB):
    row = own_availability(group_id, row_id, user, db, active=True)
    return save(db, row, body)


@router.delete("/availabilities/{row_id}", status_code=204)
def delete_availability(group_id: int, row_id: int, user: CurrentUser, db: DB):
    db.delete(own_availability(group_id, row_id, user, db))
    signal_group(db, group_id)
    db.commit()


def garbage_results(db: Session, group_id: int, row_id: Optional[int] = None) -> List[GarbageScheduleOut]:
    current_time = now()
    candidates = (
        select(Availability)
        .join(Member)
        .where(Availability.group_id == group_id, Member.status == "active")
        .subquery()
    )
    query = (
        select(GarbageSchedule, candidates.c.member_id)
        .outerjoin(
            candidates,
            and_(
                candidates.c.starts_at <= GarbageSchedule.arrives_at,
                candidates.c.ends_at > GarbageSchedule.arrives_at,
            ),
        )
        .where(GarbageSchedule.group_id == group_id)
        .order_by(GarbageSchedule.arrives_at, GarbageSchedule.id, candidates.c.member_id)
        .distinct()
    )
    if row_id is not None:
        query = query.where(GarbageSchedule.id == row_id)
    results: Dict[int, GarbageScheduleOut] = {}
    for row, member_id in db.execute(query):
        if row.id not in results:
            results[row.id] = GarbageScheduleOut(
                id=row.id, arrives_at=row.arrives_at, location=row.location,
                available_member_ids=[], is_past=row.arrives_at <= current_time,
            )
        if member_id is not None:
            results[row.id].available_member_ids.append(member_id)
    return list(results.values())


@router.get("/garbage-schedules", response_model=List[GarbageScheduleOut])
def list_garbage(group_id: int, user: CurrentUser, db: DB):
    require_member(group_id, user, db)
    return garbage_results(db, group_id)


@router.post("/garbage-schedules", response_model=GarbageScheduleOut, status_code=201)
def create_garbage(group_id: int, body: GarbageScheduleIn, user: CurrentUser, db: DB):
    require_member(group_id, user, db)
    require_admin(get_group(group_id, db), user)
    return save_garbage(db, GarbageSchedule(group_id=group_id), body)


def save_garbage(db: Session, row: GarbageSchedule, body: GarbageScheduleIn) -> GarbageScheduleOut:
    if row.id is not None and (row.arrives_at != body.arrives_at or row.location != body.location):
        clear_garbage_reminders(db, row.id)
    apply_values(row, body)
    db.add(row)
    db.flush()
    result = garbage_results(db, row.group_id, row.id)[0]
    signal_group(db, row.group_id)
    db.commit()
    return result


def lock_garbage_assignments(db: Session, group_id: int) -> None:
    # Serialize changes to a group's collection times and their associated chores.
    db.execute(select(func.pg_advisory_xact_lock(36417302, group_id)))


def scheduled_chore_ids(schedule: GarbageSchedule):
    return select(Chore.id).where(
        Chore.group_id == schedule.group_id,
        Chore.garbage_schedule_id == schedule.id,
        Chore.scheduled_at == schedule.arrives_at,
    )


def require_no_pending_garbage_chore(db: Session, schedule: GarbageSchedule) -> None:
    pending = scheduled_chore_ids(schedule).where(Chore.completed_at.is_(None))
    if db.scalar(pending.limit(1)) is not None:
        raise HTTPException(409, "這個車班已有待完成的家務，請先取消指派")


@router.put("/garbage-schedules/{row_id}", response_model=GarbageScheduleOut)
def update_garbage(group_id: int, row_id: int, body: GarbageScheduleIn, user: CurrentUser, db: DB):
    require_member(group_id, user, db)
    require_admin(get_group(group_id, db), user)
    lock_garbage_assignments(db, group_id)
    row = group_row(db, GarbageSchedule, group_id, row_id, lock=True)
    if body.arrives_at != row.arrives_at:
        require_no_pending_garbage_chore(db, row)
    return save_garbage(db, row, body)


@router.delete("/garbage-schedules/{row_id}", status_code=204)
def delete_garbage(group_id: int, row_id: int, user: CurrentUser, db: DB):
    require_member(group_id, user, db)
    require_admin(get_group(group_id, db), user)
    lock_garbage_assignments(db, group_id)
    row = group_row(db, GarbageSchedule, group_id, row_id, lock=True)
    require_no_pending_garbage_chore(db, row)
    db.delete(row)
    signal_group(db, group_id)
    db.commit()


@router.post("/garbage-schedules/{row_id}/volunteer", response_model=ChoreOut, status_code=201)
def volunteer_for_garbage(
    group_id: int, row_id: int, body: GarbageScheduleIn, user: CurrentUser, db: DB
):
    me = require_member(group_id, user, db)
    lock_garbage_assignments(db, group_id)
    db.refresh(me, with_for_update=True)
    require_active(me)
    row = group_row(db, GarbageSchedule, group_id, row_id)
    if row.arrives_at != body.arrives_at or row.location != body.location:
        raise HTTPException(409, "車班時間或地點已變更，請確認後再承接")
    if row.arrives_at <= now():
        raise HTTPException(409, "這個車班時間已過")
    if db.scalar(scheduled_chore_ids(row).limit(1)) is not None:
        raise HTTPException(409, "這個車班已有成員負責")
    if garbage_results(db, group_id, row.id)[0].available_member_ids:
        raise HTTPException(409, "這個車班已有成員登記空檔，請使用指派倒垃圾")
    chore = ChoreIn(
        title="倒垃圾", scheduled_at=row.arrives_at, assigned_member_id=me.id, garbage_schedule_id=row.id
    )
    clear_garbage_reminders(db, row.id)
    saved = save(db, Chore(group_id=group_id, created_by_member_id=me.id), chore)
    group = get_group(group_id, db)
    teammates = db.scalars(
        select(Member.user_id).where(
            Member.group_id == group_id,
            Member.status == "active",
            Member.id != me.id,
        )
    ).all()
    if teammates:
        when = row.arrives_at.astimezone(TAIPEI)
        msg = f"【HouseMate｜{group.name}】\n{user.username} 已承接 {when:%m/%d %H:%M} {row.location} 的垃圾車，車班已安排。"
        send_line_pushes([
            QueuedLinePush(
                user_id=uid,
                dedupe_key=f"garbage_volunteer:{saved.id}:{uid}",
                event_type="garbage_volunteered",
                text=msg,
            )
            for uid in teammates
        ])
    return saved


@router.delete("/garbage-schedules/{row_id}/volunteer/{chore_id}", status_code=204)
def cancel_garbage_volunteer(group_id: int, row_id: int, chore_id: int, user: CurrentUser, db: DB):
    me = require_member(group_id, user, db)
    lock_garbage_assignments(db, group_id)
    schedule = group_row(db, GarbageSchedule, group_id, row_id)
    chore = group_row(db, Chore, group_id, chore_id, lock=True)
    if chore.assigned_member_id != me.id or chore.created_by_member_id != me.id:
        raise HTTPException(403, "只能取消自己承接的家務")
    if chore.completed_at or chore.garbage_schedule_id != row_id or chore.scheduled_at != schedule.arrives_at:
        raise HTTPException(409, "家務已完成或已變更，請重新確認")
    db.delete(chore)
    db.flush()
    active_members = db.scalars(
        select(Member).where(Member.group_id == group_id, Member.status == "active").order_by(Member.id)
    ).all()
    for member in active_members:
        create_garbage_reminders(db, member)
    notif_ids = pop_queued_notification_ids(db)
    signal_group(db, group_id)
    db.commit()
    dispatch_notification_ids(notif_ids)


def validate_chore_members(db: Session, group_id: int, body: ChoreIn) -> None:
    member_ids = set(body.rotation_member_ids or [body.assigned_member_id])
    active_ids = set(db.scalars(
        select(Member.id).where(
            Member.group_id == group_id, Member.id.in_(member_ids), Member.status == "active"
        ).order_by(Member.id).with_for_update()
    ))
    if active_ids != member_ids:
        raise HTTPException(400, "只能指派給同群組且啟用中的成員")


def validate_chore_schedule(db: Session, group_id: int, body: ChoreIn, row: Optional[Chore] = None) -> None:
    if body.garbage_schedule_id is None:
        return
    schedule = group_row(db, GarbageSchedule, group_id, body.garbage_schedule_id)
    if body.scheduled_at != schedule.arrives_at:
        return
    if row and row.garbage_schedule_id == schedule.id and row.scheduled_at == schedule.arrives_at:
        # Let existing chores be edited in place, including data from before this check.
        return
    if db.scalar(scheduled_chore_ids(schedule).limit(1)) is not None:
        raise HTTPException(409, "這個車班已有成員負責")


@router.get("/chores", response_model=List[ChoreOut])
def list_chores(group_id: int, user: CurrentUser, db: DB):
    require_member(group_id, user, db)
    return db.scalars(
        select(Chore).where(Chore.group_id == group_id).order_by(Chore.scheduled_at, Chore.id)
    ).all()


@router.post("/chores", response_model=ChoreOut, status_code=201)
def create_chore(group_id: int, body: ChoreIn, user: CurrentUser, db: DB):
    me = require_member(group_id, user, db)
    require_active(me)
    if body.garbage_schedule_id is not None:
        lock_garbage_assignments(db, group_id)
    validate_chore_members(db, group_id, body)
    validate_chore_schedule(db, group_id, body)
    return save(db, Chore(group_id=group_id, created_by_member_id=me.id), body)


def manageable_chore(
    group_id: int, row_id: int, user: User, db: Session, *, lock_assignments: bool = False
) -> Chore:
    me = require_member(group_id, user, db)
    if lock_assignments:
        lock_garbage_assignments(db, group_id)
    row = group_row(db, Chore, group_id, row_id, lock=True)
    if row.created_by_member_id != me.id:
        require_admin(get_group(group_id, db), user)
    return row


@router.put("/chores/{row_id}", response_model=ChoreOut)
def update_chore(group_id: int, row_id: int, body: ChoreIn, user: CurrentUser, db: DB):
    row = manageable_chore(group_id, row_id, user, db, lock_assignments=body.garbage_schedule_id is not None)
    if "rotation_member_ids" not in body.model_fields_set:
        body.rotation_member_ids = row.rotation_member_ids
    if row.completed_at is not None:
        if body.assigned_member_id != row.assigned_member_id:
            raise HTTPException(409, "已完成的家務不能改派")
        if body.rotation_member_ids != row.rotation_member_ids:
            raise HTTPException(409, "請從待完成的家務調整輪值")
    else:
        if body.rotation_member_ids is not None and body.assigned_member_id not in body.rotation_member_ids:
            raise HTTPException(400, "當次受指派者必須在輪值名單中")
        validate_chore_members(db, group_id, body)
    validate_chore_schedule(db, group_id, body, row)
    return save(db, row, body)


@router.delete("/chores/{row_id}", status_code=204)
def delete_chore(group_id: int, row_id: int, user: CurrentUser, db: DB):
    db.delete(manageable_chore(group_id, row_id, user, db))
    signal_group(db, group_id)
    db.commit()


def add_next_chore(db: Session, row: Chore) -> None:
    rotation = row.rotation_member_ids
    if not rotation:
        return

    position = rotation.index(row.assigned_member_id) + 1
    ordered = rotation[position:] + rotation[:position]
    active_ids = set(db.scalars(
        select(Member.id)
        .where(Member.id.in_(ordered), Member.group_id == row.group_id, Member.status == "active")
        .order_by(Member.id)
        .with_for_update()
    ))
    next_member = next((member_id for member_id in ordered if member_id in active_ids), None)
    if next_member is None:
        return

    # Keep the weekday and time. If a chore was completed late, skip elapsed weeks.
    week = timedelta(weeks=1)
    elapsed = row.completed_at - row.scheduled_at
    next_at = row.scheduled_at + max(1, elapsed // week + 1) * week
    db.add(Chore(
        group_id=row.group_id, title=row.title, scheduled_at=next_at,
        created_by_member_id=row.created_by_member_id, assigned_member_id=next_member,
        rotation_member_ids=rotation,
    ))


@router.patch("/chores/{row_id}/complete", response_model=ChoreOut)
def complete_chore(group_id: int, row_id: int, user: CurrentUser, db: DB):
    me = require_member(group_id, user, db)
    row = group_row(db, Chore, group_id, row_id, lock=True)
    if row.assigned_member_id != me.id:
        raise HTTPException(403, "只有受指派者可以回報完成")
    if row.completed_at is None:
        row.completed_at = now()
        add_next_chore(db, row)
        db.commit()
    return row
