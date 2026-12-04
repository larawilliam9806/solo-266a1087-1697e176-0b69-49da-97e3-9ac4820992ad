#!/usr/bin/env python3
"""开单崩溃恢复演示/自测：用真实 gunicorn 进程 + SIGKILL/故障注入模拟服务退出，验证：

  A. 任务还在队列（未入库）时杀掉服务 → 重启后继续开单，恰好一张订单；
  B. 订单已提交、任务回执未写时掉电（QUEUE_CRASH_POINT=after_handler 故障注入）
     → 重启后原任务页成功、保留原单号与详情链接、不多开单（自动编号 + 手填单号各一次）；
  C. 任务已领取、开单事务未提交时掉电（before_handler）→ 重启后继续开单，恰好一张；
  D. 相同内容分两次提交自动编号订单 → 各开一单；
  E. 手填单号确实被其他订单占用 → 任务仍失败并提示重号。

用法：python scripts/crash_recovery_demo.py
"""
from __future__ import annotations

import json
import os
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import requests

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))


class Report:
    def __init__(self) -> None:
        self.checks: list[dict] = []

    def check(self, name: str, ok: bool, detail: str = "") -> bool:
        self.checks.append({"name": name, "ok": bool(ok), "detail": detail})
        print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""), flush=True)
        return bool(ok)

    @property
    def passed(self) -> bool:
        return all(c["ok"] for c in self.checks)


def free_port() -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def start_server(workdir: Path, extra_env: dict[str, str] | None = None):
    """拉起真实 gunicorn（独立进程组，便于整组 SIGKILL 模拟掉电）。"""
    data_dir = workdir / "data"
    upload_dir = workdir / "uploads"
    data_dir.mkdir(parents=True, exist_ok=True)
    upload_dir.mkdir(parents=True, exist_ok=True)
    env = os.environ.copy()
    env.update({
        "CENTRAL_DB": str(data_dir / "central.db"),
        "UPLOAD_DIR": str(upload_dir),
        "SEED_DEMO": "0",
        "RUN_QUEUE_WORKER": "1",
        "PYTHONPATH": str(REPO),
        "TZ": "Asia/Shanghai",
    })
    env.pop("QUEUE_CRASH_POINT", None)
    if extra_env:
        env.update(extra_env)
    port = free_port()
    log_name = f"server-{port}.log"
    log_fh = open(workdir / log_name, "wb")  # noqa: SIM115 - 子进程日志，finally 中关闭
    proc = subprocess.Popen(
        [sys.executable, "-m", "gunicorn", "-w", "1", "-k", "gthread", "--threads", "8",
         "-b", f"127.0.0.1:{port}", "--timeout", "120", "wsgi:app"],
        cwd=str(REPO), env=env, stdout=log_fh, stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    base = f"http://127.0.0.1:{port}"
    t0 = time.time()
    while time.time() - t0 < 60:
        if proc.poll() is not None:
            raise RuntimeError(f"server exited early: {proc.returncode}")
        try:
            if requests.get(f"{base}/api/health", timeout=3).json().get("ok"):
                return proc, base, log_fh
        except requests.RequestException:
            pass
        time.sleep(0.4)
    raise TimeoutError("server not healthy")


def kill_server(proc: subprocess.Popen, log_fh, hard: bool = True) -> None:
    """整组杀掉（模拟掉电）；失败时退化为 terminate。"""
    if proc.poll() is None:
        try:
            if hard:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            else:
                proc.terminate()
        except ProcessLookupError:
            pass
    try:
        proc.wait(timeout=15)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=10)
    log_fh.close()


def post_order(base: str, *, customer: str, order_no: str = "", items: list[tuple] | None = None) -> str:
    items = items or [("演示商品", "SKU-1", "1", "10.00")]
    data: list[tuple[str, str]] = [
        ("order_no", order_no), ("customer_name", customer),
        ("contact", "13800000000"), ("remark", "crash-demo"),
    ]
    for name, sku, qty, price in items:
        data += [("item_product_name", name), ("item_sku", sku),
                 ("item_quantity", str(qty)), ("item_unit_price", str(price))]
    r = requests.post(f"{base}/orders", data=data, allow_redirects=False, timeout=60)
    if r.status_code not in (302, 303):
        raise AssertionError(f"create order -> {r.status_code}: {r.text[:300]}")
    return r.headers["Location"].rstrip("/").split("/jobs/")[1]


def wait_job(base: str, uuid_: str, timeout: float = 60) -> dict:
    t0 = time.time()
    last = None
    while time.time() - t0 < timeout:
        last = requests.get(f"{base}/jobs/{uuid_}/status", timeout=10).json()["job"]
        if last["status"] in ("succeeded", "failed"):
            return last
        time.sleep(0.2)
    raise TimeoutError(f"job {uuid_} not finished: {last}")


