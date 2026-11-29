"""重算 / 领料 / 并发相关行为。"""

import os
import sqlite3
import sys
import threading
import time

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app as app_module
from app import create_app


def make_app(db_path):
    return create_app({"DATABASE": db_path, "TESTING": True})


@pytest.fixture()
def db_path(tmp_path):
    return str(tmp_path / "glaze.db")


@pytest.fixture()
def client(db_path):
    return make_app(db_path).test_client()


def make_barrel(c, total=1000, colorant=50, cap=2000, target=10):
    r = c.post("/api/barrel", json={
        "total_weight": total, "colorant_weight": colorant,
        "weight_cap": cap, "target_percent": target})
    assert r.status_code == 200, r.get_json()


def add_bag(c, code, w, col):
    r = c.post("/api/bags", json={"code": code, "total_weight": w, "colorant_weight": col})
    assert r.status_code == 200, r.get_json()


def plan(c, **kw):
    return c.post("/api/plan", json=kw)


def pick(c, plan_id=None):
    body = {} if plan_id is None else {"plan_id": plan_id}
    return c.post("/api/pick", json=body)


def report(c, item_id, total, colorant):
    return c.post("/api/report", json={
        "item_id": item_id, "actual_total": total, "actual_colorant": colorant})


def setup_demo(c):
    make_barrel(c)
    for code, w, col in [("X", 100, 40), ("Y", 200, 40), ("Z", 600, 110),
                         ("N1", 70, 5), ("N2", 30, 2), ("N3", 45, 7), ("N4", 10, 3)]:
        add_bag(c, code, w, col)


# ---------- 重算把旧方案未领袋算进去 ----------

def test_replan_includes_waiting_bags_so_not_falsely_unsolvable(client):
    # 初始方案：A（d=5000）单独配平，成为方案中待领袋。
    make_barrel(client)
    add_bag(client, "P1", 100, 45)   # d = 3500
    add_bag(client, "P2", 150, 0)    # d = -1500
    add_bag(client, "A", 100, 60)    # d = 5000 = need
    r = plan(client)
    assert r.get_json()["ok"] and r.get_json()["bag_codes"] == ["A"]

    # 新录一袋使袋目录变化；只看“在库袋”会无解，把未领的 A 算进来才有解。
    add_bag(client, "B", 100, 10)    # d = 0
    r = plan(client)
    body = r.get_json()
    assert r.status_code == 200 and body["ok"], body
    assert body["bag_codes"] == ["A"]
    assert body["added_weight"] == 100


def test_replan_prefers_light_waiting_bags_over_heavy_available_bag(client):
    make_barrel(client)
    add_bag(client, "Z", 600, 110)   # d = 5000，单独可配平但很重
    add_bag(client, "P1", 100, 45)   # d = 3500
    add_bag(client, "P2", 100, 25)   # d = 1500
    r = plan(client)
    assert r.get_json()["ok"] and r.get_json()["bag_codes"] == ["P1", "P2"]
    assert r.get_json()["added_weight"] == 200

    # 新录一袋后重算：旧方案未领的 P1/P2 仍在候选里，不能改选 600 克的 Z。
    add_bag(client, "X", 10, 1)      # d = 0
    r = plan(client)
    body = r.get_json()
    assert body["ok"] and body["bag_codes"] == ["P1", "P2"]
    assert body["added_weight"] == 200


# ---------- 有袋已领未报时不得换方案，原袋照常上报 ----------

def test_pending_blocks_replan_but_report_still_works(client):
    setup_demo(client)
    assert plan(client).get_json()["ok"]
    r = pick(client)
    assert r.status_code == 200 and r.get_json()["code"] == "X"
    item_id = r.get_json()["item_id"]

    # 待报：不得换方案
    r = plan(client)
    assert r.status_code == 409 and "待报" in r.get_json()["error"]
    # 原袋照常上报
    r = report(client, item_id, 100, 40)
    assert r.status_code == 200 and r.get_json()["duplicate"] is False


# ---------- 两个窗口：重算与领料的两种先后顺序 ----------

