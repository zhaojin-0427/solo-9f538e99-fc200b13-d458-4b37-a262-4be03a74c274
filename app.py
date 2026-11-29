"""试釉调配台：Flask + SQLite。

流程：建桶 -> 录入釉粉袋 -> 计算方案（整袋、配比正好、总重不超限、增重最少）
-> 逐袋领料 -> 实称上报（重报只算一次）-> 全部报完且实际配比达标 -> 发合格签封桶。
实称有偏差时重新计算方案（补配）。状态全部落库，重启后可继续（含补报）。

重算规则：
- 候选袋 = 所有未领袋（在库 + 旧方案里还没领的袋），旧方案待领袋会重新参与配比；
- 求解在数据库写事务之外进行，提交前按“桶况 + 未领袋”指纹复核，输入变过就不落库；
- 每次换方案都会产生新的方案号，旧页面凭旧方案号领料只会被提示刷新；
- 领料时记录该袋领用前的桶况快照，上报入桶走独立台账，已入桶的账不因换方案改动。
"""

import os
import secrets
import sqlite3
from contextlib import contextmanager

from flask import Flask, g, jsonify, render_template, request

from planner import get_coordinator
from solver import find_min_weight_subset

MAX_BAGS = 28
MAX_BAG_WEIGHT = 10_000  # 10 千克，单位：克

SCHEMA = """
CREATE TABLE IF NOT EXISTS barrels (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    total_weight    INTEGER NOT NULL,           -- 桶内总重（克，实称累计）
    colorant_weight INTEGER NOT NULL,           -- 桶内色料重（克，实称累计）
    weight_cap      INTEGER NOT NULL,           -- 总重上限（克）
    target_percent  INTEGER NOT NULL,           -- 目标色料百分比（整数）
    bags_version    INTEGER NOT NULL DEFAULT 0, -- 袋目录版本，增删袋即变
    status          TEXT NOT NULL DEFAULT 'OPEN',
    seal_token      TEXT,
    sealed_at       TEXT,
    created_at      TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS bags (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    barrel_id       INTEGER NOT NULL REFERENCES barrels(id),
    code            TEXT NOT NULL,              -- 袋号
    total_weight    INTEGER NOT NULL,           -- 标称总重（克）
    colorant_weight INTEGER NOT NULL,           -- 标称色料重（克）
    state           TEXT NOT NULL DEFAULT 'available', -- available/planned/picked/reported
    created_at      TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (barrel_id, code)
);
CREATE TABLE IF NOT EXISTS plans (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    barrel_id       INTEGER NOT NULL REFERENCES barrels(id),
    status          TEXT NOT NULL DEFAULT 'active',    -- active/superseded/completed
    base_total      INTEGER NOT NULL,           -- 计算时桶内总重快照
    base_colorant   INTEGER NOT NULL,           -- 计算时桶内色料重快照
    bags_version    INTEGER NOT NULL,           -- 计算时袋目录版本快照
    added_weight    INTEGER NOT NULL,           -- 方案增重（标称）
    created_at      TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS plan_items (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    plan_id          INTEGER NOT NULL REFERENCES plans(id),
    bag_id           INTEGER NOT NULL REFERENCES bags(id),
    seq              INTEGER NOT NULL,
    state            TEXT NOT NULL DEFAULT 'waiting',  -- waiting/picked/reported
    base_total       INTEGER,                   -- 领用前桶内总重（领料时快照）
    base_colorant    INTEGER,                   -- 领用前桶内色料重（领料时快照）
    picked_at        TEXT,
    actual_total     INTEGER,                   -- 实称总重（克）
    actual_colorant  INTEGER,                   -- 实称色料重（克）
    reported_at      TEXT
);
CREATE TABLE IF NOT EXISTS reports (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    barrel_id        INTEGER NOT NULL REFERENCES barrels(id),
    plan_id          INTEGER NOT NULL REFERENCES plans(id),
    item_id          INTEGER NOT NULL,          -- 对应的领料条目（唯一，保证只入桶一次）
    bag_id           INTEGER NOT NULL REFERENCES bags(id),
    actual_total     INTEGER NOT NULL,
    actual_colorant  INTEGER NOT NULL,
    created_at       TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_reports_item ON reports(item_id);
CREATE INDEX IF NOT EXISTS idx_plans_barrel ON plans(barrel_id, status);
"""


