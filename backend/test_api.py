"""端到端檢查：註冊 → 開群組 → 記帳 → 看欠款 → 結算 → 取消結算。

跑法：./.venv/bin/python test_api.py
"""

import base64
import hashlib
import hmac
import json
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from threading import Barrier

os.environ["DATABASE_URL"] = os.getenv(
    "TEST_DATABASE_URL", "postgresql+psycopg://postgres@127.0.0.1:5432/housemate_test"
)

import httpx  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from main import app  # noqa: E402
from models import Base, init_db, migration_engine, now  # noqa: E402
from notifications import TAIPEI  # noqa: E402

# 每次從空資料庫開始
Base.metadata.drop_all(migration_engine)
init_db()

client = TestClient(app)


def auth(username: str) -> dict:
    r = client.post("/auth/register", json={"username": username, "password": "hunter22"})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}


def verify_milestone_3() -> None:
    admin, roommate, third, outsider = map(auth, ("ms3admin", "ms3mate", "ms3third", "ms3outsider"))
    group = client.post("/groups", json={"name": "MS3 測試"}, headers=admin).json()
    root = f"/groups/{group['id']}"
    token = client.post(f"{root}/invites", headers=admin).json()["token"]
    mate = client.post(f"/invites/{token}/join", headers=roommate).json()["my_member_id"]
    third_member = client.post(f"/invites/{token}/join", headers=third).json()["my_member_id"]
    payer = group["my_member_id"]
    today = now().astimezone(TAIPEI).date()
    expense_body = {
        "payer_member_id": payer, "amount": 100, "description": "MS3 網路費",
        "spent_on": str(today), "due_on": str(today + timedelta(days=2)),
        "participant_member_ids": [payer, mate],
    }
    expenses = f"{root}/expenses"
    pending = client.post(expenses, json=expense_body, headers=admin)
    assert pending.status_code == 200, pending.text
    expense = f"{expenses}/{pending.json()['id']}"
    inbox = f"{root}/notifications"
    response = client.get(inbox, headers=roommate).json()
    assert response["unread_count"] == 1
    [notice] = response["items"]
    assert notice["event_type"] == "expense_created"
    read_url = f"{inbox}/{notice['id']}/read"
    assert client.patch(read_url, headers=admin).status_code == 404
    assert client.get(inbox, headers=outsider).status_code == 404
    assert client.get(inbox + "/events").status_code == 401
    assert client.get(inbox + "/events", headers=outsider).status_code == 404
    assert client.patch(read_url, headers=roommate).json()["is_read"]

    # Old callers that omit the field keep the current deadline.
    without_due = {key: value for key, value in expense_body.items() if key != "due_on"}
    assert client.put(expense, json=without_due, headers=admin).json()["due_on"] == expense_body["due_on"]
    assert client.get(inbox, headers=roommate).json()["unread_count"] == 0
    for delta in (1, 0, -1):
        expense_body["due_on"] = str(today + timedelta(days=delta))
        assert client.put(expense, json=expense_body, headers=admin).json()["due_on"] == expense_body["due_on"]
        for _ in range(2):
            reminders = [
                n for n in client.get(inbox, headers=roommate).json()["items"]
                if n["event_type"] == "expense_due"
            ]
            assert len(reminders) == 2 - delta
            assert expense_body["due_on"] in reminders[0]["summary"]
    assert client.get(inbox, headers=admin).json()["items"] == []

    # A pending reminder must not be generated once the expense is settled.
    expense_body["due_on"] = str(today - timedelta(days=2))
    client.put(expense, json=expense_body, headers=admin)
    settlement = f"{root}/settlements"
    selection = {"expense_ids": [pending.json()["id"]]}
    created = client.post(settlement, json=selection, headers=roommate).json()
    url = f"{settlement}/{created['id']}"
    assert client.delete(url, headers=third).status_code == 403
    [transfer] = created["transfers"]
    assert transfer["due_on"] == expense_body["due_on"]
    for _ in range(2):
        items = client.get(inbox, headers=roommate).json()["items"]
        assert sum(n["event_type"] == "expense_due" for n in items) == 3
        [reminder] = [n for n in items if n["event_type"] == "transfer_due"]
        assert reminder["transfer_id"] == transfer["id"]
        assert "NT$ 50 給 ms3admin" in reminder["summary"]
    assert [n["event_type"] for n in client.get(inbox, headers=admin).json()["items"]] == ["settlement_created"]
    assert client.delete(url, headers=admin).status_code == 204
    assert all(n["event_type"] != "transfer_due" for n in client.get(inbox, headers=roommate).json()["items"])
    created = client.post(settlement, json=selection, headers=roommate).json()
    assert client.delete(f"{settlement}/{created['id']}", headers=roommate).status_code == 204
    assert client.put(expense, json={**expense_body, "due_on": None}, headers=admin).json()["due_on"] is None

    # Deadlines follow each transfer pair, and a confirmed transfer sends no new reminder.
    second_body = {
        **expense_body, "amount": 90, "due_on": str(today),
        "participant_member_ids": [payer, mate, third_member],
    }
    third_body = {
        **expense_body, "due_on": str(today + timedelta(days=5)),
        "participant_member_ids": [payer, mate],
    }
    new_ids = [client.post(expenses, json=body, headers=admin).json()["id"] for body in (second_body, third_body)]
    settlement_result = client.post(settlement, json={"expense_ids": new_ids}, headers=admin)
    assert settlement_result.status_code == 200, settlement_result.text
    settlement_data = settlement_result.json()
    transfers = {row["from_member_id"]: row for row in settlement_data["transfers"]}
    assert transfers[mate]["amount"] == 80 and transfers[mate]["due_on"] == str(today)
    assert transfers[third_member]["due_on"] == str(today)

    def paid_url(transfer):
        return f"{settlement}/{settlement_data['id']}/transfers/{transfer['id']}/paid"

    assert client.post(paid_url(transfers[third_member]), headers=admin).status_code == 200
    assert all(n["event_type"] != "transfer_due" for n in client.get(inbox, headers=third).json()["items"])
    [unpaid] = [n for n in client.get(inbox, headers=roommate).json()["items"] if n["event_type"] == "transfer_due"]
    assert unpaid["transfer_id"] == transfers[mate]["id"]
    assert "NT$ 80" in unpaid["summary"]
    assert client.post(paid_url(transfers[mate]), headers=admin).status_code == 200
    assert [n["id"] for n in client.get(inbox, headers=roommate).json()["items"]
            if n["event_type"] == "transfer_due"] == [unpaid["id"]]

    # Two overlapping slots yield one matching member. Start is inclusive and end is exclusive.
    availability = f"{root}/availabilities"
    slot_start = (now().astimezone(TAIPEI) + timedelta(days=7)).replace(hour=18, minute=0, second=0, microsecond=0)
    slot = {"starts_at": slot_start.isoformat(), "ends_at": (slot_start + timedelta(hours=1)).isoformat()}
    assert client.post(availability, json={**slot, "ends_at": slot["starts_at"]}, headers=roommate).status_code == 422
    ids = []
    for _ in range(2):
        row = client.post(availability, json=slot, headers=roommate)
        assert row.status_code == 201, row.text
        ids.append(row.json()["id"])
    assert client.put(f"{availability}/{ids[0]}", json=slot, headers=admin).status_code == 403
    assert client.get(availability, headers=outsider).status_code == 404
    assert client.put(f"{availability}/{ids[0]}", json=slot, headers=roommate).status_code == 200
    garbage = f"{root}/garbage-schedules"
    schedule = {"arrives_at": slot["starts_at"], "location": "巷口"}
    assert client.post(garbage, json=schedule, headers=roommate).status_code == 403
    assert client.post(garbage, json=schedule, headers=outsider).status_code == 404
    arrival = client.post(garbage, json=schedule, headers=admin)
    assert arrival.status_code == 201, arrival.text
    assert arrival.json()["available_member_ids"] == [mate]
    arrival_id = arrival.json()["id"]
    def uncovered_notices(headers, schedule_id):
        return [n for n in client.get(inbox, headers=headers).json()["items"]
                if n["event_type"] == "garbage_uncovered" and n["garbage_schedule_id"] == schedule_id]

    # 有人趕得上的車班不發「沒人有空」的提醒。
    assert uncovered_notices(roommate, arrival_id) == []
    assert client.put(f"{garbage}/{arrival_id}", json={**schedule, "arrives_at": slot["ends_at"]},
                      headers=admin).json()["available_member_ids"] == []
    # 沒人有空：全體啟用成員各收到一則，重讀不重發。
    for _ in range(2):
        for headers in (admin, roommate, third):
            [notice] = uncovered_notices(headers, arrival_id)
            assert "巷口" in notice["summary"] and "沒有室友有空" in notice["summary"]
    assert client.delete(f"{availability}/{ids[0]}", headers=roommate).status_code == 204

    chores = f"{root}/chores"
    chore = {"title": "倒垃圾", "scheduled_at": slot["ends_at"],
             "assigned_member_id": mate, "garbage_schedule_id": arrival_id}
    outsider_id = client.post("/groups", json={"name": "其他群組"}, headers=outsider).json()["my_member_id"]
    assert client.post(chores, json={**chore, "assigned_member_id": outsider_id}, headers=admin).status_code == 400
    client.patch(f"{root}/members/{mate}", json={"status": "deactivated"}, headers=admin)
    assert client.post(chores, json=chore, headers=admin).status_code == 400
    client.patch(f"{root}/members/{mate}", json={"status": "active"}, headers=admin)
    task = client.post(chores, json=chore, headers=admin)
    assert task.status_code == 201, task.text
    # 指派之後車班有人負責，提醒收回。
    assert uncovered_notices(roommate, arrival_id) == []
    task_url = f"{chores}/{task.json()['id']}"
    assert client.put(task_url, json=chore, headers=roommate).status_code == 403
    assert client.put(task_url, json=chore, headers=admin).status_code == 200
    assert client.patch(f"{task_url}/complete", headers=admin).status_code == 403
    completed = client.patch(f"{task_url}/complete", headers=roommate).json()["completed_at"]
    assert completed and client.patch(f"{task_url}/complete", headers=roommate).json()["completed_at"] == completed
    assert client.delete(f"{garbage}/{arrival_id}", headers=admin).status_code == 204
    [saved] = client.get(chores, headers=roommate).json()
    assert saved["completed_at"] == completed and saved["garbage_schedule_id"] is None
    assert client.delete(task_url, headers=admin).status_code == 204

    # When nobody has registered availability, an active member can volunteer once per truck.
    arrival_time = now() + timedelta(days=30)
    uncovered = {"arrives_at": arrival_time.isoformat(), "location": "待協調車班"}
    arrival = client.post(garbage, json=uncovered, headers=admin)
    assert arrival.status_code == 201, arrival.text
    assert not arrival.json()["is_past"] and arrival.json()["available_member_ids"] == []
    schedule_url = f"{garbage}/{arrival.json()['id']}"
    volunteer = f"{schedule_url}/volunteer"
    open_id = arrival.json()["id"]
    assert len(uncovered_notices(roommate, open_id)) == 1
    assert client.get(inbox, headers=outsider).status_code == 404
    # 改了地點，舊提醒內容不對，換成新的一則。
    moved = client.put(schedule_url, json={**uncovered, "location": "新巷口"}, headers=admin)
    assert moved.status_code == 200, moved.text
    [notice] = uncovered_notices(roommate, open_id)
    assert "新巷口" in notice["summary"]
    assert client.put(schedule_url, json=uncovered, headers=admin).status_code == 200
    assert client.post(volunteer, json=uncovered, headers=outsider).status_code == 404
    assert client.post(volunteer, json={**uncovered, "location": "舊地點"}, headers=roommate).status_code == 409
    assert client.patch(f"{root}/members/{mate}", json={"status": "deactivated"}, headers=admin).status_code == 200
    assert client.post(volunteer, json=uncovered, headers=roommate).status_code == 403
    assert client.patch(f"{root}/members/{mate}", json={"status": "active"}, headers=admin).status_code == 200

    simultaneous = Barrier(2)

    def volunteer_at_once(headers):
        simultaneous.wait(timeout=5)
        return client.post(volunteer, json=uncovered, headers=headers)

    accounts = {mate: roommate, third_member: third}
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(volunteer_at_once, accounts.values()))
    assert sorted(result.status_code for result in results) == [201, 409]
    assert uncovered_notices(roommate, open_id) == [] and uncovered_notices(admin, open_id) == []
    [assignment] = client.get(chores, headers=admin).json()
    assignee = assignment["assigned_member_id"]
    other = next(member_id for member_id in accounts if member_id != assignee)
    cancel = f"{volunteer}/{assignment['id']}"
    assert client.delete(cancel, headers=accounts[other]).status_code == 403
    assert client.delete(schedule_url, headers=admin).status_code == 409
    assert client.post(chores, json={**chore, "scheduled_at": uncovered["arrives_at"],
                                   "garbage_schedule_id": arrival.json()["id"]}, headers=admin).status_code == 409
    assert client.delete(cancel, headers=accounts[assignee]).status_code == 204
    # 取消承接後又變成沒人負責，再通知一次。
    assert len(uncovered_notices(third, open_id)) == 1

    available = client.post(availability, json={"starts_at": uncovered["arrives_at"],
                            "ends_at": (arrival_time + timedelta(hours=1)).isoformat()}, headers=roommate)
    assert available.status_code == 201, available.text
    assert client.post(volunteer, json=uncovered, headers=third).status_code == 409
    assert client.delete(f"{availability}/{available.json()['id']}", headers=roommate).status_code == 204
    second_volunteer = client.post(volunteer, json=uncovered, headers=accounts[other])
    assert second_volunteer.status_code == 201, second_volunteer.text
    second_id = second_volunteer.json()["id"]
    assert client.patch(f"{chores}/{second_id}/complete", headers=accounts[other]).status_code == 200
    assert client.delete(f"{volunteer}/{second_id}", headers=accounts[other]).status_code == 409
    assert client.delete(f"{chores}/{second_id}", headers=accounts[other]).status_code == 204
    past = {**uncovered, "arrives_at": (now() - timedelta(hours=1)).isoformat()}
    assert client.put(schedule_url, json=past, headers=admin).json()["is_past"]
    assert client.post(volunteer, json=past, headers=roommate).status_code == 409
    assert client.delete(schedule_url, headers=admin).status_code == 204

    # Weekly chores advance once per completion and skip inactive members.
    first_time = now() + timedelta(days=1)
    rotation = {
        "title": "每週打掃", "scheduled_at": first_time.isoformat(), "assigned_member_id": mate,
        "rotation_member_ids": [mate, third_member, payer],
    }
    assert client.post(chores, json={**rotation, "rotation_member_ids": [mate, outsider_id]},
                       headers=admin).status_code == 400
    assert client.post(chores, json={**rotation, "rotation_member_ids": [mate, mate]},
                       headers=admin).status_code == 422
    task = client.post(chores, json=rotation, headers=admin)
    assert task.status_code == 201, task.text
    initial_url = f"{chores}/{task.json()['id']}/complete"
    assert client.patch(initial_url, headers=third).status_code == 403
    member_url = f"{root}/members/{third_member}"
    assert client.patch(member_url, json={"status": "deactivated"}, headers=admin).status_code == 200
    for _ in range(2):
        assert client.patch(initial_url, headers=roommate).status_code == 200
    first, second = client.get(chores, headers=roommate).json()
    assert first["completed_at"] and second["completed_at"] is None
    assert second["assigned_member_id"] == payer
    assert datetime.fromisoformat(second["scheduled_at"].replace("Z", "+00:00")) == first_time + timedelta(weeks=1)
    assert second["garbage_schedule_id"] is None
    assert client.patch(member_url, json={"status": "active"}, headers=admin).status_code == 200
    second_url = f"{chores}/{second['id']}"
    assert client.patch(f"{second_url}/complete", headers=admin).status_code == 200
    third_task = client.get(chores, headers=roommate).json()[-1]
    assert third_task["assigned_member_id"] == mate
    assert datetime.fromisoformat(third_task["scheduled_at"].replace("Z", "+00:00")) == first_time + timedelta(weeks=2)
    third_url = f"{chores}/{third_task['id']}"
    stop = {**rotation, "scheduled_at": third_task["scheduled_at"], "rotation_member_ids": None}
    assert client.put(third_url, json=stop, headers=admin).json()["rotation_member_ids"] is None
    assert client.patch(f"{third_url}/complete", headers=roommate).status_code == 200
    assert len(client.get(chores, headers=roommate).json()) == 3
    print("MS3 復原權限、通知與期限、空檔與垃圾車、家務檢查通過")


