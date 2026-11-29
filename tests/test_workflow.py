import os
import sqlite3
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import create_app


@pytest.fixture()
def db_path(tmp_path):
    return str(tmp_path / "glaze.db")


@pytest.fixture()
def client(db_path):
    return create_app({"DATABASE": db_path, "TESTING": True}).test_client()


# ---------- 小助手 ----------

def make_barrel(c, total=1000, colorant=50, cap=2000, target=10):
    r = c.post("/api/barrel", json={
        "total_weight": total, "colorant_weight": colorant,
        "weight_cap": cap, "target_percent": target})
    assert r.status_code == 200, r.get_json()


def add_bag(c, code, w, col):
    r = c.post("/api/bags", json={"code": code, "total_weight": w, "colorant_weight": col})
    assert r.status_code == 200, r.get_json()


def plan(c):
    return c.post("/api/plan", json={})


def pick(c):
    return c.post("/api/pick", json={})


def report(c, item_id, total, colorant):
    return c.post("/api/report", json={
        "item_id": item_id, "actual_total": total, "actual_colorant": colorant})


def seal(c):
    return c.post("/api/seal", json={})


def setup_demo(c):
    """偏差补配演示数据：目标 10%，桶 1000/50，上限 2000。"""
    make_barrel(c)
    for code, w, col in [("X", 100, 40), ("Y", 200, 40), ("Z", 600, 110),
                         ("N1", 70, 5), ("N2", 30, 2), ("N3", 45, 7), ("N4", 10, 3)]:
        add_bag(c, code, w, col)


# ---------- 主流程：领料/封桶改动核对 + 实称偏差补配 ----------

def test_full_workflow_with_deviation_and_replan(client):
    setup_demo(client)

    # 方案应选 X+Y（增重 300），而不是同样配平但更重的 Z（600）
    r = plan(client)
    assert r.status_code == 200 and r.get_json()["ok"]
    body = r.get_json()
    assert body["added_weight"] == 300
    assert sorted(body["bag_codes"]) == ["X", "Y"]

    # 领 X：再领被拒（有一袋待报）
    r = pick(client)
    assert r.status_code == 200 and r.get_json()["code"] == "X"
    item_x = r.get_json()["item_id"]
    r = pick(client)
    assert r.status_code == 409 and "待报" in r.get_json()["error"]

    # 实称有偏差：X 标称色料 40，实称 38
    r = report(client, item_x, 100, 38)
    assert r.status_code == 200
    assert r.get_json()["total_weight"] == 1100
    assert r.get_json()["colorant_weight"] == 88

    # 重报同值：只算一次，桶况不变
    r = report(client, item_x, 100, 38)
    assert r.status_code == 200 and r.get_json()["duplicate"] is True
    assert r.get_json()["total_weight"] == 1100
    # 重报异值：拒绝
    r = report(client, item_x, 100, 39)
    assert r.status_code == 409

    # 领 Y 并按标称上报
    r = pick(client)
    assert r.status_code == 200 and r.get_json()["code"] == "Y"
    r = report(client, r.get_json()["item_id"], 200, 40)
    assert r.status_code == 200
    st = client.get("/api/state").get_json()
    assert st["barrel"]["total_weight"] == 1300
    assert st["barrel"]["colorant_weight"] == 128
    assert st["barrel"]["ratio_ok"] is False

    # 偏差导致配比未达标：封桶被拒
    r = seal(client)
    assert r.status_code == 409 and "配比未达标" in r.get_json()["error"]

    # 补配：用余袋重算，应得 N4（增重 10）
    r = plan(client)
    assert r.status_code == 200 and r.get_json()["ok"]
    assert r.get_json()["bag_codes"] == ["N4"]
    assert r.get_json()["added_weight"] == 10

    r = pick(client)
    assert r.status_code == 200 and r.get_json()["code"] == "N4"
    r = report(client, r.get_json()["item_id"], 10, 3)
    assert r.status_code == 200

    # 全部报完、配比达标、总重未超限：发合格签并封桶
    r = seal(client)
    assert r.status_code == 200
    token = r.get_json()["seal_token"]
    assert token.startswith("QG-")
    # 重复封桶幂等，签号不变
    r = seal(client)
    assert r.status_code == 200 and r.get_json()["seal_token"] == token

    st = client.get("/api/state").get_json()
    assert st["barrel"]["status"] == "SEALED"
    assert st["barrel"]["total_weight"] == 1310
    assert st["barrel"]["colorant_weight"] == 131
    assert st["barrel"]["ratio_ok"] is True
    # 封桶后拒绝再操作
    assert pick(client).status_code == 409
    assert plan(client).status_code == 409
    assert client.post("/api/bags", json={"code": "L8", "total_weight": 1, "colorant_weight": 0}).status_code == 409


