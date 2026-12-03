from datetime import date, datetime, timedelta, timezone
from typing import List, Optional, Set

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import StreamingResponse
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import BaseModel
from sqlalchemy import Text, delete, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from auth import bearer, current_user, get_db
from group_access import require_member
from inbox_stream import TAIPEI
from line_bot import dispatch_notification_ids
from models import (
    Availability, Chore, Expense, ExpenseShare, GarbageSchedule, Group, Member, Notification,
    SessionLocal, Settlement, SettlementTransfer, User, now,
)

GARBAGE_UNCOVERED = "garbage_uncovered"

router = APIRouter(prefix="/groups/{group_id}/notifications")


def queue_notification_ids(db: Session, notif_ids: List[int]) -> None:
    if notif_ids:
        db.info.setdefault("_line_notif_ids", []).extend(notif_ids)


def pop_queued_notification_ids(db: Session) -> List[int]:
    return db.info.pop("_line_notif_ids", [])


class NotificationOut(BaseModel):
    id: int
    event_type: str
    summary: str
    expense_id: Optional[int]
    settlement_id: Optional[int]
    transfer_id: Optional[int]
    garbage_schedule_id: Optional[int]
    is_read: bool
    created_at: datetime


class InboxOut(BaseModel):
    items: List[NotificationOut]
    unread_count: int


def signal_inbox(db: Session, group_id: int, member_id: int) -> None:
    """Refresh an inbox when eligibility changes without creating an event notification."""
    payload = func.json_build_array(func.current_schema(), group_id, member_id)
    db.execute(select(func.pg_notify("housemate_inbox", payload.cast(Text))))


def signal_group(db: Session, group_id: int) -> None:
    """群組共用的資料（例如垃圾車班有沒有人負責）變了，讓每位啟用中的成員重新整理。"""
    member_ids = db.scalars(
        select(Member.id).where(Member.group_id == group_id, Member.status == "active")
    ).all()
    for member_id in member_ids:
        signal_inbox(db, group_id, member_id)


def notify(
    db: Session, actor: Member, recipients: Set[int], event_type: str, summary: str,
    *, expense_id: Optional[int] = None, settlement_id: Optional[int] = None,
) -> None:
    items = [
        Notification(
            group_id=actor.group_id, recipient_member_id=member_id, actor_member_id=actor.id,
            event_type=event_type, summary=summary, expense_id=expense_id,
            settlement_id=settlement_id,
        )
        for member_id in sorted(recipients - {actor.id})
    ]
    if items:
        db.add_all(items)
        db.flush()
        queue_notification_ids(db, [item.id for item in items])
    if actor.id in recipients:
        signal_inbox(db, actor.group_id, actor.id)


def create_expense_reminders(db: Session, member: Member, cutoff: date) -> None:
    eligible = db.execute(
        select(Expense, ExpenseShare.amount)
        .join(ExpenseShare)
        .where(
            Expense.group_id == member.group_id,
            Expense.settlement_id.is_(None),
            Expense.due_on <= cutoff,
            Expense.payer_member_id != member.id,
            ExpenseShare.member_id == member.id,
            ExpenseShare.amount > 0,
        )
        .order_by(Expense.id)
        .with_for_update(of=Expense)
    ).all()
    if not eligible:
        return
    rows = [
        dict(
            group_id=member.group_id, recipient_member_id=member.id,
            actor_member_id=expense.created_by_member_id, event_type="expense_due",
            summary=f"「{expense.description}」繳款期限為 {expense.due_on}，你的應付分攤額為 NT$ {amount}。",
            expense_id=expense.id, reminder_due_on=expense.due_on, is_read=False,
            created_at=now(),
        )
        for expense, amount in eligible
    ]
    inserted = db.scalars(
        insert(Notification).values(rows).on_conflict_do_nothing(
            index_elements=["recipient_member_id", "expense_id", "reminder_due_on"]
        ).returning(Notification.id)
    ).all()
    queue_notification_ids(db, list(inserted))


def create_transfer_reminders(db: Session, member: Member, cutoff: date) -> None:
    eligible = (
        SettlementTransfer.from_member_id == member.id,
        SettlementTransfer.paid_at.is_(None),
        SettlementTransfer.due_on <= cutoff,
    )
    # 收款確認和復原都先鎖結算。取得相同的鎖後，再讀一次待付款狀態。
    has_due_transfer = select(SettlementTransfer.id).where(
        SettlementTransfer.settlement_id == Settlement.id, *eligible,
    ).exists()
    settlement_ids = db.scalars(
        select(Settlement.id)
        .where(Settlement.group_id == member.group_id, has_due_transfer)
        .order_by(Settlement.id)
        .with_for_update()
    ).all()
    if not settlement_ids:
        return
    transfers = db.execute(
        select(SettlementTransfer, User.username)
        .join(Member, Member.id == SettlementTransfer.to_member_id)
        .join(User, User.id == Member.user_id)
        .where(SettlementTransfer.settlement_id.in_(settlement_ids), *eligible)
        .order_by(SettlementTransfer.id)
    ).all()
    if not transfers:
        return
    rows = [
        dict(
            group_id=member.group_id, recipient_member_id=member.id,
            actor_member_id=transfer.to_member_id, event_type="transfer_due",
            summary=f"請於 {transfer.due_on} 前轉帳 NT$ {transfer.amount} 給 {recipient}。",
            settlement_id=transfer.settlement_id, transfer_id=transfer.id,
            reminder_due_on=transfer.due_on, is_read=False, created_at=now(),
        )
        for transfer, recipient in transfers
    ]
    inserted = db.scalars(
        insert(Notification).values(rows).on_conflict_do_nothing(
            index_elements=["transfer_id"]
        ).returning(Notification.id)
    ).all()
    queue_notification_ids(db, list(inserted))