def main() -> None:
    # --- 帳號 ---
    amy = auth("amy")
    ben = auth("ben")

    assert client.post(
        "/auth/register", json={"username": "amy", "password": "hunter22"}
    ).status_code == 400, "重複帳號應該被擋"
    assert client.post(
        "/auth/login", json={"username": "amy", "password": "wrongpass"}
    ).status_code == 401, "密碼錯應該被擋"
    assert client.get("/groups").status_code == 401, "沒帶 token 應該被擋"

    # --- 群組 ---
    group = client.post("/groups", json={"name": "民生東路 3F"}, headers=amy).json()
    gid = group["id"]
    amy_mid = group["my_member_id"]
    assert group["i_am_admin"] is True

    assert client.get(f"/groups/{gid}", headers=ben).status_code == 404, "非成員看不到群組"

    # --- 邀請連結：amy 產生，ben 用它加入 ---
    assert client.post(f"/groups/{gid}/invites", headers=ben).status_code == 404, "非成員不能產生"
    token = client.post(f"/groups/{gid}/invites", headers=amy).json()["token"]
    assert client.post("/invites/not-a-token/join", headers=ben).status_code == 404
    assert client.post(f"/invites/{token}/join").status_code == 401, "要先登入"
    joined = client.post(f"/invites/{token}/join", headers=ben)
    assert joined.status_code == 200, joined.text
    ben_mid = joined.json()["my_member_id"]
    assert len(joined.json()["members"]) == 2
    # 重複加入不會多一個成員
    assert len(client.post(f"/invites/{token}/join", headers=ben).json()["members"]) == 2

    # 過期的連結要被擋
    from models import Invite, SessionLocal
    from sqlalchemy import select

    db = SessionLocal()
    db.scalar(select(Invite).where(Invite.token == token)).expires_at = datetime(2000, 1, 1)
    db.commit()
    db.close()
    cindy = auth("cindy")
    assert client.post(f"/invites/{token}/join", headers=cindy).status_code == 410

    # --- 記帳：平分除不盡，餘數給付款人 ---
    e1 = client.post(
        f"/groups/{gid}/expenses",
        json={
            "payer_member_id": amy_mid,
            "amount": 101,
            "description": "衛生紙",
            "spent_on": "2026-09-01",
            "participant_member_ids": [amy_mid, ben_mid],
        },
        headers=amy,
    ).json()
    assert e1["shares"] == {str(amy_mid): 51, str(ben_mid): 50}, e1["shares"]
    assert e1["is_settled"] is False

    # --- 記帳：自訂分攤額 ---
    e2 = client.post(
        f"/groups/{gid}/expenses",
        json={
            "payer_member_id": ben_mid,
            "amount": 300,
            "description": "網路費",
            "spent_on": "2026-09-02",
            "shares": {str(amy_mid): 200, str(ben_mid): 100},
        },
        headers=ben,
    ).json()
    assert e2["shares"] == {str(amy_mid): 200, str(ben_mid): 100}

    # 自訂金額加總對不上要被擋
    bad = client.post(
        f"/groups/{gid}/expenses",
        json={
            "payer_member_id": amy_mid,
            "amount": 300,
            "description": "亂填",
            "spent_on": "2026-09-02",
            "shares": {str(amy_mid): 100, str(ben_mid): 100},
        },
        headers=amy,
    )
    assert bad.status_code == 400, bad.text

    # --- 欠款：ben 欠 amy 50，amy 欠 ben 200 → 相抵後 amy 欠 ben 150 ---
    debts = client.get(f"/groups/{gid}/balance", headers=amy).json()
    assert debts == [
        {"from_member_id": amy_mid, "to_member_id": ben_mid, "amount": 150}
    ], debts

    # --- 編輯未結的帳 ---
    edited = client.put(
        f"/groups/{gid}/expenses/{e1['id']}",
        json={
            "payer_member_id": amy_mid,
            "amount": 200,
            "description": "衛生紙（改）",
            "spent_on": "2026-09-01",
            "participant_member_ids": [amy_mid, ben_mid],
        },
        headers=ben,
    ).json()
    assert edited["shares"] == {str(amy_mid): 100, str(ben_mid): 100}
    assert edited["description"] == "衛生紙（改）"

    # --- 只結算其中一筆 ---
    s = client.post(
        f"/groups/{gid}/settlements", json={"expense_ids": [e1["id"]]}, headers=amy
    ).json()
    assert s["expense_ids"] == [e1["id"]]
    [t] = s["transfers"]
    assert (t["from_member_id"], t["to_member_id"], t["amount"]) == (ben_mid, amy_mid, 100), t
    assert t["paid_at"] is None, "結算後只是待付款，還沒付"

    # 已結的帳不再算進欠款，另一筆還在
    debts = client.get(f"/groups/{gid}/balance", headers=amy).json()
    assert debts == [
        {"from_member_id": amy_mid, "to_member_id": ben_mid, "amount": 200}
    ], debts

    # 已結的帳鎖住，不能改也不能刪
    assert client.put(
        f"/groups/{gid}/expenses/{e1['id']}",
        json={
            "payer_member_id": amy_mid,
            "amount": 999,
            "description": "偷改",
            "spent_on": "2026-09-01",
            "participant_member_ids": [amy_mid, ben_mid],
        },
        headers=amy,
    ).status_code == 409
    assert client.delete(f"/groups/{gid}/expenses/{e1['id']}", headers=amy).status_code == 409

    # 同一筆不能結算兩次
    assert client.post(
        f"/groups/{gid}/settlements", json={"expense_ids": [e1["id"]]}, headers=amy
    ).status_code == 409

    # 紀錄還留著
    all_expenses = client.get(f"/groups/{gid}/expenses", headers=amy).json()
    assert len(all_expenses) == 2
    assert [e for e in all_expenses if e["id"] == e1["id"]][0]["is_settled"] is True

    # --- 取消結算：帳退回未結，又可以改了 ---
    assert client.delete(f"/groups/{gid}/settlements/{s['id']}", headers=amy).status_code == 204
    assert client.get(f"/groups/{gid}/settlements", headers=amy).json() == []
    debts = client.get(f"/groups/{gid}/balance", headers=amy).json()
    assert debts == [
        {"from_member_id": amy_mid, "to_member_id": ben_mid, "amount": 100}
    ], debts
    assert client.delete(f"/groups/{gid}/expenses/{e1['id']}", headers=amy).status_code == 204

    # --- 停用成員後不能再記到他頭上 ---
    client.patch(f"/groups/{gid}/members/{ben_mid}", json={"status": "deactivated"}, headers=amy)
    blocked = client.post(
        f"/groups/{gid}/expenses",
        json={
            "payer_member_id": amy_mid,
            "amount": 100,
            "description": "搬走之後的帳",
            "spent_on": "2026-09-10",
            "participant_member_ids": [amy_mid, ben_mid],
        },
        headers=amy,
    )
    assert blocked.status_code == 400, blocked.text

    # 但他之前的未結欠款照算
    debts = client.get(f"/groups/{gid}/balance", headers=amy).json()
    assert debts == [{"from_member_id": amy_mid, "to_member_id": ben_mid, "amount": 200}], debts

    # --- 付款確認：只有收款人能按，按過就不能復原結算（停用的 ben 也能收錢）---
    s = client.post(
        f"/groups/{gid}/settlements", json={"expense_ids": [e2["id"]]}, headers=amy
    ).json()
    [t] = s["transfers"]  # amy 欠 ben 200
    paid_url = f"/groups/{gid}/settlements/{s['id']}/transfers/{t['id']}/paid"
    assert client.post(paid_url, headers=amy).status_code == 403, "付款人不能自己確認"
    r = client.post(paid_url, headers=ben)
    assert r.status_code == 200, r.text
    assert r.json()["transfers"][0]["paid_at"] is not None
    assert client.post(paid_url, headers=ben).status_code == 409, "不能重複確認"
    assert client.delete(f"/groups/{gid}/settlements/{s['id']}", headers=amy).status_code == 409

    # --- 只有管理員能把人移出群組 ---
    # 移出前就存在、仍在 7 天內的連結（例如 ben 當初加入用的那種）
    old_link = client.post(f"/groups/{gid}/invites", headers=amy).json()["token"]
    assert client.post(f"/invites/{old_link}/join", headers=cindy).status_code == 200
    assert client.patch(
        f"/groups/{gid}/members/{amy_mid}", json={"status": "removed"}, headers=ben
    ).status_code == 403
    assert client.patch(
        f"/groups/{gid}/members/{ben_mid}", json={"status": "removed"}, headers=amy
    ).status_code == 200
    assert client.get(f"/groups/{gid}", headers=ben).status_code == 404, "移出後看不到群組"

    # 一般成員不能把被移出的人改回來，否則等於繞過「移出只限管理員」
    for status in ("active", "deactivated"):
        assert client.patch(
            f"/groups/{gid}/members/{ben_mid}", json={"status": status}, headers=cindy
        ).status_code == 403
    # 被移出的人也不能拿移出前的舊連結自己回來
    assert client.post(f"/invites/{old_link}/join", headers=ben).status_code == 403
    assert client.get(f"/groups/{gid}", headers=ben).status_code == 404, "仍然看不到群組"

    # 停用的人用舊連結回來不受影響（停用／啟用本來就任何人都可以）
    cindy_mid = client.get(f"/groups/{gid}", headers=cindy).json()["my_member_id"]
    assert client.patch(
        f"/groups/{gid}/members/{cindy_mid}", json={"status": "deactivated"}, headers=amy
    ).status_code == 200
    rejoined = client.post(f"/invites/{old_link}/join", headers=cindy).json()
    assert [m["status"] for m in rejoined["members"] if m["id"] == cindy_mid] == ["active"]

    # 移出之後重新邀請，才能回到群組，舊紀錄沿用同一個成員身分
    new_link = client.post(f"/groups/{gid}/invites", headers=cindy).json()["token"]
    back = client.post(f"/invites/{new_link}/join", headers=ben)
    assert back.status_code == 200, back.text
    assert back.json()["my_member_id"] == ben_mid

    print("test_api.py 全部檢查通過")


