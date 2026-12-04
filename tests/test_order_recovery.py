"""开单崩溃恢复测试：订单入库与任务回执是两个事务，进程在两者之间退出后，
重启重放同一任务不得多开单（自动编号）或误报重号（手填单号）。"""
from __future__ import annotations

import json
import sqlite3

import pytest

from app.db import connect, init_db, now_ms, now_text
from app.services import handle_create_order
from tests.test_queue_http import _post_order


def _job_uuid_from(resp) -> str:
    return resp.headers["Location"].rstrip("/").split("/jobs/")[1]


def _crash_after_order_commit(db_path, job_uuid: str) -> None:
    """模拟 worker 掉电窗口：领取任务 -> 订单事务提交 -> 回执未写进程退出。"""
    con = connect(db_path)
    try:
        cur = con.execute(
            "UPDATE jobs SET status='running', started_at=?, started_ms=? "
            "WHERE job_uuid=? AND status='queued'",
            (now_text(), now_ms(), job_uuid),
        )
        assert cur.rowcount == 1
        con.commit()
        job = con.execute("SELECT * FROM jobs WHERE job_uuid=?", (job_uuid,)).fetchone()
    finally:
        con.close()
    payload = json.loads(job["payload"])
    handle_create_order(db_path, payload, job)  # 订单已 COMMIT；此后不回写 jobs 表


def _crash_before_order_commit(db_path, job_uuid: str) -> None:
    """模拟领取后、开单事务提交前掉电：任务停在 running，订单未入库。"""
    con = connect(db_path)
    try:
        con.execute(
            "UPDATE jobs SET status='running', started_at=?, started_ms=? "
            "WHERE job_uuid=? AND status='queued'",
            (now_text(), now_ms(), job_uuid),
        )
        con.commit()
    finally:
        con.close()


def _restart_and_drain(app) -> None:
    """模拟进程重启：残留 running 重置为 queued 并恢复队列，worker 串行处理。"""
    app.queue._recover_pending()
    app.queue.drain()


def _orders_of(db_path, customer: str):
    con = connect(db_path)
    try:
        return con.execute(
            "SELECT * FROM orders WHERE customer_name=? ORDER BY id", (customer,)
        ).fetchall()
    finally:
        con.close()


def _items_of(db_path, order_id: int):
    con = connect(db_path)
    try:
        return con.execute(
            "SELECT * FROM order_items WHERE order_id=? ORDER BY line_no", (order_id,)
        ).fetchall()
    finally:
        con.close()


# ------------------------------------------------------------ 入库后中断（核心 bug 场景）

def test_restart_after_commit_auto_number_keeps_single_order(client, app, paths):
    """自动编号：订单已入库、回执未写时退出 → 重启后原任务页成功，只开一单。"""
    _, db_path, _ = paths
    resp = _post_order(client, customer="断点客户-自动",
                       items=[("矿泉水", "S1", "3", "2.00"), ("面包", "S2", "1", "8.50")])
    uuid = _job_uuid_from(resp)

    _crash_after_order_commit(db_path, uuid)
    _restart_and_drain(app)

    job = client.get(f"/jobs/{uuid}/status").get_json()["job"]
    assert job["status"] == "succeeded", job["error"]
    result = job["result_obj"]
    assert result["recovered"] == 1  # 走了恢复回执路径
    assert result["order_no"].startswith("C")
    assert result["item_count"] == 2

    orders = _orders_of(db_path, "断点客户-自动")
    assert len(orders) == 1, "同一次提交只能产生一张订单"
    assert orders[0]["order_no"] == result["order_no"]  # 保留原单号
    assert orders[0]["job_uuid"] == uuid
    assert len(_items_of(db_path, orders[0]["id"])) == 2  # 明细完整

    # 原任务页直接渲染成功结果与详情链接
    page = client.get(f"/jobs/{uuid}")
    assert page.status_code == 200
    html = page.get_data(as_text=True)
    assert result["order_no"] in html and f"/orders/{orders[0]['id']}" in html
    detail = client.get(f"/orders/{orders[0]['id']}")
    assert detail.status_code == 200 and "矿泉水" in detail.get_data(as_text=True)