def test_two_windows_replan_first_then_stale_pick(client, db_path):
    setup_demo(client)
    r = plan(client)
    old_plan_id = r.get_json()["plan_id"]
    assert r.get_json()["bag_codes"] == ["X", "Y"]

    # 窗口 B 录袋并重算 -> 新方案号
    add_bag(client, "EXTRA", 50, 5)
    r = plan(client)
    new_plan_id = r.get_json()["plan_id"]
    assert r.get_json()["ok"] and new_plan_id != old_plan_id

    # 窗口 A 的旧页面仍带旧方案号点领料 -> 提示刷新，不能扣新方案的袋
    r = pick(client, old_plan_id)
    assert r.status_code == 409 and "刷新" in r.get_json()["error"]
    conn = sqlite3.connect(db_path)
    states = conn.execute(
        "SELECT state FROM plan_items WHERE plan_id = ?", (new_plan_id,)).fetchall()
    conn.close()
    assert states and all(s[0] == "waiting" for s in states)  # 新方案一袋未动

    # 新窗口按新方案领料正常
    r = pick(client, new_plan_id)
    assert r.status_code == 200 and r.get_json()["plan_id"] == new_plan_id


def test_two_windows_pick_first_then_replan(client):
    setup_demo(client)
    r = plan(client)
    plan_id = r.get_json()["plan_id"]
    assert r.get_json()["bag_codes"] == ["X", "Y"]

    # 窗口 A 先领走 X（带方案号）
    r = pick(client, plan_id)
    assert r.status_code == 200 and r.get_json()["code"] == "X"
    item_x = r.get_json()["item_id"]

    # 窗口 B 此时想换方案 -> 拒绝，方案与已领袋保持原样
    r = plan(client)
    assert r.status_code == 409 and "待报" in r.get_json()["error"]
    st = client.get("/api/state").get_json()
    assert st["plan"]["id"] == plan_id
    picked = [i for i in st["plan"]["items"] if i["state"] == "picked"]
    assert len(picked) == 1 and picked[0]["code"] == "X"

    # 窗口 A 上报后才可换方案；桶况只按实称入桶一次
    assert report(client, item_x, 100, 40).status_code == 200
    r = plan(client)
    body = r.get_json()
    assert body["ok"], body
    assert body["bag_codes"] == ["Y"]  # 已入桶的 X 不再参与
    r = pick(client, body["plan_id"])
    assert r.status_code == 200 and r.get_json()["code"] == "Y"
    assert report(client, r.get_json()["item_id"], 200, 40).status_code == 200

    st = client.get("/api/state").get_json()
    assert st["barrel"]["total_weight"] == 1300
    assert st["barrel"]["colorant_weight"] == 130
    assert [r["code"] for r in st["reported_log"]] == ["X", "Y"]


# ---------- 旧输入算出的结果不能生效 ----------

def test_stale_solve_result_discarded(client, db_path, monkeypatch):
    setup_demo(client)
    old_plan_id = plan(client).get_json()["plan_id"]

    # 换一个输入指纹，确保求解器真的被调用（而不是命中缓存）
    add_bag(client, "EXTRA", 50, 5)
    real = app_module.find_min_weight_subset
    calls = []

    def stale_solver(*args, **kwargs):
        calls.append(1)
        # 求解期间桶况被别处改动：这次结果基于旧输入，不应生效。
        conn = sqlite3.connect(db_path)
        conn.execute("UPDATE barrels SET total_weight = total_weight + 5")
        conn.commit()
        conn.close()
        return None  # 即便旧输入“确实无解”，也不能叫停领料/落方案

    monkeypatch.setattr(app_module, "find_min_weight_subset", stale_solver)
    r = plan(client)
    assert calls == [1]
    assert r.status_code == 409 and "作废" in r.get_json()["error"]
    assert r.get_json()["ok"] is False

    # 旧方案没有被换掉：仍是 active，且没有被标成无解/清空
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    row = conn.execute(
        "SELECT * FROM plans WHERE id = ?", (old_plan_id,)).fetchone()
    assert row["status"] == "active"
    plans = conn.execute("SELECT COUNT(*) FROM plans").fetchone()[0]
    conn.close()
    assert plans == 1
    # 没有把方案条目删掉
    st = client.get("/api/state").get_json()
    assert st["plan"] is not None and len(st["plan"]["items"]) == 2

    # 桶况真的变了：领料按现有规则拒领并提示重算（这是输入变化的正常校验）
    monkeypatch.setattr(app_module, "find_min_weight_subset", real)
    r = pick(client, old_plan_id)
    assert r.status_code == 409 and "重新计算" in r.get_json()["error"]
    # 重算后可以继续领料
    r = plan(client)
    assert r.get_json()["ok"], r.get_json()
    assert pick(client, r.get_json()["plan_id"]).status_code == 200


