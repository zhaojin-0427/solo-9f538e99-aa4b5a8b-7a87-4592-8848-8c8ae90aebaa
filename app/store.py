"""数据访问与业务写操作（SQLite）。

约定：
- 一个 ``sheet``（核尺单 / 基准线）有多个 ``sheet_versions``（版本）。
- 只有 ``status='published'`` 的版本是木工可见的“现行区间”来源；
  发布新版本时同单旧 published 版本置为 ``superseded``，数据全部保留。
- 领用单创建时把当时的合格区间固化为快照列，换版不影响原单查询。
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import datetime

from .cutting import MAX_BATCH_PIECES, CutPiece, blank_len_of, solve_cutting
from .engine import BoardIn, ReadingIn, analyze, check_status_of, mm3


def now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


# ---------------------------------------------------------------------------
# 查询
# ---------------------------------------------------------------------------

def list_sheets(db: sqlite3.Connection) -> list[sqlite3.Row]:
    return list(
        db.execute(
            """
            SELECT s.*,
                   (SELECT COUNT(*) FROM sheet_versions v WHERE v.sheet_id = s.id) AS version_count,
                   (SELECT v2.id FROM sheet_versions v2
                      WHERE v2.sheet_id = s.id
                      ORDER BY v2.version_no DESC LIMIT 1) AS latest_version_id,
                   (SELECT v3.version_no FROM sheet_versions v3
                      WHERE v3.sheet_id = s.id AND v3.status = 'published'
                      ORDER BY v3.version_no DESC LIMIT 1) AS current_version_no
            FROM sheets s
            ORDER BY s.id DESC
            """
        )
    )


def get_sheet(db: sqlite3.Connection, sheet_id: int) -> sqlite3.Row | None:
    return db.execute("SELECT * FROM sheets WHERE id=?", (sheet_id,)).fetchone()


def list_versions(db: sqlite3.Connection, sheet_id: int) -> list[sqlite3.Row]:
    return list(
        db.execute(
            "SELECT * FROM sheet_versions WHERE sheet_id=? ORDER BY version_no DESC",
            (sheet_id,),
        )
    )


def get_version(db: sqlite3.Connection, version_id: int) -> sqlite3.Row | None:
    return db.execute(
        f"""
        SELECT v.*, s.sheet_code, s.baseline_name, s.note AS sheet_note,
               s.current_version_id AS sheet_current_version_id
        FROM sheet_versions v
        JOIN sheets s ON s.id = v.sheet_id
        WHERE v.id=?
        """,
        (version_id,),
    ).fetchone()


def get_version_rows(db: sqlite3.Connection, version_id: int) -> dict[str, list[dict]]:
    readings = [
        dict(r)
        for r in db.execute(
            "SELECT * FROM readings WHERE version_id=? ORDER BY seq, id",
            (version_id,),
        )
    ]
    boards = [
        dict(r)
        for r in db.execute(
            "SELECT * FROM boards WHERE version_id=? ORDER BY seq, id",
            (version_id,),
        )
    ]
    return {"readings": readings, "boards": boards}


def get_report(version: sqlite3.Row | dict) -> dict | None:
    raw = version["report_json"] if not isinstance(version, dict) else version.get("report_json")
    if not raw:
        return None
    try:
        return json.loads(raw)
    except (ValueError, TypeError):
        return None


def current_result_for_board(
    db: sqlite3.Connection, board_no: str
) -> sqlite3.Row | None:
    """木工所见的当前合格区间：最新一个 published 版本中的该板结果。"""
    return db.execute(
        """
        SELECT br.*, v.version_no, v.id AS version_id, v.status AS version_status,
               s.id AS sheet_id, s.sheet_code, s.baseline_name,
               s.current_version_id AS sheet_current_version_id
        FROM board_results br
        JOIN sheet_versions v ON v.id = br.version_id
        JOIN sheets s ON s.id = v.sheet_id
        WHERE br.board_no = ? AND v.status = 'published' AND br.status = 'ok'
        ORDER BY br.published_at DESC, br.id DESC
        LIMIT 1
        """,
        (board_no.strip(),),
    ).fetchone()


def list_current_boards(db: sqlite3.Connection, q: str | None = None) -> list[sqlite3.Row]:
    """每个板号一行现行合格区间（同板号取最新发布）。"""
    sql = """
        SELECT br.*, v.version_no, v.id AS version_id,
               s.id AS sheet_id, s.sheet_code, s.baseline_name,
               (SELECT d.id FROM sheet_versions d
                  WHERE d.sheet_id = s.id AND d.status='draft'
                  ORDER BY d.version_no DESC LIMIT 1) AS draft_version_id,
               (SELECT d.version_no FROM sheet_versions d
                  WHERE d.sheet_id = s.id AND d.status='draft'
                  ORDER BY d.version_no DESC LIMIT 1) AS draft_version_no
        FROM board_results br
        JOIN sheet_versions v ON v.id = br.version_id
        JOIN sheets s ON s.id = v.sheet_id
        WHERE br.status='ok' AND v.status='published'
          AND br.id IN (
              SELECT br2.id FROM board_results br2
              JOIN sheet_versions v2 ON v2.id = br2.version_id
              WHERE br2.board_no = br.board_no AND v2.status='published'
              ORDER BY br2.published_at DESC, br2.id DESC
              LIMIT 1
          )
    """
    params: list = []
    if q:
        like = f"%{q.strip()}%"
        sql += """ AND (br.board_no LIKE ? OR s.sheet_code LIKE ? OR s.baseline_name LIKE ?) """
        params.extend([like, like, like])
    sql += " ORDER BY br.board_no ASC"
    return list(db.execute(sql, params))


def list_board_history(db: sqlite3.Connection, board_no: str) -> list[sqlite3.Row]:
    return list(
        db.execute(
            """
            SELECT br.*, v.version_no, v.status AS version_status,
                   v.published_at AS version_published_at,
                   s.sheet_code, s.baseline_name, s.id AS sheet_id
            FROM board_results br
            JOIN sheet_versions v ON v.id = br.version_id
            JOIN sheets s ON s.id = v.sheet_id
            WHERE br.board_no=? AND br.status='ok'
            ORDER BY br.published_at DESC, br.id DESC
            """,
            (board_no.strip(),),
        )
    )


def list_orders_for_board(db: sqlite3.Connection, board_no: str) -> list[sqlite3.Row]:
    return list(
        db.execute(
            "SELECT * FROM orders WHERE board_no=? ORDER BY id DESC",
            (board_no.strip(),),
        )
    )


def list_orders(db: sqlite3.Connection, q: str | None = None) -> list[sqlite3.Row]:
    sql = "SELECT * FROM orders"
    params: list = []
    if q:
        like = f"%{q.strip()}%"
        sql += " WHERE order_no LIKE ? OR board_no LIKE ? OR maker LIKE ?"
        params.extend([like, like, like])
    sql += " ORDER BY id DESC LIMIT 500"
    return list(db.execute(sql, params))


def get_order(db: sqlite3.Connection, order_id: int) -> sqlite3.Row | None:
    return db.execute("SELECT * FROM orders WHERE id=?", (order_id,)).fetchone()


def get_order_by_no(db: sqlite3.Connection, order_no: str) -> sqlite3.Row | None:
    return db.execute("SELECT * FROM orders WHERE order_no=?", (order_no,)).fetchone()


def dashboard_stats(db: sqlite3.Connection) -> dict:
    return {
        "sheet_count": db.execute("SELECT COUNT(*) FROM sheets").fetchone()[0],
        "draft_count": db.execute(
            "SELECT COUNT(*) FROM sheet_versions WHERE status='draft'"
        ).fetchone()[0],
        "published_count": db.execute(
            "SELECT COUNT(*) FROM sheet_versions WHERE status='published'"
        ).fetchone()[0],
        "board_count": db.execute(
            "SELECT COUNT(DISTINCT board_no) FROM board_results WHERE status='ok'"
        ).fetchone()[0],
        "order_count": db.execute("SELECT COUNT(*) FROM orders").fetchone()[0],
        "conflict_count": db.execute(
            "SELECT COUNT(*) FROM sheet_versions WHERE check_status='conflict'"
        ).fetchone()[0],
        "batch_count": db.execute("SELECT COUNT(*) FROM cut_batches").fetchone()[0],
        "pending_pieces": db.execute(
            "SELECT COALESCE(SUM(qty - scheduled_qty), 0) FROM orders"
        ).fetchone()[0],
    }


# ---------------------------------------------------------------------------
# 写操作
# ---------------------------------------------------------------------------

def create_sheet(
    db: sqlite3.Connection, sheet_code: str, baseline_name: str, note: str = ""
) -> tuple[int, int]:
    """新建核尺单并创建 v1 草稿，返回 (sheet_id, version_id)。"""
    cur = db.execute(
        "INSERT INTO sheets (sheet_code, baseline_name, note) VALUES (?,?,?)",
        (sheet_code.strip(), baseline_name.strip(), note.strip()),
    )
    sheet_id = cur.lastrowid
    cur = db.execute(
        "INSERT INTO sheet_versions (sheet_id, version_no, status, change_note) "
        "VALUES (?,1,'draft','建单录入')",
        (sheet_id,),
    )
    version_id = cur.lastrowid
    db.commit()
    return sheet_id, version_id


def create_revision(db: sqlite3.Connection, sheet_id: int) -> int:
    """基于该单最新版本复制出一个新草稿版本（读数/板原样复制，编号不变）。"""
    source = db.execute(
        "SELECT * FROM sheet_versions WHERE sheet_id=? ORDER BY version_no DESC LIMIT 1",
        (sheet_id,),
    ).fetchone()
    if source is None:
        raise ValueError("核尺单不存在")
    next_no = source["version_no"] + 1
    cur = db.execute(
        "INSERT INTO sheet_versions (sheet_id, version_no, status, change_note) "
        "VALUES (?,?, 'draft', ?)",
        (sheet_id, next_no, f"基于 v{source['version_no']} 发起改单"),
    )
    new_vid = cur.lastrowid

    for r in db.execute("SELECT * FROM readings WHERE version_id=? ORDER BY seq,id", (source["id"],)):
        db.execute(
            "INSERT INTO readings (version_id, code, point_a, point_b, direction, "
            "value_mm, error_mm, seq) VALUES (?,?,?,?,?,?,?,?)",
            (new_vid, r["code"], r["point_a"], r["point_b"], r["direction"],
             r["value_mm"], r["error_mm"], r["seq"]),
        )
    for b in db.execute("SELECT * FROM boards WHERE version_id=? ORDER BY seq,id", (source["id"],)):
        db.execute(
            "INSERT INTO boards (version_id, board_no, start_point, end_point, "
            "allowed_width_mm, seq) VALUES (?,?,?,?,?,?)",
            (new_vid, b["board_no"], b["start_point"], b["end_point"],
             b["allowed_width_mm"], b["seq"]),
        )
    db.commit()
    return new_vid


def replace_version_rows(
    db: sqlite3.Connection,
    version_id: int,
    readings: list[ReadingIn],
    boards: list[BoardIn],
) -> None:
    """用解析后的完整行集合覆盖版本下的读数与板。"""
    db.execute("DELETE FROM readings WHERE version_id=?", (version_id,))
    db.execute("DELETE FROM boards WHERE version_id=?", (version_id,))
    for seq, r in enumerate(readings):
        db.execute(
            "INSERT INTO readings (version_id, code, point_a, point_b, direction, "
            "value_mm, error_mm, seq) VALUES (?,?,?,?,?,?,?,?)",
            (version_id, r.code, r.point_a, r.point_b, r.direction,
             r.value_mm, r.error_mm, seq),
        )
    for seq, b in enumerate(boards):
        db.execute(
            "INSERT INTO boards (version_id, board_no, start_point, end_point, "
            "allowed_width_mm, seq) VALUES (?,?,?,?,?,?)",
            (version_id, b.board_no, b.start_point, b.end_point,
             b.allowed_width_mm, seq),
        )
    db.commit()


def save_check_report(db: sqlite3.Connection, version_id: int, analysis: dict) -> str:
    status = check_status_of(analysis)
    db.execute(
        "UPDATE sheet_versions SET report_json=?, check_status=?, checked_at=? WHERE id=?",
        (json.dumps(analysis, ensure_ascii=False), status, now_str(), version_id),
    )
    db.commit()
    return status


def publish_version(db: sqlite3.Connection, version_id: int) -> dict:
    """校核通过后发布：切换现行指针、归档旧版本、写入合格区间结果。

    调用方需保证 analysis 已经通过（无冲突且所有板 ok）。整个过程在一个事务里。
    """
    version = get_version(db, version_id)
    if version is None:
        raise ValueError("版本不存在")
    rows = get_version_rows(db, version_id)
    from .engine import parse_boards, parse_readings

    readings = parse_readings(
        [
            {
                "code": r["code"],
                "point_a": r["point_a"],
                "point_b": r["point_b"],
                "direction": r["direction"],
                "value_mm": r["value_mm"],
                "error_mm": r["error_mm"],
            }
            for r in rows["readings"]
        ]
    )
    boards = parse_boards(
        [
            {
                "board_no": b["board_no"],
                "start_point": b["start_point"],
                "end_point": b["end_point"],
                "allowed_width_mm": b["allowed_width_mm"],
            }
            for b in rows["boards"]
        ]
    )
    analysis = analyze(readings, boards)
    if not analysis["ok"]:
        # 双保险：发布时重新求解，不通过绝不切换现行区间。
        save_check_report(db, version_id, analysis)
        return {"published": False, "analysis": analysis}

    ts = now_str()
    try:
        db.execute("BEGIN IMMEDIATE")
        # 同单旧现行版本归档。
        db.execute(
            "UPDATE sheet_versions SET status='superseded' "
            "WHERE sheet_id=? AND status='published' AND id<>?",
            (version["sheet_id"], version_id),
        )
        db.execute(
            "UPDATE sheet_versions SET status='published', check_status='passed', "
            "report_json=?, checked_at=?, published_at=? WHERE id=?",
            (json.dumps(analysis, ensure_ascii=False), ts, ts, version_id),
        )

        result_ids: dict[str, int] = {}
        board_rows = {b["board_no"]: b for b in rows["boards"]}
        for br in analysis["boards"]:
            brow = board_rows[br["board_no"]]
            cur = db.execute(
                "INSERT INTO board_results (version_id, board_id, board_no, "
                "start_point, end_point, allowed_width_mm, low_mm, high_mm, "
                "width_mm, status, reason, published_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    version_id,
                    brow["id"],
                    br["board_no"],
                    br["start_point"],
                    br["end_point"],
                    br["allowed_width_mm"],
                    br["low_mm"],
                    br["high_mm"],
                    br["width_mm"],
                    "ok",
                    br.get("reason", ""),
                    ts,
                ),
            )
            result_ids[br["board_no"]] = cur.lastrowid

        db.execute(
            "UPDATE sheets SET current_version_id=? WHERE id=?",
            (version_id, version["sheet_id"]),
        )
        db.commit()
    except Exception:
        db.rollback()
        raise
    return {
        "published": True,
        "analysis": analysis,
        "result_ids": result_ids,
        "published_at": ts,
    }


def generate_order_no(db: sqlite3.Connection) -> str:
    prefix = "LY-" + datetime.now().strftime("%Y%m%d") + "-"
    row = db.execute(
        "SELECT order_no FROM orders WHERE order_no LIKE ? ORDER BY order_no DESC LIMIT 1",
        (prefix + "%",),
    ).fetchone()
    seq = 1
    if row:
        try:
            seq = int(row["order_no"].rsplit("-", 1)[-1]) + 1
        except ValueError:
            seq = 1
    return f"{prefix}{seq:03d}"


def create_order(
    db: sqlite3.Connection,
    board_no: str,
    qty: int,
    maker: str,
    note: str,
) -> sqlite3.Row:
    """只按木工所见的当前合格区间开单，并把区间固化为订单快照。"""
    current = current_result_for_board(db, board_no)
    if current is None:
        raise LookupError(f"板号 {board_no} 没有现行合格区间，不能开单")
    if not isinstance(qty, int) or qty <= 0:
        raise ValueError("数量必须是正整数")

    order_no = generate_order_no(db)
    cur = db.execute(
        """
        INSERT INTO orders (order_no, board_no, board_result_id, sheet_id, version_id,
                            version_no, snapshot_low_mm, snapshot_high_mm,
                            snapshot_width_mm, allowed_width_mm, start_point,
                            end_point, qty, maker, note)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """,
        (
            order_no,
            current["board_no"],
            current["id"],
            current["sheet_id"],
            current["version_id"],
            current["version_no"],
            current["low_mm"],
            current["high_mm"],
            current["width_mm"],
            current["allowed_width_mm"],
            current["start_point"],
            current["end_point"],
            qty,
            maker.strip(),
            note.strip(),
        ),
    )
    db.commit()
    return get_order(db, cur.lastrowid)  # type: ignore[return-value]


# ---------------------------------------------------------------------------
# 合批下料
# ---------------------------------------------------------------------------

class CutValidationError(ValueError):
    """合批下料录入不合法；``errors`` 为面向用户的中文错误列表。"""

    def __init__(self, errors: list[str]):
        super().__init__("; ".join(errors))
        self.errors = errors


def order_pending(order: sqlite3.Row | dict) -> int:
    """待排件数 = 领用数量 - 已排件数。"""
    return int(order["qty"]) - int(order["scheduled_qty"])


def list_cuttable_orders(db: sqlite3.Connection) -> list[dict]:
    """合批选单页数据：仍有待排件数的领用单，附待排数与坯长。"""
    rows = list_orders(db)
    out: list[dict] = []
    for o in rows:
        pending = order_pending(o)
        if pending <= 0:
            continue
        d = dict(o)
        d["pending"] = pending
        d["blank_len_mm"] = blank_len_of(o["snapshot_high_mm"])
        out.append(d)
    return out


def _coerce_int(raw, label: str, errors: list[str], *, minimum: int | None = None,
                maximum: int | None = None) -> int | None:
    if isinstance(raw, bool):
        errors.append(f"{label}必须是整数")
        return None
    if isinstance(raw, int):
        value = raw
    else:
        s = str(raw if raw is not None else "").strip()
        if not s:
            errors.append(f"{label}不能为空")
            return None
        try:
            value = int(s)
        except ValueError:
            try:
                f = float(s)
            except ValueError:
                errors.append(f"{label}“{s}”不是有效整数")
                return None
            if not f.is_integer():
                errors.append(f"{label}“{s}”不是有效整数")
                return None
            value = int(f)
    if minimum is not None and value < minimum:
        errors.append(f"{label}不能小于 {minimum}")
        return None
    if maximum is not None and value > maximum:
        errors.append(f"{label}不能大于 {maximum}")
        return None
    return value


def _coerce_float(raw, label: str, errors: list[str], *, minimum: float | None = None,
                  maximum: float | None = None) -> float | None:
    try:
        value = float(str(raw if raw is not None else "").strip())
    except (TypeError, ValueError):
        errors.append(f"{label}必须是有效数字（毫米）")
        return None
    if value != value or value in (float("inf"), float("-inf")):
        errors.append(f"{label}超出范围")
        return None
    if minimum is not None and value < minimum:
        errors.append(f"{label}不能小于 {minimum}")
        return None
    if maximum is not None and value > maximum:
        errors.append(f"{label}不能大于 {maximum}")
        return None
    return value


def create_cut_preview(
    db: sqlite3.Connection,
    items: list[dict],
    stock_len_mm,
    stock_count,
    kerf_mm,
) -> dict:
    """合批试算：校验选单与原料参数，求最少根数排法并登记方案 token。

    返回 ``ok=True`` 时含 ``token`` 与 ``plan``；``ok=False`` 表示缺料
    （``reason`` 为中文说明）。录入不合法抛 :class:`CutValidationError`。
    """
    errors: list[str] = []
    stock_len = _coerce_float(stock_len_mm, "原料长度", errors,
                              minimum=1.0, maximum=1_000_000.0)
    count = _coerce_int(stock_count, "可用根数", errors, minimum=1, maximum=9999)
    kerf = _coerce_float(kerf_mm, "锯缝", errors, minimum=0.0, maximum=1000.0)

    enriched: list[dict] = []
    seen: set[int] = set()
    for raw in items or []:
        oid = _coerce_int(raw.get("order_id"), "领用单编号", errors)
        qty = _coerce_int(raw.get("qty"), "本批件数", errors, minimum=0,
                          maximum=MAX_BATCH_PIECES)
        if oid is None or qty is None:
            continue
        if qty == 0:
            continue
        if oid in seen:
            errors.append(f"领用单 #{oid} 重复选择")
            continue
        seen.add(oid)
        order = get_order(db, oid)
        if order is None:
            errors.append(f"领用单 #{oid} 不存在")
            continue
        pending = order_pending(order)
        if qty > pending:
            errors.append(
                f"领用单 {order['order_no']} 待排 {pending} 件，本批要切 {qty} 件，超出余量"
            )
            continue
        enriched.append(
            {
                "order_id": order["id"],
                "order_no": order["order_no"],
                "qty": qty,
                "blank_len_mm": blank_len_of(order["snapshot_high_mm"]),
                "pending": pending,
            }
        )

    total = sum(e["qty"] for e in enriched)
    if total == 0:
        errors.append("本批至少要选择 1 件待排料")
    if total > MAX_BATCH_PIECES:
        errors.append(f"本批合计 {total} 件，超过单批上限 {MAX_BATCH_PIECES} 件")
    if errors:
        raise CutValidationError(errors)

    params = {
        "stock_len_mm": stock_len,
        "stock_count": count,
        "kerf_mm": kerf,
    }
    pieces = [
        CutPiece(e["order_no"], e["blank_len_mm"])
        for e in enriched
        for _ in range(e["qty"])
    ]
    plan = solve_cutting(pieces, stock_len, count, kerf)
    if not plan["ok"]:
        return {"ok": False, "reason": plan["reason"], "detail": plan,
                "items": enriched, "params": params}

    token = uuid.uuid4().hex
    payload = {"items": enriched, "plan": plan, **params}
    db.execute(
        "INSERT INTO cut_previews (token, payload_json, created_at) VALUES (?,?,?)",
        (token, json.dumps(payload, ensure_ascii=False), now_str()),
    )
    db.commit()
    return {"ok": True, "token": token, "plan": plan, "items": enriched,
            "params": params}


def generate_batch_no(db: sqlite3.Connection) -> str:
    prefix = "PL-" + datetime.now().strftime("%Y%m%d") + "-"
    row = db.execute(
        "SELECT batch_no FROM cut_batches WHERE batch_no LIKE ? "
        "ORDER BY batch_no DESC LIMIT 1",
        (prefix + "%",),
    ).fetchone()
    seq = 1
    if row:
        try:
            seq = int(row["batch_no"].rsplit("-", 1)[-1]) + 1
        except ValueError:
            seq = 1
    return f"{prefix}{seq:03d}"


def commit_cut_batch(
    db: sqlite3.Connection,
    payload: dict,
    preview_token: str,
    confirmer: str,
    *,
    batch_no: str | None = None,
    created_at: str | None = None,
) -> tuple[int, str]:
    """把排料表与各单待排扣减写入库（调用方负责事务与提交）。"""
    created_at = created_at or now_str()
    batch_no = batch_no or generate_batch_no(db)
    plan = payload["plan"]
    cur = db.execute(
        """
        INSERT INTO cut_batches (batch_no, preview_token, stock_len_mm, stock_count,
                                 kerf_mm, stocks_used, total_pieces, confirmer,
                                 created_at)
        VALUES (?,?,?,?,?,?,?,?,?)
        """,
        (
            batch_no,
            preview_token,
            payload["stock_len_mm"],
            payload["stock_count"],
            payload["kerf_mm"],
            plan["stocks_used"],
            plan["total_pieces"],
            (confirmer or "").strip(),
            created_at,
        ),
    )
    batch_id = cur.lastrowid

    order_ids = {item["order_no"]: item["order_id"] for item in payload["items"]}
    for item in payload["items"]:
        db.execute(
            "INSERT INTO cut_batch_orders (batch_id, order_id, order_no, "
            "blank_len_mm, qty) VALUES (?,?,?,?,?)",
            (batch_id, item["order_id"], item["order_no"], item["blank_len_mm"],
             item["qty"]),
        )
        # 与排料表同一事务扣减各单待排件数。
        db.execute(
            "UPDATE orders SET scheduled_qty = scheduled_qty + ? WHERE id=?",
            (item["qty"], item["order_id"]),
        )
    for stock in plan["stocks"]:
        cur = db.execute(
            "INSERT INTO cut_batch_stocks (batch_id, stock_seq, used_mm, "
            "remainder_mm) VALUES (?,?,?,?)",
            (batch_id, stock["seq"], stock["used_mm"], stock["remainder_mm"]),
        )
        stock_id = cur.lastrowid
        for seq, piece in enumerate(stock["pieces"]):
            db.execute(
                "INSERT INTO cut_batch_pieces (stock_id, seq, order_id, order_no, "
                "blank_len_mm) VALUES (?,?,?,?,?)",
                (stock_id, seq, order_ids[piece["order_no"]], piece["order_no"],
                 piece["blank_len_mm"]),
            )
    return batch_id, batch_no


def confirm_cut_preview(
    db: sqlite3.Connection, token: str, confirmer: str = ""
) -> dict:
    """工长确认：排料表 + 各单待排扣减在同一事务入账。

    - 同一方案（同一 token）重复确认：直接返回已入账批次，不重复扣减；
    - 确认时若另一批已先扣减导致余量不足：整批退回，列出余量不足的单号
      与当前待排件数，不产生任何写入。
    """
    token = (token or "").strip()
    preview = db.execute(
        "SELECT * FROM cut_previews WHERE token=?", (token,)
    ).fetchone()
    if preview is None:
        raise LookupError("排料方案不存在或已失效，请重新试算")

    existing = db.execute(
        "SELECT * FROM cut_batches WHERE preview_token=?", (token,)
    ).fetchone()
    if existing is not None:
        return {"confirmed": True, "idempotent": True,
                "batch_id": existing["id"], "batch_no": existing["batch_no"]}

    payload = json.loads(preview["payload_json"])
    try:
        db.execute("BEGIN IMMEDIATE")
        # 事务内再查一次：并发下同 token 只入账一批。
        existing = db.execute(
            "SELECT * FROM cut_batches WHERE preview_token=?", (token,)
        ).fetchone()
        if existing is not None:
            db.commit()
            return {"confirmed": True, "idempotent": True,
                    "batch_id": existing["id"], "batch_no": existing["batch_no"]}

        shortages: list[dict] = []
        for item in payload["items"]:
            row = db.execute(
                "SELECT order_no, qty, scheduled_qty FROM orders WHERE id=?",
                (item["order_id"],),
            ).fetchone()
            pending = 0 if row is None else order_pending(row)
            if item["qty"] > pending:
                shortages.append(
                    {
                        "order_no": item["order_no"] if row is None else row["order_no"],
                        "pending": pending,
                        "requested": item["qty"],
                    }
                )
        if shortages:
            # 余量不足：整批退回，不落任何数据。
            db.rollback()
            return {"confirmed": False, "shortages": shortages}

        batch_id, batch_no = commit_cut_batch(db, payload, token, confirmer)
        db.commit()
        return {"confirmed": True, "idempotent": False,
                "batch_id": batch_id, "batch_no": batch_no}
    except Exception:
        db.rollback()
        raise


def list_cut_batches(db: sqlite3.Connection) -> list[sqlite3.Row]:
    return list(
        db.execute("SELECT * FROM cut_batches ORDER BY id DESC LIMIT 200")
    )


def get_cut_batch(db: sqlite3.Connection, batch_id: int) -> sqlite3.Row | None:
    return db.execute("SELECT * FROM cut_batches WHERE id=?", (batch_id,)).fetchone()


def get_cut_batch_detail(db: sqlite3.Connection, batch_id: int) -> dict | None:
    batch = get_cut_batch(db, batch_id)
    if batch is None:
        return None
    items = list(
        db.execute(
            "SELECT * FROM cut_batch_orders WHERE batch_id=? ORDER BY id",
            (batch_id,),
        )
    )
    stocks: list[dict] = []
    for s in db.execute(
        "SELECT * FROM cut_batch_stocks WHERE batch_id=? ORDER BY stock_seq",
        (batch_id,),
    ):
        pieces = list(
            db.execute(
                "SELECT * FROM cut_batch_pieces WHERE stock_id=? ORDER BY seq, id",
                (s["id"],),
            )
        )
        stocks.append({"stock": s, "pieces": pieces})
    return {"batch": batch, "items": items, "stocks": stocks}
