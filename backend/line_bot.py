"""LINE Messaging API 綁定、Webhook 與去重推播整合。"""

import base64
import hashlib
import hmac
import logging
import os
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional

import httpx
from fastapi import APIRouter, Depends, Header, HTTPException, Request, status
from pydantic import BaseModel
from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from auth import bearer, current_user, get_db
from models import (
    Group, LineBindCode, LinePushLog, Member, Notification, SessionLocal, User,
)

try:
    from zoneinfo import ZoneInfo
except ImportError:  # Python 3.8 fallback
    from backports.zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)
TAIPEI = ZoneInfo("Asia/Taipei")

BIND_CODE_TTL = timedelta(minutes=10)
BIND_CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
LINE_PUSH_ENDPOINT = "https://api.line.me/v2/bot/message/push"
LINE_REPLY_ENDPOINT = "https://api.line.me/v2/bot/message/reply"

router = APIRouter(prefix="/line", tags=["line"])


def line_channel_secret() -> str:
    return os.getenv("LINE_CHANNEL_SECRET", "").strip()


def line_channel_access_token() -> str:
    return os.getenv("LINE_CHANNEL_ACCESS_TOKEN", "").strip()


def utcnow_naive() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _iso_utc(dt: Optional[datetime]) -> Optional[str]:
    if dt is None:
        return None
    return dt.replace(tzinfo=timezone.utc).isoformat().replace("+00:00", "Z")


def verify_line_signature(body: bytes, signature: str, secret: str) -> bool:
    if not secret or not signature:
        return False
    digest = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).digest()
    expected = base64.b64encode(digest).decode("ascii")
    return hmac.compare_digest(expected, signature.strip())


def _post_line_api(url: str, payload: dict) -> bool:
    token = line_channel_access_token()
    if not token:
        return False
    try:
        res = httpx.post(
            url,
            json=payload,
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
            },
            timeout=5.0,
        )
        if 200 <= res.status_code < 300:
            return True
        logger.warning("LINE API error %s on %s: %s", res.status_code, url, res.text[:200])
        return False
    except httpx.HTTPError as exc:
        logger.warning("LINE API request failed on %s: %s", url, exc)
        return False


def reply_line_text(reply_token: str, text: str) -> bool:
    if not reply_token:
        return False
    return _post_line_api(
        LINE_REPLY_ENDPOINT,
        {"replyToken": reply_token, "messages": [{"type": "text", "text": text[:5000]}]},
    )


def push_line_text(line_user_id: str, text: str) -> bool:
    if not line_user_id:
        return False
    return _post_line_api(
        LINE_PUSH_ENDPOINT,
        {"to": line_user_id, "messages": [{"type": "text", "text": text[:5000]}]},
    )


@dataclass
class QueuedLinePush:
    user_id: int
    dedupe_key: str
    event_type: str
    text: str


def _claim_push_log(user_id: int, dedupe_key: str, event_type: str, summary: str) -> bool:
    with SessionLocal.begin() as db:
        stmt = (
            insert(LinePushLog)
            .values(
                user_id=user_id,
                dedupe_key=dedupe_key,
                event_type=event_type,
                summary=summary,
                created_at=utcnow_naive(),
            )
            .on_conflict_do_nothing(index_elements=["dedupe_key"])
            .returning(LinePushLog.id)
        )
        return db.scalar(stmt) is not None


def _release_push_log(dedupe_key: str) -> None:
    with SessionLocal.begin() as db:
        db.execute(delete(LinePushLog).where(LinePushLog.dedupe_key == dedupe_key))


def send_line_pushes(items: List[QueuedLinePush]) -> int:
    """安全送出 LINE 推播並依 dedupe_key 去重。未設定 token 或未綁定時安全略過。"""
    if not items or not line_channel_access_token():
        return 0

    user_ids = sorted({item.user_id for item in items})
    with SessionLocal() as db:
        rows = db.execute(
            select(User.id, User.line_user_id).where(
                User.id.in_(user_ids), User.line_user_id.is_not(None)
            )
        ).all()
    line_ids: Dict[int, str] = {uid: lid for uid, lid in rows if lid}
    if not line_ids:
        return 0

    sent = 0
    for item in items:
        line_user_id = line_ids.get(item.user_id)
        if not line_user_id:
            continue
        if not _claim_push_log(item.user_id, item.dedupe_key, item.event_type, item.text):
            continue
        if push_line_text(line_user_id, item.text):
            sent += 1
        else:
            _release_push_log(item.dedupe_key)
    return sent