class ApiError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status
        self.message = message


def _migrate(conn):
    """旧库补列：领用前桶况快照。旧账按方案快照与已报合计尽量回填。"""
    cols = {row[1] for row in conn.execute("PRAGMA table_info(plan_items)")}
    if "base_total" in cols:
        return
    conn.execute("ALTER TABLE plan_items ADD COLUMN base_total INTEGER")
    conn.execute("ALTER TABLE plan_items ADD COLUMN base_colorant INTEGER")
    for plan in conn.execute("SELECT * FROM plans ORDER BY id").fetchall():
        running_t = plan["base_total"]
        running_c = plan["base_colorant"]
        rows = conn.execute(
            "SELECT * FROM plan_items WHERE plan_id = ? ORDER BY id", (plan["id"],)
        ).fetchall()
        for item in rows:
            conn.execute(
                "UPDATE plan_items SET base_total = ?, base_colorant = ? WHERE id = ?",
                (running_t, running_c, item["id"]),
            )
            if item["state"] == "reported":
                running_t += item["actual_total"] or 0
                running_c += item["actual_colorant"] or 0


def create_app(test_config=None):
    app = Flask(__name__)
    app.config["DATABASE"] = os.environ.get(
        "DATABASE", os.path.join(os.path.dirname(__file__), "data", "glaze.db")
    )
    if test_config:
        app.config.update(test_config)
    db_path = os.path.abspath(app.config["DATABASE"])
    app.config["DATABASE"] = db_path

    db_dir = os.path.dirname(db_path)
    os.makedirs(db_dir, exist_ok=True)
    conn = sqlite3.connect(db_path)
    try:
        conn.row_factory = sqlite3.Row
        conn.executescript(SCHEMA)
        _migrate(conn)
        conn.commit()
    finally:
        conn.close()

    # 同一数据库在同一进程内共用一个求解协调器：并发重算去重 + 排队，
    # 查桶况不经过它，领料/上报只等当前一轮。
    coordinator = get_coordinator(db_path)

    # ---------- 基础设施 ----------

    def get_db():
        if "db" not in g:
            g.db = sqlite3.connect(app.config["DATABASE"], isolation_level=None)
            g.db.row_factory = sqlite3.Row
            g.db.execute("PRAGMA foreign_keys = ON")
            g.db.execute("PRAGMA busy_timeout = 5000")
        return g.db

    @app.teardown_appcontext
    def close_db(_exc):
        db = g.pop("db", None)
        if db is not None:
            db.close()

    @contextmanager
    def tx(db):
        """写事务：BEGIN IMMEDIATE 串行化并发写，异常即回滚。"""
        db.execute("BEGIN IMMEDIATE")
        try:
            yield
        except Exception:
            db.execute("ROLLBACK")
            raise
        else:
            db.execute("COMMIT")

    @app.errorhandler(ApiError)
    def handle_api_error(err):
        return jsonify(ok=False, error=err.message), err.status

    # ---------- 查询助手 ----------

    def current_barrel(db):
        return db.execute("SELECT * FROM barrels ORDER BY id DESC LIMIT 1").fetchone()

    def require_open_barrel(db):
        barrel = current_barrel(db)
        if barrel is None:
            raise ApiError(409, "尚未建桶，请先填写桶况")
        if barrel["status"] != "OPEN":
            raise ApiError(409, "桶已封存，操作被拒绝")
        return barrel

    def active_plan(db, barrel_id):
        return db.execute(
            "SELECT * FROM plans WHERE barrel_id = ? AND status = 'active' ORDER BY id DESC LIMIT 1",
            (barrel_id,),
        ).fetchone()

    def pending_item(db, barrel_id):
        """有待报（已领未报）的方案条目。"""
        return db.execute(
            """
            SELECT pi.*, b.code AS bag_code FROM plan_items pi
            JOIN plans p ON p.id = pi.plan_id
            JOIN bags b ON b.id = pi.bag_id
            WHERE p.barrel_id = ? AND pi.state = 'picked'
            ORDER BY pi.id DESC LIMIT 1
            """,
            (barrel_id,),
        ).fetchone()

    def reported_sums(db, plan_id):
        row = db.execute(
            "SELECT COALESCE(SUM(actual_total), 0) AS t, COALESCE(SUM(actual_colorant), 0) AS c "
            "FROM plan_items WHERE plan_id = ? AND state = 'reported'",
            (plan_id,),
        ).fetchone()
        return row["t"], row["c"]

    def candidate_bags(db, barrel_id):
        """未领袋：在库袋 + 旧方案里还没领的袋。"""
        return db.execute(
            "SELECT id, code, total_weight, colorant_weight FROM bags "
            "WHERE barrel_id = ? AND state IN ('available', 'planned') ORDER BY id",
            (barrel_id,),
        ).fetchall()

    def fingerprint(barrel, bags):
        """桶况 + 未领袋：完全相同的输入只求解一次。"""
        return (
            barrel["id"],
            barrel["total_weight"],
            barrel["colorant_weight"],
            barrel["weight_cap"],
            barrel["target_percent"],
            tuple(sorted((b["id"], b["total_weight"], b["colorant_weight"]) for b in bags)),
        )

    def plan_stale_reason(db, barrel, plan):
        """方案相对当前桶况/袋目录是否已失效；返回提示文字或 None。"""
        if plan is None or plan["status"] != "active":
            return None
        rep_t, rep_c = reported_sums(db, plan["id"])
        if (barrel["total_weight"] != plan["base_total"] + rep_t
                or barrel["colorant_weight"] != plan["base_colorant"] + rep_c):
            return "桶况已变化，请重新计算方案"
        if barrel["bags_version"] != plan["bags_version"]:
            return "余袋已变化，请重新计算方案"
        return None

    def parse_int(data, key, lo=None, hi=None):
        v = data.get(key)
        if isinstance(v, bool) or not isinstance(v, int):
            raise ApiError(400, f"{key} 必须为整数（克）")
        if lo is not None and v < lo:
            raise ApiError(400, f"{key} 不能小于 {lo}")
        if hi is not None and v > hi:
            raise ApiError(400, f"{key} 不能大于 {hi}")
        return v

    def optional_int(data, key):
        v = data.get(key)
        if v is None:
            return None
        if isinstance(v, bool) or not isinstance(v, int):
            raise ApiError(400, f"{key} 必须为整数")
        return v

    # ---------- 页面 ----------

    @app.get("/")
    def index():
        return render_template("index.html")

    # ---------- 状态（不等求解） ----------

    @app.get("/api/state")
    def api_state():
        db = get_db()
        barrel = current_barrel(db)
        if barrel is None:
            return jsonify(ok=True, barrel=None)

        bags = [dict(r) for r in db.execute(
            "SELECT id, code, total_weight, colorant_weight, state FROM bags WHERE barrel_id = ? ORDER BY code",
            (barrel["id"],),
        )]
        plan = active_plan(db, barrel["id"])
        plan_json = None
        if plan is not None:
            items = [dict(r) for r in db.execute(
                """
                SELECT pi.id AS item_id, pi.seq, pi.state, pi.actual_total, pi.actual_colorant,
                       b.code, b.total_weight, b.colorant_weight
                FROM plan_items pi JOIN bags b ON b.id = pi.bag_id
                WHERE pi.plan_id = ? ORDER BY pi.seq
                """,
                (plan["id"],),
            )]
            plan_json = {
                "id": plan["id"], "status": plan["status"], "added_weight": plan["added_weight"],
                "base_total": plan["base_total"], "base_colorant": plan["base_colorant"],
                "items": items,
                "stale_reason": plan_stale_reason(db, barrel, plan),
            }
        pend = pending_item(db, barrel["id"])
        pend_json = None
        if pend is not None:
            pend_json = {"item_id": pend["id"], "code": pend["bag_code"], "plan_id": pend["plan_id"]}
        log = [dict(r) for r in db.execute(
            """
            SELECT r.bag_id, b.code, r.actual_total, r.actual_colorant, r.created_at AS reported_at
            FROM reports r
            JOIN bags b ON b.id = r.bag_id
            WHERE r.barrel_id = ?
            ORDER BY r.created_at, r.id
            """,
            (barrel["id"],),
        )]
        ratio_ok = 100 * barrel["colorant_weight"] == barrel["target_percent"] * barrel["total_weight"]
        return jsonify(ok=True, barrel={
            "id": barrel["id"],
            "total_weight": barrel["total_weight"],
            "colorant_weight": barrel["colorant_weight"],
            "weight_cap": barrel["weight_cap"],
            "target_percent": barrel["target_percent"],
            "status": barrel["status"],
            "seal_token": barrel["seal_token"],
            "sealed_at": barrel["sealed_at"],
            "ratio_ok": ratio_ok,
            "current_percent": round(100.0 * barrel["colorant_weight"] / barrel["total_weight"], 3)
            if barrel["total_weight"] else None,
        }, bags=bags, bag_count=len(bags),
            bag_weight_sum=sum(b["total_weight"] for b in bags),
            plan=plan_json, pending=pend_json, reported_log=log)

    # ---------- 建桶 ----------

    @app.post("/api/barrel")
    def api_create_barrel():
        data = request.get_json(silent=True) or {}
        total = parse_int(data, "total_weight", 0)
        colorant = parse_int(data, "colorant_weight", 0)
        cap = parse_int(data, "weight_cap", 1)
        target = parse_int(data, "target_percent", 0, 100)
        if colorant > total:
            raise ApiError(400, "色料重不能超过桶内总重")
        if total > cap:
            raise ApiError(400, "桶内总重已超过总重上限")
        db = get_db()
        with tx(db):
            existing = current_barrel(db)
            if existing is not None and existing["status"] == "OPEN":
                raise ApiError(409, "已有进行中的桶，请先封桶")
            cur = db.execute(
                "INSERT INTO barrels (total_weight, colorant_weight, weight_cap, target_percent) "
                "VALUES (?, ?, ?, ?)",
                (total, colorant, cap, target),
            )
        return jsonify(ok=True, barrel_id=cur.lastrowid)

    # ---------- 录袋 / 删袋 ----------

    @app.post("/api/bags")
    def api_add_bag():
        data = request.get_json(silent=True) or {}
        code = str(data.get("code", "")).strip()
        if not code or len(code) > 32:
            raise ApiError(400, "袋号必填且不超过 32 字符")
        total = parse_int(data, "total_weight", 1)
        colorant = parse_int(data, "colorant_weight", 0)
        if colorant > total:
            raise ApiError(400, "色料重不能超过标称总重")
        db = get_db()
        with tx(db):
            barrel = require_open_barrel(db)
            row = db.execute(
                "SELECT COUNT(*) AS n, COALESCE(SUM(total_weight), 0) AS s FROM bags WHERE barrel_id = ?",
                (barrel["id"],),
            ).fetchone()
            if row["n"] >= MAX_BAGS:
                raise ApiError(409, f"最多录入 {MAX_BAGS} 袋")
            if row["s"] + total > MAX_BAG_WEIGHT:
                raise ApiError(409, f"釉粉合计不能超过 {MAX_BAG_WEIGHT} 克（10 千克）")
            try:
                db.execute(
                    "INSERT INTO bags (barrel_id, code, total_weight, colorant_weight) VALUES (?, ?, ?, ?)",
                    (barrel["id"], code, total, colorant),
                )
            except sqlite3.IntegrityError:
                raise ApiError(409, f"袋号 {code} 已存在")
            db.execute("UPDATE barrels SET bags_version = bags_version + 1 WHERE id = ?", (barrel["id"],))
        return jsonify(ok=True)

    @app.post("/api/bags/<int:bag_id>/delete")
    def api_delete_bag(bag_id):
        db = get_db()
        with tx(db):
            barrel = require_open_barrel(db)
            bag = db.execute(
                "SELECT * FROM bags WHERE id = ? AND barrel_id = ?", (bag_id, barrel["id"])
            ).fetchone()
            if bag is None:
                raise ApiError(404, "袋不存在")
            if bag["state"] != "available":
                raise ApiError(409, "该袋已入方案或已领用，不能删除")
            db.execute("DELETE FROM bags WHERE id = ?", (bag_id,))
            db.execute("UPDATE barrels SET bags_version = bags_version + 1 WHERE id = ?", (barrel["id"],))
        return jsonify(ok=True)

    # ---------- 计算方案 ----------

    @app.post("/api/plan")
    def api_make_plan():
        db = get_db()

        # 1) 短读事务：取一致的桶况/未领袋快照，随后立刻释放写锁。
        with tx(db):
            barrel = require_open_barrel(db)
            if pending_item(db, barrel["id"]):
                raise ApiError(409, "有一袋待报，请先实称上报再重算")
            bags = candidate_bags(db, barrel["id"])
            key = fingerprint(barrel, bags)
            barrel_id = barrel["id"]
            base_total = barrel["total_weight"]
            base_colorant = barrel["colorant_weight"]
            capacity = barrel["weight_cap"] - barrel["total_weight"]
            target_percent = barrel["target_percent"]

        # 2) 锁外求解：相同输入只算一次，后来的重算按序等待。
        def snapshot():
            """求解前再读一次当前输入指纹（社区同一把读锁）。"""
            read_db = get_db()
            with tx(read_db):
                b = require_open_barrel(read_db)
                if b["id"] != barrel_id or pending_item(read_db, b["id"]):
                    return None
                return fingerprint(b, candidate_bags(read_db, b["id"]))

        result = coordinator.solve(
            key,
            lambda: find_min_weight_subset(
                [(b["id"], b["total_weight"], b["colorant_weight"]) for b in bags],
                target_percent,
                base_total,
                base_colorant,
                capacity,
            ),
            snapshot,
        )

        # 3) 写事务：按指纹复核，输入变过就丢弃这次结果，绝不换方案/停领。
        with tx(db):
            barrel = require_open_barrel(db)
            if barrel["id"] != barrel_id:
                raise ApiError(409, "桶已更换，请刷新后重试")
            if pending_item(db, barrel["id"]):
                raise ApiError(409, "有一袋待报，请先实称上报再重算")
            current_bags = candidate_bags(db, barrel["id"])
            if fingerprint(barrel, current_bags) != key:
                raise ApiError(409, "桶况或未领袋已变化，本次重算作废，请重试")

            if result is None:
                return jsonify(ok=False, error="无解：现有未领袋配不到目标比例或总重超限"), 200
            chosen_ids, added = result
            chosen_ids = list(chosen_ids)
            by_id = {b["id"]: b for b in current_bags}
            chosen_ids.sort(key=lambda i: by_id[i]["code"])

            old = active_plan(db, barrel["id"])
            latest = db.execute(
                "SELECT * FROM plans WHERE barrel_id = ? ORDER BY id DESC LIMIT 1",
                (barrel["id"],),
            ).fetchone()
            if latest is not None and _same_plan(db, latest, chosen_ids, barrel):
                # 同样的输入 + 同样的结果：并发重算只落一次方案。
                return jsonify(ok=True, plan_id=latest["id"], added_weight=latest["added_weight"],
                               bag_codes=[by_id[i]["code"] for i in chosen_ids], reused=True)

            if old is not None:
                db.execute("UPDATE plans SET status = 'superseded' WHERE id = ?", (old["id"],))
                db.execute(
                    "UPDATE bags SET state = 'available' WHERE state = 'planned' AND id IN "
                    "(SELECT bag_id FROM plan_items WHERE plan_id = ? AND state = 'waiting')",
                    (old["id"],),
                )
                db.execute("DELETE FROM plan_items WHERE plan_id = ? AND state = 'waiting'", (old["id"],))

            cur = db.execute(
                "INSERT INTO plans (barrel_id, base_total, base_colorant, bags_version, added_weight, status) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (barrel["id"], barrel["total_weight"], barrel["colorant_weight"],
                 barrel["bags_version"], added,
                 "completed" if not chosen_ids else "active"),
            )
            plan_id = cur.lastrowid
            codes = []
            for seq, bag_id in enumerate(chosen_ids, start=1):
                db.execute(
                    "INSERT INTO plan_items (plan_id, bag_id, seq) VALUES (?, ?, ?)",
                    (plan_id, bag_id, seq),
                )
                db.execute("UPDATE bags SET state = 'planned' WHERE id = ?", (bag_id,))
                codes.append(by_id[bag_id]["code"])
        return jsonify(ok=True, plan_id=plan_id, added_weight=added, bag_codes=codes, reused=False)

    def _same_plan(db, old, chosen_ids, barrel):
        if old["status"] == "superseded":
            return False
        if (old["base_total"] != barrel["total_weight"]
                or old["base_colorant"] != barrel["colorant_weight"]
                or old["bags_version"] != barrel["bags_version"]):
            return False
        rows = db.execute(
            "SELECT bag_id, state FROM plan_items WHERE plan_id = ? ORDER BY seq", (old["id"],)
        ).fetchall()
        return [r["bag_id"] for r in rows] == chosen_ids and all(r["state"] == "waiting" for r in rows)

    # ---------- 领一袋 ----------

    @app.post("/api/pick")
    def api_pick():
        data = request.get_json(silent=True) or {}
        # 页面若带了 plan_id（哪怕是 null，表示页面当时没有方案），就严格按它核对，
        # 防止旧页面从换过的新方案里扣袋。不带该字段则按 API 旧用法处理。
        page_has_plan = "plan_id" in data
        page_plan_id = optional_int(data, "plan_id")
        # 最多等当前一轮求解；排队中的重算不挡领料。
        coordinator.wait_for_current_solve()
        db = get_db()
        with tx(db):
            barrel = require_open_barrel(db)
            if pending_item(db, barrel["id"]):
                raise ApiError(409, "有一袋待报，请先实称上报后再领")

            plan = active_plan(db, barrel["id"])
            if page_has_plan and (plan is None or plan["id"] != page_plan_id):
                raise ApiError(409, "方案已更新，请刷新页面后按当前方案领料，不能按旧方案扣袋")
            if plan is None:
                raise ApiError(409, "请先计算方案")
            reason = plan_stale_reason(db, barrel, plan)
            if reason is not None:
                raise ApiError(409, f"{reason}，拒领")

            item = db.execute(
                "SELECT pi.*, b.code AS bag_code, b.total_weight AS nom_t, b.colorant_weight AS nom_c "
                "FROM plan_items pi JOIN bags b ON b.id = pi.bag_id "
                "WHERE pi.plan_id = ? AND pi.state = 'waiting' ORDER BY pi.seq LIMIT 1",
                (plan["id"],),
            ).fetchone()
            if item is None:
                raise ApiError(409, "方案袋已领完，请重新计算方案")
            # 领用前桶况快照：之后判待报袋是否已入桶只看这份快照。
            db.execute(
                "UPDATE plan_items SET state = 'picked', picked_at = datetime('now'), "
                "base_total = ?, base_colorant = ? WHERE id = ?",
                (barrel["total_weight"], barrel["colorant_weight"], item["id"]),
            )
            db.execute("UPDATE bags SET state = 'picked' WHERE id = ?", (item["bag_id"],))
        return jsonify(ok=True, plan_id=plan["id"], item_id=item["id"], code=item["bag_code"],
                       nominal_total=item["nom_t"], nominal_colorant=item["nom_c"])

    # ---------- 实称上报（重报只算一次） ----------

    @app.post("/api/report")
    def api_report():
        data = request.get_json(silent=True) or {}
        item_id = parse_int(data, "item_id", 1)
        actual_total = parse_int(data, "actual_total", 1)
        actual_colorant = parse_int(data, "actual_colorant", 0)
        if actual_colorant > actual_total:
            raise ApiError(400, "实称色料重不能超过实称总重")
        # 最多等当前一轮求解；排队中的重算不挡上报。
        coordinator.wait_for_current_solve()
        db = get_db()
        with tx(db):
            barrel = require_open_barrel(db)
            item = db.execute(
                "SELECT pi.*, b.code AS bag_code FROM plan_items pi "
                "JOIN plans p ON p.id = pi.plan_id JOIN bags b ON b.id = pi.bag_id "
                "WHERE pi.id = ? AND p.barrel_id = ?",
                (item_id, barrel["id"]),
            ).fetchone()
            if item is None:
                raise ApiError(404, "方案条目不存在")

            ledger = db.execute("SELECT * FROM reports WHERE item_id = ?", (item_id,)).fetchone()
            if ledger is not None:
                if (ledger["actual_total"] == actual_total
                        and ledger["actual_colorant"] == actual_colorant):
                    return jsonify(ok=True, duplicate=True,
                                   message="重报已忽略，只记账一次",
                                   total_weight=barrel["total_weight"],
                                   colorant_weight=barrel["colorant_weight"])
                raise ApiError(409, "该袋已上报，重报数值不一致，已拒绝")
            if item["state"] == "reported":  # 旧库兼容：已报但没有独立台账
                if (item["actual_total"] == actual_total
                        and item["actual_colorant"] == actual_colorant):
                    return jsonify(ok=True, duplicate=True,
                                   message="重报已忽略，只记账一次",
                                   total_weight=barrel["total_weight"],
                                   colorant_weight=barrel["colorant_weight"])
                raise ApiError(409, "该袋已上报，重报数值不一致，已拒绝")
            if item["state"] != "picked":
                raise ApiError(409, "该袋尚未领用，不能上报")

            new_total = barrel["total_weight"] + actual_total
            new_color = barrel["colorant_weight"] + actual_colorant
            db.execute(
                "INSERT INTO reports (barrel_id, plan_id, item_id, bag_id, actual_total, actual_colorant) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (barrel["id"], item["plan_id"], item_id, item["bag_id"],
                 actual_total, actual_colorant),
            )
            db.execute(
                "UPDATE plan_items SET state = 'reported', actual_total = ?, actual_colorant = ?, "
                "reported_at = datetime('now') WHERE id = ?",
                (actual_total, actual_colorant, item_id),
            )
            db.execute("UPDATE bags SET state = 'reported' WHERE id = ?", (item["bag_id"],))
            db.execute(
                "UPDATE barrels SET total_weight = total_weight + ?, colorant_weight = colorant_weight + ? "
                "WHERE id = ?",
                (actual_total, actual_colorant, barrel["id"]),
            )
            left = db.execute(
                "SELECT COUNT(*) AS n FROM plan_items WHERE plan_id = ? AND state != 'reported'",
                (item["plan_id"],),
            ).fetchone()["n"]
            if left == 0:
                db.execute("UPDATE plans SET status = 'completed' WHERE id = ?", (item["plan_id"],))
        return jsonify(ok=True, duplicate=False, total_weight=new_total, colorant_weight=new_color)

    # ---------- 封桶 ----------

    @app.post("/api/seal")
    def api_seal():
        coordinator.wait_for_current_solve()
        db = get_db()
        with tx(db):
            barrel = current_barrel(db)
            if barrel is None:
                raise ApiError(409, "尚未建桶")
            if barrel["status"] == "SEALED":
                return jsonify(ok=True, seal_token=barrel["seal_token"],
                               sealed_at=barrel["sealed_at"], duplicate=True)
            if pending_item(db, barrel["id"]):
                raise ApiError(409, "有一袋待报，不能封桶")
            plan = active_plan(db, barrel["id"])
            if plan is not None:
                waiting = db.execute(
                    "SELECT COUNT(*) AS n FROM plan_items WHERE plan_id = ? AND state != 'reported'",
                    (plan["id"],),
                ).fetchone()["n"]
                if waiting:
                    raise ApiError(409, "方案尚未领完，不能封桶")
            if 100 * barrel["colorant_weight"] != barrel["target_percent"] * barrel["total_weight"]:
                raise ApiError(409, "实际配比未达标，请补配（重新计算方案）")
            if barrel["total_weight"] > barrel["weight_cap"]:
                raise ApiError(409, "总重超限，不能封桶")
            token = f"QG-{barrel['id']:04d}-{secrets.token_hex(3).upper()}"
            db.execute(
                "UPDATE barrels SET status = 'SEALED', seal_token = ?, sealed_at = datetime('now') WHERE id = ?",
                (token, barrel["id"]),
            )
        return jsonify(ok=True, seal_token=token)

    return app


app = create_app()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=8000)