# ---------- 确实无解就停领；补录新袋后可再算；已入桶账不动 ----------

def test_no_solution_stops_picking_then_recovers(client):
    make_barrel(client)
    add_bag(client, "A", 100, 60)    # 初始 d = 5000，正好配平
    add_bag(client, "C", 50, 0)      # d = -500
    add_bag(client, "D", 10, 0)      # d = -100

    r = plan(client)
    assert r.get_json()["ok"] and r.get_json()["bag_codes"] == ["A"]
    r = pick(client)
    item_a = r.get_json()["item_id"]
    # 实称有偏差：入桶 100/40，桶变为 1100/90，还需 d=2000
    assert report(client, item_a, 100, 40).status_code == 200

    r = plan(client)
    body = r.get_json()
    assert r.status_code == 200 and body["ok"] is False and "无解" in body["error"]
    # 停领
    assert pick(client).status_code == 409

    # 已入桶的账没动
    st = client.get("/api/state").get_json()
    assert st["barrel"]["total_weight"] == 1100
    assert st["barrel"]["colorant_weight"] == 90
    assert [(r["code"], r["actual_total"], r["actual_colorant"]) for r in st["reported_log"]] \
        == [("A", 100, 40)]

    # 补录新袋 E（d = 4000-2000 = 2000）后可再算
    add_bag(client, "E", 200, 40)
    r = plan(client)
    body = r.get_json()
    assert body["ok"] and body["bag_codes"] == ["E"] and body["added_weight"] == 200
    r = pick(client, body["plan_id"])
    assert r.status_code == 200
    assert report(client, r.get_json()["item_id"], 200, 40).status_code == 200

    st = client.get("/api/state").get_json()
    assert st["barrel"]["total_weight"] == 1300
    assert st["barrel"]["colorant_weight"] == 130
    assert st["barrel"]["ratio_ok"] is True
    # 旧的已入桶账仍是原值
    log = {r["code"]: (r["actual_total"], r["actual_colorant"]) for r in st["reported_log"]}
    assert log == {"A": (100, 40), "E": (200, 40)}


# ---------- 并发 ----------

def test_concurrent_identical_replans_solve_once(db_path, monkeypatch):
    c = make_app(db_path).test_client()
    setup_demo(c)

    calls = []
    barrier = threading.Barrier(2)
    real = app_module.find_min_weight_subset

    def counting_solver(*args, **kwargs):
        calls.append(1)
        time.sleep(0.4)
        return real(*args, **kwargs)

    monkeypatch.setattr(app_module, "find_min_weight_subset", counting_solver)
    results = []

    def worker():
        cl = make_app(db_path).test_client()
        barrier.wait()
        r = cl.post("/api/plan", json={})
        results.append((r.status_code, r.get_json()))

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(5)

    assert len(calls) == 1, calls
    assert all(code == 200 and body["ok"] for code, body in results)
    conn = sqlite3.connect(db_path)
    n_plans = conn.execute("SELECT COUNT(*) FROM plans").fetchone()[0]
    conn.close()
    assert n_plans == 1