def collect_notification_pushes(notif_ids: List[int]) -> List[QueuedLinePush]:
    """將已寫入資料庫的 Notification 轉為待推播的 LINE 訊息清單。"""
    if not notif_ids or not line_channel_access_token():
        return []
    with SessionLocal() as db:
        rows = db.execute(
            select(
                Notification.id,
                Notification.event_type,
                Notification.summary,
                User.id,
                Group.name,
            )
            .join(Member, Member.id == Notification.recipient_member_id)
            .join(User, User.id == Member.user_id)
            .join(Group, Group.id == Notification.group_id)
            .where(
                Notification.id.in_(notif_ids),
                Member.status != "removed",
                User.line_user_id.is_not(None),
            )
            .order_by(Notification.id)
        ).all()
    return [
        QueuedLinePush(
            user_id=user_id,
            dedupe_key=f"notif:{notif_id}",
            event_type=event_type,
            text=f"【HouseMate｜{group_name}】\n{summary}",
        )
        for notif_id, event_type, summary, user_id, group_name in rows
    ]


def dispatch_notification_ids(notif_ids: List[int]) -> int:
    if not notif_ids:
        return 0
    return send_line_pushes(collect_notification_pushes(notif_ids))


# ---------- LINE 綁定狀態與綁定碼 API ----------

class LineStatusOut(BaseModel):
    bound: bool
    line_bound_at: Optional[str]
    active_code: Optional[str]
    active_code_expires_at: Optional[str]
    bot_configured: bool


class LineBindCodeOut(BaseModel):
    code: str
    expires_at: str
    bound: bool


def _build_status(user: User, db: Session) -> LineStatusOut:
    now_naive = utcnow_naive()
    active = db.scalar(
        select(LineBindCode)
        .where(
            LineBindCode.user_id == user.id,
            LineBindCode.used_at.is_(None),
            LineBindCode.expires_at > now_naive,
        )
        .order_by(LineBindCode.id.desc())
    )
    return LineStatusOut(
        bound=bool(user.line_user_id),
        line_bound_at=_iso_utc(user.line_bound_at),
        active_code=active.code if active else None,
        active_code_expires_at=_iso_utc(active.expires_at) if active else None,
        bot_configured=bool(line_channel_secret() and line_channel_access_token()),
    )


@router.get("/status", response_model=LineStatusOut)
def get_line_status(user: User = Depends(current_user), db: Session = Depends(get_db)):
    return _build_status(user, db)


@router.post("/bind-code", response_model=LineBindCodeOut)
def create_bind_code(user: User = Depends(current_user), db: Session = Depends(get_db)):
    now_naive = utcnow_naive()
    db.execute(
        delete(LineBindCode).where(
            LineBindCode.user_id == user.id,
            LineBindCode.used_at.is_(None),
        )
    )
    for _ in range(5):
        suffix = "".join(secrets.choice(BIND_CODE_ALPHABET) for _ in range(6))
        code = f"BIND-{suffix}"
        if db.scalar(select(LineBindCode.id).where(LineBindCode.code == code)) is None:
            break
    else:
        raise HTTPException(500, "無法產生綁定碼，請稍後再試")

    expires_at = now_naive + BIND_CODE_TTL
    db.add(LineBindCode(user_id=user.id, code=code, expires_at=expires_at, created_at=now_naive))
    db.commit()
    return LineBindCodeOut(
        code=code,
        expires_at=_iso_utc(expires_at) or "",
        bound=bool(user.line_user_id),
    )


@router.delete("/binding", response_model=LineStatusOut)
def unbind_line(user: User = Depends(current_user), db: Session = Depends(get_db)):
    user.line_user_id = None
    user.line_bound_at = None
    db.commit()
    return _build_status(user, db)


# ---------- LINE Webhook ----------

def _normalize_bind_input(raw_text: str) -> Optional[str]:
    text = raw_text.strip().upper()
    if text.startswith("BIND-") and len(text) == 11:
        return text
    if len(text) == 6 and text.isalnum():
        return f"BIND-{text}"
    return None