def test_restart_after_commit_manual_number_not_false_conflict(client, app, paths):
    """手填单号：入库后中断 → 重启重放不再误报重号，保留原单号。"""
    _, db_path, _ = paths
    resp = _post_order(client, order_no="CRASH-M1", customer="断点客户-手填")
    uuid = _job_uuid_from(resp)

    _crash_after_order_commit(db_path, uuid)
    _restart_and_drain(app)

    job = client.get(f"/jobs/{uuid}/status").get_json()["job"]
    assert job["status"] == "succeeded", job["error"]
    assert job["result_obj"]["order_no"] == "CRASH-M1"
    assert job["result_obj"]["recovered"] == 1

    orders = _orders_of(db_path, "断点客户-手填")
    assert len(orders) == 1 and orders[0]["order_no"] == "CRASH-M1"


# ------------------------------------------------------------ 入库前中断

def test_restart_while_queued_creates_order_once(client, app, paths):
    """任务还在队列里（未入库）时退出 → 重启后继续开单，恰好一张。"""
    _, db_path, _ = paths
    resp = _post_order(client, customer="排队中掉电客户")
    uuid = _job_uuid_from(resp)
    assert client.get(f"/jobs/{uuid}/status").get_json()["job"]["status"] == "queued"

    _restart_and_drain(app)  # 重启：queued 任务被恢复并执行

    job = client.get(f"/jobs/{uuid}/status").get_json()["job"]
    assert job["status"] == "succeeded", job["error"]
    assert "recovered" not in job["result_obj"]  # 正常开单，非恢复路径
    assert len(_orders_of(db_path, "排队中掉电客户")) == 1


def test_restart_while_running_before_commit_creates_order_once(client, app, paths):
    """任务已领取但订单未提交时退出 → 重启后继续开单，恰好一张。"""
    _, db_path, _ = paths
    resp = _post_order(client, customer="领取后掉电客户")
    uuid = _job_uuid_from(resp)

    _crash_before_order_commit(db_path, uuid)
    _restart_and_drain(app)

    job = client.get(f"/jobs/{uuid}/status").get_json()["job"]
    assert job["status"] == "succeeded", job["error"]
    orders = _orders_of(db_path, "领取后掉电客户")
    assert len(orders) == 1
    assert orders[0]["job_uuid"] == uuid


# ------------------------------------------------------------ 幂等边界

def test_same_content_submitted_twice_creates_two_orders(client, app, paths):
    """相同内容分两次提交（两个任务）→ 各开一单，单号互不相同。"""
    _, db_path, _ = paths
    items = [("同款商品", "DUP-SKU", "2", "7.50")]
    u1 = _job_uuid_from(_post_order(client, customer="重复提交客户", items=items))
    u2 = _job_uuid_from(_post_order(client, customer="重复提交客户", items=items))
    assert u1 != u2
    app.queue.drain()

    j1 = client.get(f"/jobs/{u1}/status").get_json()["job"]
    j2 = client.get(f"/jobs/{u2}/status").get_json()["job"]
    assert j1["status"] == j2["status"] == "succeeded"
    no1, no2 = j1["result_obj"]["order_no"], j2["result_obj"]["order_no"]
    assert no1 != no2
    assert len(_orders_of(db_path, "重复提交客户")) == 2


def test_manual_number_taken_by_other_order_still_conflicts(client, app, paths):
    """手填单号被其他订单（别的任务/非任务来源）真正占用 → 仍提示重号。"""
    _, db_path, _ = paths
    u1 = _job_uuid_from(_post_order(client, order_no="REAL-DUP", customer="在先客户"))
    app.queue.drain()
    assert client.get(f"/jobs/{u1}/status").get_json()["job"]["status"] == "succeeded"

    # 另一任务用同一手填单号 → 失败
    u2 = _job_uuid_from(_post_order(client, order_no="REAL-DUP", customer="后来客户"))
    app.queue.drain()
    j2 = client.get(f"/jobs/{u2}/status").get_json()["job"]
    assert j2["status"] == "failed" and "已存在" in j2["error"]

    # 无任务来源的订单（如合库迁入/种子，job_uuid 为 NULL）占用 → 同样失败
    con = connect(db_path)
    try:
        con.execute(
            """INSERT INTO orders(order_no, store_code, store_name, source, status,
                                  customer_name, total_amount, item_count, occurred_at, created_at)
               VALUES ('MERGED-DUP', 'ST-X', '门店X', 'merged', '已迁入', '迁入客户', 0, 0, '', ?)""",
            (now_text(),),
        )
        con.commit()
    finally:
        con.close()
    u3 = _job_uuid_from(_post_order(client, order_no="MERGED-DUP", customer="撞迁入单客户"))
    app.queue.drain()
    j3 = client.get(f"/jobs/{u3}/status").get_json()["job"]
    assert j3["status"] == "failed" and "已存在" in j3["error"]

    con = connect(db_path)
    try:
        assert con.execute("SELECT COUNT(*) c FROM orders WHERE order_no='REAL-DUP'").fetchone()["c"] == 1
        assert con.execute("SELECT COUNT(*) c FROM orders WHERE order_no='MERGED-DUP'").fetchone()["c"] == 1
    finally:
        con.close()