def db_rows(db_path: Path, sql: str, params: tuple = ()) -> list[tuple]:
    con = sqlite3.connect(str(db_path))
    try:
        return con.execute(sql, params).fetchall()
    finally:
        con.close()


def wait_db(db_path: Path, sql: str, params: tuple = (), timeout: float = 30) -> list[tuple]:
    """轮询直到查询有结果（用于检测崩溃窗口的落库状态）。"""
    t0 = time.time()
    while time.time() - t0 < timeout:
        rows = db_rows(db_path, sql, params)
        if rows:
            return rows
        time.sleep(0.1)
    raise TimeoutError(f"no rows for: {sql} {params}")


def main() -> int:
    rep = Report()
    workdir = Path(tempfile.mkdtemp(prefix="crash-recovery-"))
    db_path = workdir / "data" / "central.db"
    print(f"workdir: {workdir}", flush=True)
    proc = None
    log_fh = None
    base = ""

    def restart(extra_env: dict[str, str] | None = None):
        nonlocal proc, log_fh, base
        if proc is not None:
            kill_server(proc, log_fh)
        proc, base, log_fh = start_server(workdir, extra_env)
        print(f"  server up: {base} env={extra_env or {}}", flush=True)

    try:
        # ------------------------------------------------ A. 未入库（排队中）中断
        restart({"RUN_QUEUE_WORKER": "0"})  # 先不跑 worker，任务停在 queued
        uuid_a = post_order(base, customer="排队中掉电", items=[("商品A", "A-1", "2", "3.50")])
        rep.check("A. 提交后任务处于 queued（尚未开单）",
                  requests.get(f"{base}/jobs/{uuid_a}/status", timeout=10).json()["job"]["status"] == "queued", "")
        kill_server(proc, log_fh)  # 模拟掉电
        proc = None
        restart()  # 重启：恢复队列，继续开单
        job_a = wait_job(base, uuid_a)
        rows_a = db_rows(db_path, "SELECT order_no FROM orders WHERE customer_name='排队中掉电'")
        rep.check("A. 重启后原任务成功且只开一单（未入库中断）",
                  job_a["status"] == "succeeded" and len(rows_a) == 1
                  and rows_a[0][0] == job_a["result_obj"]["order_no"],
                  f"status={job_a['status']} orders={rows_a}")

        # ------------------------------------------------ B1. 入库后掉电：自动编号
        restart({"QUEUE_CRASH_POINT": "after_handler"})
        uuid_b = post_order(base, customer="入库后掉电-自动",
                            items=[("矿泉水", "S1", "3", "2.00"), ("面包", "S2", "1", "8.50")])
        # 等订单落库而回执未写（worker 已 os._exit）
        wait_db(db_path, "SELECT order_no FROM orders WHERE job_uuid=?", (uuid_b,))
        time.sleep(0.5)
        crashed_state = db_rows(db_path, "SELECT status FROM jobs WHERE job_uuid=?", (uuid_b,))[0][0]
        order_no_b = db_rows(db_path, "SELECT order_no FROM orders WHERE job_uuid=?", (uuid_b,))[0][0]
        rep.check("B1. 掉电瞬间：订单已入库、任务回执未写（running/queued）",
                  crashed_state in ("running", "queued"),
                  f"job_status={crashed_state} order_no={order_no_b}")
        kill_server(proc, log_fh)
        proc = None
        restart()  # 重启恢复
        job_b = wait_job(base, uuid_b)
        res_b = job_b["result_obj"]
        orders_b = db_rows(db_path, "SELECT id, order_no FROM orders WHERE customer_name='入库后掉电-自动'")
        items_b = db_rows(db_path, "SELECT COUNT(*) FROM order_items WHERE order_id=?", (orders_b[0][0],))[0][0]
        rep.check("B1. 自动编号：重启后原任务成功、保留原单号、只开一单",
                  job_b["status"] == "succeeded" and res_b.get("order_no") == order_no_b
                  and len(orders_b) == 1 and res_b.get("recovered") == 1,
                  f"job={job_b['status']} no={res_b.get('order_no')} orders={len(orders_b)} recovered={res_b.get('recovered')}")
        rep.check("B1. 订单明细完整（2 条）", items_b == 2, f"items={items_b}")
        page_b = requests.get(f"{base}/jobs/{uuid_b}", timeout=10).text
        rep.check("B1. 原任务页显示原单号、详情链接与恢复提示",
                  order_no_b in page_b and f"/orders/{orders_b[0][0]}" in page_b and "未重复开单" in page_b, "")
        page_detail = requests.get(f"{base}/orders/{orders_b[0][0]}", timeout=10).text
        rep.check("B1. 订单详情页可见完整明细", "矿泉水" in page_detail and "面包" in page_detail, "")

        # ------------------------------------------------ B2. 入库后掉电：手填单号
        restart({"QUEUE_CRASH_POINT": "after_handler"})
        uuid_c = post_order(base, customer="入库后掉电-手填", order_no="CRASH-M1")
        wait_db(db_path, "SELECT order_no FROM orders WHERE job_uuid=?", (uuid_c,))
        time.sleep(0.5)
        kill_server(proc, log_fh)
        proc = None
        restart()
        job_c = wait_job(base, uuid_c)
        orders_c = db_rows(db_path, "SELECT order_no FROM orders WHERE order_no='CRASH-M1'")
        rep.check("B2. 手填单号：重启后任务成功（不再误报重号）、只开一单",
                  job_c["status"] == "succeeded" and job_c["result_obj"].get("order_no") == "CRASH-M1"
                  and len(orders_c) == 1,
                  f"job={job_c['status']} err={job_c.get('error', '')[:60]} orders={len(orders_c)}")

        # ------------------------------------------------ C. 领取后、提交前掉电
        restart({"QUEUE_CRASH_POINT": "before_handler"})
        uuid_d = post_order(base, customer="领取后掉电")
        wait_db(db_path, "SELECT status FROM jobs WHERE job_uuid=? AND status='running'", (uuid_d,))
        time.sleep(0.5)
        no_order_yet = not db_rows(db_path, "SELECT 1 FROM orders WHERE job_uuid=?", (uuid_d,))
        kill_server(proc, log_fh)
        proc = None
        restart()
        job_d = wait_job(base, uuid_d)
        orders_d = db_rows(db_path, "SELECT order_no FROM orders WHERE customer_name='领取后掉电'")
        rep.check("C. 领取后提交前掉电：重启后继续开单且只开一单",
                  no_order_yet and job_d["status"] == "succeeded" and len(orders_d) == 1,
                  f"no_order_at_crash={no_order_yet} job={job_d['status']} orders={len(orders_d)}")

        # ------------------------------------------------ D. 相同内容两次提交
        same_items = [("同款商品", "SAME-1", "2", "7.50")]
        uuid_e1 = post_order(base, customer="重复提交", items=same_items)
        uuid_e2 = post_order(base, customer="重复提交", items=same_items)
        j_e1, j_e2 = wait_job(base, uuid_e1), wait_job(base, uuid_e2)
        no_e1 = j_e1["result_obj"].get("order_no")
        no_e2 = j_e2["result_obj"].get("order_no")
        orders_e = db_rows(db_path, "SELECT COUNT(*) FROM orders WHERE customer_name='重复提交'")[0][0]
        rep.check("D. 相同内容分两次提交：各开一单、单号不同",
                  j_e1["status"] == j_e2["status"] == "succeeded"
                  and no_e1 != no_e2 and orders_e == 2,
                  f"no1={no_e1} no2={no_e2} orders={orders_e}")

        # ------------------------------------------------ E. 真实重号仍报错
        uuid_f = post_order(base, customer="真实重号", order_no="CRASH-M1")
        job_f = wait_job(base, uuid_f)
        still_one = db_rows(db_path, "SELECT COUNT(*) FROM orders WHERE order_no='CRASH-M1'")[0][0]
        rep.check("E. 手填单号确实被占用：任务失败提示重号且未写入",
                  job_f["status"] == "failed" and "已存在" in job_f.get("error", "") and still_one == 1,
                  f"status={job_f['status']} err={job_f.get('error', '')[:60]} orders_CRASH-M1={still_one}")

        # ------------------------------------------------ 收尾：库完整性
        integ = db_rows(db_path, "PRAGMA integrity_check")[0][0]
        dup = db_rows(db_path, "SELECT COUNT(*) FROM (SELECT order_no FROM orders GROUP BY order_no HAVING COUNT(*)>1)")[0][0]
        rep.check("收尾：integrity_check=ok 且无重复单号", integ == "ok" and dup == 0,
                  f"integrity={integ} dup_nos={dup}")
    except Exception as exc:  # noqa: BLE001
        rep.check("演示脚本未发生异常", False, f"{type(exc).__name__}: {exc}")
        import traceback
        traceback.print_exc()
    finally:
        if proc is not None:
            kill_server(proc, log_fh)
        report_path = workdir / "crash-recovery-report.json"
        report_path.write_text(json.dumps(rep.checks, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\n报告 JSON: {report_path}", flush=True)

    passed = sum(1 for c in rep.checks if c["ok"])
    print(f"\n==== CRASH RECOVERY DEMO {passed}/{len(rep.checks)} checks "
          f"{'PASSED' if rep.passed else 'FAILED'} ====", flush=True)
    return 0 if rep.passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