def verify_milestone_4() -> None:
    # 1. Root health check & CORS preflight for Vercel deployment
    assert client.get("/").json() == {"status": "ok", "service": "HouseMate"}
    preflight = client.options(
        "/auth/login",
        headers={
            "Origin": "https://housemate-app.vercel.app",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "authorization,content-type",
        },
    )
    assert preflight.status_code == 200
    assert preflight.headers.get("access-control-allow-origin") == "https://housemate-app.vercel.app"

    # 2. SSE query-token fallback auth check (for cross-origin EventSource)
    u1 = auth("ms4alice")
    u2 = auth("ms4bob")
    u2_token = u2["Authorization"].split(" ", 1)[1]
    g = client.post("/groups", json={"name": "MS4 測試家"}, headers=u1).json()
    gid = g["id"]
    u1_mid = g["my_member_id"]
    inv = client.post(f"/groups/{gid}/invites", headers=u1).json()["token"]
    u2_mid = client.post(f"/invites/{inv}/join", headers=u2).json()["my_member_id"]
    # Invalid query token -> 401; valid query token for non-member -> 404 (token accepted cleanly)
    outsider = auth("ms4outsider")
    outsider_token = outsider["Authorization"].split(" ", 1)[1]
    assert client.get(f"/groups/{gid}/notifications/events?token=bad-jwt").status_code == 401
    assert client.get(f"/groups/{gid}/notifications/events?token={outsider_token}").status_code == 404

    # 3. LINE binding, webhook signature, and deduplicated push flow (mocking httpx.post)
    orig_secret = os.environ.get("LINE_CHANNEL_SECRET")
    orig_token = os.environ.get("LINE_CHANNEL_ACCESS_TOKEN")
    orig_cron = os.environ.get("CRON_SECRET")
    orig_post = httpx.post
    sent_calls = []

    class FakeResp:
        status_code = 200
        text = "{}"

    def fake_post(url, json=None, headers=None, timeout=None):
        sent_calls.append({"url": url, "json": json, "headers": headers})
        return FakeResp()

    secret = "test-line-channel-secret"
    os.environ["LINE_CHANNEL_SECRET"] = secret
    os.environ["LINE_CHANNEL_ACCESS_TOKEN"] = "test-line-access-token"
    os.environ["CRON_SECRET"] = "test-cron-secret"
    httpx.post = fake_post

    def sign(raw: bytes) -> str:
        return base64.b64encode(hmac.new(secret.encode("utf-8"), raw, hashlib.sha256).digest()).decode("ascii")

    try:
        # Initial status
        st = client.get("/line/status", headers=u2).json()
        assert st["bound"] is False and st["active_code"] is None

        # Generate bind code
        code_res = client.post("/line/bind-code", headers=u2)
        assert code_res.status_code == 200, code_res.text
        bind_code = code_res.json()["code"]
        assert bind_code.startswith("BIND-")

        # Reject invalid webhook signature
        bad_payload = json.dumps({"events": []}).encode("utf-8")
        assert client.post("/line/webhook", content=bad_payload, headers={"X-Line-Signature": "invalid"}).status_code == 401

        # Follow event replies welcome
        follow_body = json.dumps({
            "events": [{"type": "follow", "replyToken": "rt-follow", "source": {"type": "user", "userId": "U_BOB_LINE"}}]
        }).encode("utf-8")
        assert client.post(
            "/line/webhook",
            content=follow_body,
            headers={"X-Line-Signature": sign(follow_body), "Content-Type": "application/json"},
        ).status_code == 200
        assert any(c["url"].endswith("/reply") and "綁定碼" in c["json"]["messages"][0]["text"] for c in sent_calls)

        # Bind code message binds Bob's account
        sent_calls.clear()
        msg_body = json.dumps({
            "events": [{
                "type": "message",
                "replyToken": "rt-bind",
                "source": {"type": "user", "userId": "U_BOB_LINE"},
                "message": {"type": "text", "text": f"  {bind_code.lower()}  "},
            }]
        }).encode("utf-8")
        assert client.post(
            "/line/webhook",
            content=msg_body,
            headers={"X-Line-Signature": sign(msg_body), "Content-Type": "application/json"},
        ).status_code == 200
        assert client.get("/line/status", headers=u2).json()["bound"] is True
        assert any(c["url"].endswith("/reply") and "綁定成功" in c["json"]["messages"][0]["text"] for c in sent_calls)

        # Reusing same bind code must fail gracefully
        sent_calls.clear()
        assert client.post(
            "/line/webhook",
            content=msg_body,
            headers={"X-Line-Signature": sign(msg_body), "Content-Type": "application/json"},
        ).status_code == 200
        assert any(c["url"].endswith("/reply") and "無效或已過期" in c["json"]["messages"][0]["text"] for c in sent_calls)

        # Creating expense due tomorrow pushes expense_created once to Bob
        sent_calls.clear()
        today = now().astimezone(TAIPEI).date()
        exp = client.post(
            f"/groups/{gid}/expenses",
            json={
                "payer_member_id": u1_mid,
                "amount": 400,
                "description": "MS4 LINE 推播水電費",
                "spent_on": str(today),
                "due_on": str(today + timedelta(days=1)),
                "participant_member_ids": [u1_mid, u2_mid],
            },
            headers=u1,
        )
        assert exp.status_code == 200, exp.text
        pushes = [c for c in sent_calls if c["url"].endswith("/push")]
        assert len(pushes) == 1 and pushes[0]["json"]["to"] == "U_BOB_LINE"
        assert "MS4 LINE 推播水電費" in pushes[0]["json"]["messages"][0]["text"]

        # Opening inbox generates expense_due once; calling inbox + cron dispatch again must NOT duplicate
        sent_calls.clear()
        assert client.get(f"/groups/{gid}/notifications", headers=u2).status_code == 200
        due_pushes = [c for c in sent_calls if c["url"].endswith("/push")]
        assert len(due_pushes) == 1 and "繳款期限" in due_pushes[0]["json"]["messages"][0]["text"]

        sent_calls.clear()
        assert client.get(f"/groups/{gid}/notifications", headers=u2).status_code == 200
        assert client.post("/line/reminders/dispatch", headers={"X-Cron-Secret": "test-cron-secret"}).status_code == 200
        assert [c for c in sent_calls if c["url"].endswith("/push")] == []

        # Settlement pushes settlement_created once, and cron/inbox pushes transfer_due once
        sent_calls.clear()
        s = client.post(f"/groups/{gid}/settlements", json={"expense_ids": [exp.json()["id"]]}, headers=u1)
        assert s.status_code == 200, s.text
        settle_pushes = [c for c in sent_calls if c["url"].endswith("/push")]
        assert len(settle_pushes) == 1 and "結算了 1 筆支出" in settle_pushes[0]["json"]["messages"][0]["text"]

        sent_calls.clear()
        dispatch_res = client.post("/line/reminders/dispatch", headers={"X-Cron-Secret": "test-cron-secret"})
        assert dispatch_res.status_code == 200
        transfer_pushes = [c for c in sent_calls if c["url"].endswith("/push")]
        assert len(transfer_pushes) == 1 and "NT$ 200" in transfer_pushes[0]["json"]["messages"][0]["text"]

        # Uncovered garbage schedule + volunteer + cancel volunteer LINE pushes
        sent_calls.clear()
        future_time = now() + timedelta(days=5)
        truck = client.post(
            f"/groups/{gid}/garbage-schedules",
            json={"arrives_at": future_time.isoformat(), "location": "MS4 巷口"},
            headers=u1,
        )
        assert truck.status_code == 201, truck.text
        assert client.post("/line/reminders/dispatch", headers={"X-Cron-Secret": "test-cron-secret"}).status_code == 200
        assert any("MS4 巷口" in c["json"]["messages"][0]["text"] for c in sent_calls if c["url"].endswith("/push"))

        # Alice volunteers -> Bob gets volunteered push; Alice cancels -> Bob gets uncovered push
        sent_calls.clear()
        vol = client.post(
            f"/groups/{gid}/garbage-schedules/{truck.json()['id']}/volunteer",
            json={"arrives_at": future_time.isoformat(), "location": "MS4 巷口"},
            headers=u1,
        )
        assert vol.status_code == 201, vol.text
        vol_pushes = [c for c in sent_calls if c["url"].endswith("/push")]
        assert len(vol_pushes) == 1 and "已承接" in vol_pushes[0]["json"]["messages"][0]["text"]

        sent_calls.clear()
        assert client.delete(
            f"/groups/{gid}/garbage-schedules/{truck.json()['id']}/volunteer/{vol.json()['id']}",
            headers=u1,
        ).status_code == 204
        cancel_pushes = [c for c in sent_calls if c["url"].endswith("/push")]
        assert len(cancel_pushes) == 1 and "沒有室友有空" in cancel_pushes[0]["json"]["messages"][0]["text"]

        # Unbind stops future LINE pushes
        assert client.delete("/line/binding", headers=u2).json()["bound"] is False
        sent_calls.clear()
        client.post(
            f"/groups/{gid}/expenses",
            json={
                "payer_member_id": u1_mid,
                "amount": 100,
                "description": "解綁後不應推播",
                "spent_on": str(today),
                "participant_member_ids": [u1_mid, u2_mid],
            },
            headers=u1,
        )
        assert [c for c in sent_calls if c["url"].endswith("/push")] == []
        assert u2_token  # keep variable referenced cleanly
    finally:
        httpx.post = orig_post
        for key, val in (
            ("LINE_CHANNEL_SECRET", orig_secret),
            ("LINE_CHANNEL_ACCESS_TOKEN", orig_token),
            ("CRON_SECRET", orig_cron),
        ):
            if val is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = val

    print("MS4 部署相容性、LINE 綁定、Webhook 與推播去重檢查通過")


if __name__ == "__main__":
    main()
    verify_milestone_3()
    verify_milestone_4()