def test_recovered_job_replay_is_noop_when_already_succeeded(client, app, paths):
    """恢复完成后再重复 process 同一任务：直接返回，不再开单。"""
    _, db_path, _ = paths
    resp = _post_order(client, customer="幂等重放客户")
    uuid = _job_uuid_from(resp)
    app.queue.drain()
    assert client.get(f"/jobs/{uuid}/status").get_json()["job"]["status"] == "succeeded"

    app.queue.process(uuid)  # 终态任务重放
    assert len(_orders_of(db_path, "幂等重放客户")) == 1


# ------------------------------------------------------------ 老库迁移

def test_init_db_migrates_legacy_orders_table(tmp_path):
    """老库（orders 无 job_uuid）启动时自动补列加索引，既有数据保留。"""
    db_path = tmp_path / "legacy.db"
    con = sqlite3.connect(str(db_path))
    con.execute(
        """CREATE TABLE orders(
               id INTEGER PRIMARY KEY AUTOINCREMENT, order_no TEXT NOT NULL UNIQUE,
               store_code TEXT, store_name TEXT NOT NULL DEFAULT '',
               original_order_no TEXT, source TEXT NOT NULL DEFAULT 'central',
               status TEXT NOT NULL DEFAULT '已确认', customer_name TEXT NOT NULL DEFAULT '',
               contact TEXT NOT NULL DEFAULT '', remark TEXT NOT NULL DEFAULT '',
               total_amount REAL NOT NULL DEFAULT 0, item_count INTEGER NOT NULL DEFAULT 0,
               occurred_at TEXT NOT NULL DEFAULT '', batch_id INTEGER, created_at TEXT NOT NULL)"""
    )
    con.execute("INSERT INTO orders(order_no, customer_name, created_at) VALUES ('LEGACY-1', '老单', '2026-01-01 00:00:00')")
    con.commit()
    con.close()

    init_db(db_path)  # 应用启动迁移

    con = connect(db_path)
    try:
        cols = {r["name"] for r in con.execute("PRAGMA table_info(orders)")}
        assert "job_uuid" in cols
        row = con.execute("SELECT order_no, job_uuid FROM orders WHERE order_no='LEGACY-1'").fetchone()
        assert row is not None and row["job_uuid"] is None
        indexes = {r["name"] for r in con.execute("PRAGMA index_list(orders)")}
        assert "idx_orders_job_uuid" in indexes
        # 唯一索引生效：两个订单不允许同一任务 UUID
        con.execute(
            "INSERT INTO orders(order_no, customer_name, job_uuid, created_at) VALUES ('N1','a','ju-1','t')"
        )
        with pytest.raises(sqlite3.IntegrityError):
            con.execute(
                "INSERT INTO orders(order_no, customer_name, job_uuid, created_at) VALUES ('N2','b','ju-1','t')"
            )
        con.rollback()
    finally:
        con.close()


def test_fresh_db_has_job_uuid_schema(paths):
    """新库直接带 job_uuid 列与唯一索引。"""
    _, db_path, _ = paths
    init_db(db_path)
    con = connect(db_path)
    try:
        cols = {r["name"] for r in con.execute("PRAGMA table_info(orders)")}
        assert "job_uuid" in cols
        indexes = {r["name"] for r in con.execute("PRAGMA index_list(orders)")}
        assert "idx_orders_job_uuid" in indexes
    finally:
        con.close()