# ---------- 无解提示 ----------

def test_no_solution_message(client):
    make_barrel(client, total=1000, colorant=90, target=10)  # 还需 d=+1000
    add_bag(client, "A", 100, 0)  # d = -1000，方向相反
    r = plan(client)
    assert r.status_code == 200
    body = r.get_json()
    assert body["ok"] is False and "无解" in body["error"]


# ---------- 桶况/余袋变化拒领 ----------

def test_bag_catalog_change_rejects_pick(client):
    setup_demo(client)
    assert plan(client).get_json()["ok"]
    add_bag(client, "EXTRA", 50, 5)  # 余袋变了
    r = pick(client)
    assert r.status_code == 409 and "余袋已变化" in r.get_json()["error"]
    # 重算后可继续
    assert plan(client).get_json()["ok"]
    assert pick(client).status_code == 200


def test_barrel_state_change_rejects_pick(client, db_path):
    setup_demo(client)
    assert plan(client).get_json()["ok"]
    # 绕过 API 直接改桶况（模拟台账被改动）
    conn = sqlite3.connect(db_path)
    conn.execute("UPDATE barrels SET total_weight = total_weight + 5")
    conn.commit()
    conn.close()
    r = pick(client)
    assert r.status_code == 409 and "桶况已变化" in r.get_json()["error"]


# ---------- 重启后可补报 ----------

def test_restart_allows_pending_report(db_path):
    c1 = create_app({"DATABASE": db_path, "TESTING": True}).test_client()
    setup_demo(c1)
    assert plan(c1).get_json()["ok"]
    r = pick(c1)
    assert r.status_code == 200
    item_id = r.get_json()["item_id"]

    # 模拟重启：同一数据库文件新建应用实例
    c2 = create_app({"DATABASE": db_path, "TESTING": True}).test_client()
    st = c2.get("/api/state").get_json()
    assert st["pending"] is not None and st["pending"]["item_id"] == item_id
    # 补报成功，且仍停领约束生效前可正常继续
    r = report(c2, item_id, 100, 40)
    assert r.status_code == 200
    assert r.get_json()["total_weight"] == 1100


# ---------- 录入约束 ----------

def test_bag_count_and_weight_limits(client):
    make_barrel(client, cap=50000)
    for i in range(28):
        add_bag(client, f"B{i:02d}", 350, 30)
    r = client.post("/api/bags", json={"code": "B28", "total_weight": 1, "colorant_weight": 0})
    assert r.status_code == 409 and "28" in r.get_json()["error"]


def test_bag_total_weight_limit(client):
    make_barrel(client, cap=50000)
    add_bag(client, "BIG", 9500, 100)
    r = client.post("/api/bags", json={"code": "OVER", "total_weight": 501, "colorant_weight": 0})
    assert r.status_code == 409 and "10000" in r.get_json()["error"]


def test_input_validation(client):
    make_barrel(client)
    r = client.post("/api/bags", json={"code": "F", "total_weight": 10.5, "colorant_weight": 1})
    assert r.status_code == 400
    r = client.post("/api/bags", json={"code": "F", "total_weight": 10, "colorant_weight": 11})
    assert r.status_code == 400
    r = client.post("/api/barrel", json={
        "total_weight": 100, "colorant_weight": 200, "weight_cap": 500, "target_percent": 10})
    assert r.status_code == 400
    r = client.post("/api/barrel", json={
        "total_weight": 100, "colorant_weight": 20, "weight_cap": 500, "target_percent": 10.5})
    assert r.status_code == 400


# ---------- 封桶前置条件 ----------

def test_seal_blocked_by_pending_and_unfinished(client):
    setup_demo(client)
    assert plan(client).get_json()["ok"]
    r = seal(client)  # 方案未领完
    assert r.status_code == 409 and "尚未领完" in r.get_json()["error"]
    assert pick(client).status_code == 200
    r = seal(client)  # 有一袋待报
    assert r.status_code == 409 and "待报" in r.get_json()["error"]


def test_over_cap_blocks_seal(client):
    make_barrel(client, total=1000, colorant=50, cap=1100, target=10)
    add_bag(client, "Z", 600, 110)  # 唯一能配平的袋，但加上后超上限 -> 无解
    r = plan(client)
    assert r.get_json()["ok"] is False and "无解" in r.get_json()["error"]


def test_already_on_target_seals_directly(client):
    make_barrel(client, total=1000, colorant=100, target=10)  # 已在目标比例
    r = plan(client)
    assert r.get_json()["ok"] and r.get_json()["added_weight"] == 0
    r = seal(client)
    assert r.status_code == 200 and r.get_json()["seal_token"]