def uncovered_condition():
    """車班「沒人有空、也沒人負責」：沒有啟用成員的空檔涵蓋抵達時間，也沒有對應的家務。"""
    has_candidate = (
        select(Availability.id)
        .join(Member, Member.id == Availability.member_id)
        .where(
            Availability.group_id == GarbageSchedule.group_id,
            Member.status == "active",
            Availability.starts_at <= GarbageSchedule.arrives_at,
            Availability.ends_at > GarbageSchedule.arrives_at,
        )
        .exists()
    )
    has_chore = (
        select(Chore.id)
        .where(
            Chore.group_id == GarbageSchedule.group_id,
            Chore.garbage_schedule_id == GarbageSchedule.id,
            Chore.scheduled_at == GarbageSchedule.arrives_at,
        )
        .exists()
    )
    return ~has_candidate & ~has_chore


def create_garbage_reminders(db: Session, member: Member) -> None:
    """MS2 F8：某班垃圾車沒有任何人有空時通知全體，由室友協調換班。

    每位啟用成員對同一個車班只收一則。車班之後有人負責，就收回這則通知；
    之後若又變成沒人負責，會再通知一次。
    """
    if member.status != "active":
        return
    current_time = now()
    in_group = (GarbageSchedule.group_id == member.group_id, GarbageSchedule.arrives_at > current_time)
    # 已經有人負責或補登空檔的車班，收回先前的提醒。
    covered = select(GarbageSchedule.id).where(*in_group, ~uncovered_condition())
    db.execute(
        delete(Notification).where(
            Notification.recipient_member_id == member.id,
            Notification.event_type == GARBAGE_UNCOVERED,
            Notification.garbage_schedule_id.in_(covered),
        )
    )
    schedules = db.scalars(
        select(GarbageSchedule)
        .where(*in_group, uncovered_condition())
        .order_by(GarbageSchedule.arrives_at, GarbageSchedule.id)
    ).all()
    if not schedules:
        return
    admin_id = db.scalar(
        select(Member.id)
        .join(Group, Group.id == Member.group_id)
        .where(Member.group_id == member.group_id, Member.user_id == Group.created_by_user_id)
    )
    rows = [
        dict(
            group_id=member.group_id, recipient_member_id=member.id,
            actor_member_id=admin_id or member.id, event_type=GARBAGE_UNCOVERED,
            summary=(
                f"{schedule.arrives_at.astimezone(TAIPEI):%m/%d %H:%M} {schedule.location} 的垃圾車"
                "目前沒有室友有空，請到共居頁補登空檔、承接或協調換班。"
            ),
            garbage_schedule_id=schedule.id, is_read=False, created_at=now(),
        )
        for schedule in schedules
    ]
    inserted = db.scalars(
        insert(Notification).values(rows).on_conflict_do_nothing(
            index_elements=["recipient_member_id", "garbage_schedule_id"]
        ).returning(Notification.id)
    ).all()
    queue_notification_ids(db, list(inserted))


def clear_garbage_reminders(db: Session, schedule_id: int) -> None:
    """車班時間或地點改了，舊提醒的內容不再正確，刪掉讓成員重新收到。"""
    db.execute(
        delete(Notification).where(
            Notification.event_type == GARBAGE_UNCOVERED,
            Notification.garbage_schedule_id == schedule_id,
        )
    )


def create_due_reminders(db: Session, member: Member, today: date) -> None:
    cutoff = today + timedelta(days=1)
    create_expense_reminders(db, member, cutoff)
    create_transfer_reminders(db, member, cutoff)
    create_garbage_reminders(db, member)


def to_out(row: Notification) -> NotificationOut:
    return NotificationOut(
        id=row.id, event_type=row.event_type, summary=row.summary, expense_id=row.expense_id,
        settlement_id=row.settlement_id, transfer_id=row.transfer_id,
        garbage_schedule_id=row.garbage_schedule_id, is_read=row.is_read,
        created_at=row.created_at.replace(tzinfo=timezone.utc),
    )


@router.get("", response_model=InboxOut)
def inbox(
    group_id: int, response: Response, user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    response.headers["Cache-Control"] = "private, no-store"
    member = require_member(group_id, user, db)
    create_due_reminders(db, member, now().astimezone(TAIPEI).date())
    notif_ids = pop_queued_notification_ids(db)
    db.commit()
    dispatch_notification_ids(notif_ids)
    rows = db.scalars(
        select(Notification)
        .where(Notification.group_id == group_id, Notification.recipient_member_id == member.id)
        .order_by(Notification.created_at.desc(), Notification.id.desc())
    ).all()
    return InboxOut(items=[to_out(row) for row in rows], unread_count=sum(not row.is_read for row in rows))


@router.get("/events", response_class=StreamingResponse)
def inbox_events(
    group_id: int, request: Request,
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(bearer),
    token: Optional[str] = Query(default=None),
):
    if credentials is None and token:
        credentials = HTTPAuthorizationCredentials(scheme="Bearer", credentials=token)
    # Release the DB session before keeping the HTTP connection open.
    with SessionLocal() as db:
        user = current_user(credentials, db)
        member_id = require_member(group_id, user, db).id
    return StreamingResponse(
        request.app.state.inbox_stream.events(group_id, member_id),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-store, no-transform", "X-Accel-Buffering": "no"},
    )


@router.patch("/{notification_id}/read", response_model=NotificationOut)
def mark_read(
    group_id: int, notification_id: int, user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    member = require_member(group_id, user, db)
    row = db.get(Notification, notification_id)
    if row is None or row.group_id != group_id or row.recipient_member_id != member.id:
        raise HTTPException(404, "找不到通知")
    row.is_read = True
    db.commit()
    return to_out(row)