@router.post("/webhook")
async def line_webhook(
    request: Request,
    x_line_signature: Optional[str] = Header(default=None, alias="X-Line-Signature"),
    db: Session = Depends(get_db),
):
    body = await request.body()
    secret = line_channel_secret()
    if not secret:
        if os.getenv("LINE_ALLOW_UNSIGNED_WEBHOOK") != "1":
            logger.warning("Received LINE webhook while LINE_CHANNEL_SECRET is unset.")
            raise HTTPException(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                "尚未設定 LINE_CHANNEL_SECRET，無法驗證 LINE Webhook 簽章",
            )
        logger.warning("LINE_ALLOW_UNSIGNED_WEBHOOK=1 enabled; skipping signature verification.")
    elif not verify_line_signature(body, x_line_signature or "", secret):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "無效的 LINE 簽章")

    try:
        payload = await request.json()
    except Exception:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "無效的 Webhook JSON 格式")

    events = payload.get("events") if isinstance(payload, dict) else None
    if not isinstance(events, list):
        return {"ok": True}

    now_naive = utcnow_naive()
    for ev in events:
        if not isinstance(ev, dict):
            continue
        ev_type = ev.get("type")
        reply_token = ev.get("replyToken") or ""
        source = ev.get("source") or {}
        line_uid = source.get("userId") if isinstance(source, dict) else None

        if ev_type == "follow":
            reply_line_text(
                reply_token,
                "歡迎加入 HouseMate 室友共居管家！\n"
                "請到 HouseMate 網站的「綁定 LINE 通知」區塊取得綁定碼（例如 BIND-XXXXXX），"
                "並直接傳送到這個聊天室即可完成綁定。",
            )
        elif ev_type == "unfollow" and line_uid:
            existing = db.scalar(select(User).where(User.line_user_id == line_uid))
            if existing is not None:
                existing.line_user_id = None
                existing.line_bound_at = None
                db.commit()
        elif ev_type == "message":
            msg = ev.get("message") or {}
            if not isinstance(msg, dict) or msg.get("type") != "text":
                continue
            raw_text = msg.get("text") or ""
            candidate = _normalize_bind_input(raw_text)
            if candidate and line_uid:
                bind_row = db.scalar(
                    select(LineBindCode)
                    .where(
                        LineBindCode.code == candidate,
                        LineBindCode.used_at.is_(None),
                        LineBindCode.expires_at > now_naive,
                    )
                    .with_for_update()
                )
                if bind_row is not None:
                    prev_owner = db.scalar(
                        select(User).where(User.line_user_id == line_uid, User.id != bind_row.user_id)
                    )
                    if prev_owner is not None:
                        prev_owner.line_user_id = None
                        prev_owner.line_bound_at = None
                        db.flush()

                    target_user = db.get(User, bind_row.user_id)
                    if target_user is not None:
                        target_user.line_user_id = line_uid
                        target_user.line_bound_at = now_naive
                        bind_row.used_at = now_naive
                        db.commit()
                        ok = reply_line_text(
                            reply_token,
                            f"綁定成功！你的 LINE 已連結至 HouseMate 帳號「{target_user.username}」，"
                            "之後將會收到新支出、結算與繳款提醒。",
                        )
                        if not ok:
                            push_line_text(
                                line_uid,
                                f"綁定成功！你的 LINE 已連結至 HouseMate 帳號「{target_user.username}」。",
                            )
                        continue
                reply_line_text(
                    reply_token,
                    "此綁定碼無效或已過期，請回到 HouseMate 網站重新產生綁定碼。",
                )
            else:
                bound_user = (
                    db.scalar(select(User).where(User.line_user_id == line_uid))
                    if line_uid
                    else None
                )
                if bound_user is not None:
                    reply_line_text(
                        reply_token,
                        f"你的 LINE 目前已綁定 HouseMate 帳號「{bound_user.username}」。"
                        "有新支出、結算或繳款提醒時會自動推播通知你。",
                    )
                else:
                    reply_line_text(
                        reply_token,
                        "請先登入 HouseMate 網站取得綁定碼（BIND-XXXXXX），再將綁定碼傳送到這裡完成綁定。",
                    )

    return {"ok": True}


# ---------- 排程觸發到期提醒（供 Render Cron / GitHub Actions 呼叫） ----------

@router.post("/reminders/dispatch")
def dispatch_all_due_reminders(
    request: Request,
    x_cron_secret: Optional[str] = Header(default=None, alias="X-Cron-Secret"),
    creds=Depends(bearer),
    db: Session = Depends(get_db),
):
    from notifications import create_due_reminders, pop_queued_notification_ids

    cron_secret = os.getenv("CRON_SECRET", "").strip()
    if cron_secret:
        bearer_secret = creds.credentials if creds else ""
        if not hmac.compare_digest((x_cron_secret or bearer_secret), cron_secret):
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "無效的排程金鑰")
    else:
        # 未設定 CRON_SECRET 時，僅允許已登入使用者手動觸發，避免匿名濫用。
        current_user(creds, db)

    today = datetime.now(timezone.utc).astimezone(TAIPEI).date()
    active_members = db.scalars(
        select(Member).where(Member.status == "active").order_by(Member.id)
    ).all()
    for member in active_members:
        create_due_reminders(db, member, today)
    notif_ids = pop_queued_notification_ids(db)
    db.commit()
    pushed = dispatch_notification_ids(notif_ids)
    return {"created_notifications": len(notif_ids), "pushed_messages": pushed}