def test_state_does_not_wait_for_solve(db_path, monkeypatch):
    c = make_app(db_path).test_client()
    setup_demo(c)

    entered = threading.Event()
    release = threading.Event()
    real = app_module.find_min_weight_subset

    def blocking_solver(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        return real(*args, **kwargs)

    monkeypatch.setattr(app_module, "find_min_weight_subset", blocking_solver)
    plan_thread = threading.Thread(
        target=lambda: make_app(db_path).test_client().post("/api/plan", json={}))
    plan_thread.start()
    assert entered.wait(5)

    t0 = time.perf_counter()
    r = make_app(db_path).test_client().get("/api/state")
    elapsed = time.perf_counter() - t0
    assert r.status_code == 200
    assert elapsed < 1.0  # 求解仍在阻塞，查桶况不等它

    release.set()
    plan_thread.join(5)


def test_pick_waits_only_current_round_not_queued_replan(db_path, monkeypatch):
    c = make_app(db_path).test_client()
    setup_demo(c)  # 7 袋

    ev1 = threading.Event()
    ev2 = threading.Event()
    entered1 = threading.Event()
    entered2 = threading.Event()
    real = app_module.find_min_weight_subset

    def gated_solver(bags, *args, **kwargs):
        if len(bags) == 7:
            entered1.set()
            assert ev1.wait(10)
        else:
            entered2.set()
            assert ev2.wait(10)
        return real(bags, *args, **kwargs)

    monkeypatch.setattr(app_module, "find_min_weight_subset", gated_solver)

    # 第一轮求解（输入为 7 袋）
    t1 = threading.Thread(target=lambda: make_app(db_path).test_client().post("/api/plan", json={}))
    t1.start()
    assert entered1.wait(5)

    # 窗口 B 录袋并排入第二轮重算（输入 8 袋），它必须排在当前轮之后
    make_app(db_path).test_client().post(
        "/api/bags", json={"code": "EXTRA", "total_weight": 50, "colorant_weight": 5})
    t2 = threading.Thread(target=lambda: make_app(db_path).test_client().post("/api/plan", json={}))
    t2.start()

    pick_done = threading.Event()

    def do_pick():
        make_app(db_path).test_client().post("/api/pick", json={})
        pick_done.set()

    tp = threading.Thread(target=do_pick)
    tp.start()

    # 放行当前轮；排队中的第二轮仍在阻塞
    ev1.set()
    assert entered2.wait(5)
    # 领料只等当前轮，不等排队重算
    assert pick_done.wait(3), "领料被后来的重算挡住了"
    assert not ev2.is_set()

    ev2.set()
    for t in (t1, t2, tp):
        t.join(5)


# ---------- 重启 / 旧库迁移 ----------

def test_restart_keeps_ledger_and_allows_continue(db_path):
    c1 = make_app(db_path).test_client()
    setup_demo(c1)
    plan_id = plan(c1).get_json()["plan_id"]
    r = pick(c1, plan_id)
    item = r.get_json()["item_id"]
    assert report(c1, item, 100, 40).status_code == 200

    c2 = make_app(db_path).test_client()
    st = c2.get("/api/state").get_json()
    assert st["barrel"]["total_weight"] == 1100
    assert [(x["code"], x["actual_total"]) for x in st["reported_log"]] == [("X", 100)]
    # 重启后能继续：重算会排除已入桶的 X
    r = plan(c2)
    assert r.get_json()["ok"] and "X" not in r.get_json()["bag_codes"]


def test_legacy_db_migrates(tmp_path):
    path = str(tmp_path / "legacy.db")
    conn = sqlite3.connect(path)
    conn.executescript("""
    CREATE TABLE barrels (
        id INTEGER PRIMARY KEY AUTOINCREMENT, total_weight INTEGER NOT NULL,
        colorant_weight INTEGER NOT NULL, weight_cap INTEGER NOT NULL,
        target_percent INTEGER NOT NULL, bags_version INTEGER NOT NULL DEFAULT 0,
        status TEXT NOT NULL DEFAULT 'OPEN', seal_token TEXT, sealed_at TEXT,
        created_at TEXT NOT NULL DEFAULT (datetime('now')));
    CREATE TABLE bags (
        id INTEGER PRIMARY KEY AUTOINCREMENT, barrel_id INTEGER NOT NULL,
        code TEXT NOT NULL, total_weight INTEGER NOT NULL,
        colorant_weight INTEGER NOT NULL, state TEXT NOT NULL DEFAULT 'available',
        created_at TEXT NOT NULL DEFAULT (datetime('now')),
        UNIQUE (barrel_id, code));
    CREATE TABLE plans (
        id INTEGER PRIMARY KEY AUTOINCREMENT, barrel_id INTEGER NOT NULL,
        status TEXT NOT NULL DEFAULT 'active', base_total INTEGER NOT NULL,
        base_colorant INTEGER NOT NULL, bags_version INTEGER NOT NULL,
        added_weight INTEGER NOT NULL, created_at TEXT NOT NULL DEFAULT (datetime('now')));
    CREATE TABLE plan_items (
        id INTEGER PRIMARY KEY AUTOINCREMENT, plan_id INTEGER NOT NULL,
        bag_id INTEGER NOT NULL, seq INTEGER NOT NULL,
        state TEXT NOT NULL DEFAULT 'waiting', picked_at TEXT,
        actual_total INTEGER, actual_colorant INTEGER, reported_at TEXT);
    INSERT INTO barrels (total_weight, colorant_weight, weight_cap, target_percent, bags_version)
        VALUES (1100, 90, 2000, 10, 7);
    INSERT INTO bags (barrel_id, code, total_weight, colorant_weight, state)
        VALUES (1, 'X', 100, 40, 'reported'), (1, 'Y', 200, 40, 'planned');
    INSERT INTO plans (barrel_id, base_total, base_colorant, bags_version, added_weight)
        VALUES (1, 1000, 50, 7, 300);
    INSERT INTO plan_items (plan_id, bag_id, seq, state, actual_total, actual_colorant)
        VALUES (1, 1, 1, 'reported', 100, 40), (1, 2, 2, 'waiting', NULL, NULL);
    """)
    conn.commit()
    conn.close()

    c = make_app(path).test_client()
    st = c.get("/api/state").get_json()
    assert st["plan"] is not None and st["plan"]["items"][1]["code"] == "Y"
    r = pick(c, st["plan"]["id"])
    assert r.status_code == 200 and r.get_json()["code"] == "Y"
    # 旧库没有独立台账也能正常补报入桶
    r = report(c, r.get_json()["item_id"], 200, 40)
    assert r.status_code == 200 and r.get_json()["total_weight"] == 1300
    st = c.get("/api/state").get_json()
    assert st["barrel"]["colorant_weight"] == 130
    # 旧账 X 不在新台账里，但桶况没有被重复扣减；新报的 Y 有独立台账
    assert [(x["code"], x["actual_total"]) for x in st["reported_log"]] == [("Y", 200)]
    # 旧账重报同值仍只算一次
    conn = sqlite3.connect(path)
    x_item = conn.execute("SELECT id FROM plan_items WHERE state = 'reported' AND bag_id = 1").fetchone()[0]
    conn.close()
    r = report(c, x_item, 100, 40)
    assert r.status_code == 200 and r.get_json()["duplicate"] is True
    assert c.get("/api/state").get_json()["barrel"]["total_weight"] == 1300


# ---------- 无解不缓存导致补录后仍无解 ----------

def test_no_solution_not_cached_after_new_bag(db_path, monkeypatch):
    c = make_app(db_path).test_client()
    make_barrel(c)
    add_bag(c, "C", 50, 0)

    r = plan(c)
    assert r.get_json()["ok"] is False and "无解" in r.get_json()["error"]

    calls = []
    real = app_module.find_min_weight_subset

    def counting_solver(*args, **kwargs):
        calls.append(1)
        return real(*args, **kwargs)

    monkeypatch.setattr(app_module, "find_min_weight_subset", counting_solver)
    add_bag(c, "E", 100, 60)  # d = 5000，正好配平
    r = plan(c)
    assert calls == [1], "补录新袋后的重算不能复用旧无解结果"
    assert r.get_json()["ok"] and r.get_json()["bag_codes"] == ["E"]


def test_same_input_reuses_cache(db_path, monkeypatch):
    c = make_app(db_path).test_client()
    setup_demo(c)
    calls = []
    real = app_module.find_min_weight_subset

    def counting_solver(*args, **kwargs):
        calls.append(1)
        return real(*args, **kwargs)

    monkeypatch.setattr(app_module, "find_min_weight_subset", counting_solver)
    assert plan(c).get_json()["ok"]
    assert plan(c).get_json()["ok"]
    assert calls == [1]
