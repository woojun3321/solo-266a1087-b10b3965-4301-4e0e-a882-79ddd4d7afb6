"""FastAPI 入口：版本化发布、整批替换、同版一致性查询。

并发与原子性：
- 重活（几何核查、井归属重算）在写事务之外基于 base 版本快照完成；
- 写事务用 BEGIN IMMEDIATE 串行化，进入后先核对 meta.current_revision
  仍等于 base_revision，不等则回滚返回 409 —— 同版并发修订只成功一份；
- 版本行、宗地行、井归属行、版本指针在同一个事务里提交，失败/重启不留半版。
"""
from __future__ import annotations

import json
import sqlite3
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Any, Optional

from fastapi import FastAPI, Query
from fastapi.responses import JSONResponse

from .db import connect, init_db
from .geo import attribute_wells, parse_point, parse_polygon, validate_tiling
from .lineage import validate_split_merge
from .schemas import InitRequest, ReplaceRequest, SplitMergeRequest, MAX_PARCELS


@asynccontextmanager
async def lifespan(_: FastAPI):
    init_db()
    yield


app = FastAPI(
    title="宗地边界与地下水采样井归属发布 API",
    version="1.0.0",
    lifespan=lifespan,
)


# ---------------------------------------------------------------- 工具

def _err(status: int, payload: dict) -> JSONResponse:
    return JSONResponse(status_code=status, content={"detail": payload})


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _current_revision(conn: sqlite3.Connection) -> Optional[int]:
    row = conn.execute("SELECT current_revision FROM meta WHERE id = 1").fetchone()
    return int(row[0]) if row is not None else None


def _load_region(conn: sqlite3.Connection) -> dict:
    row = conn.execute("SELECT geojson FROM regions WHERE id = 1").fetchone()
    return json.loads(row[0])


def _load_parcels(conn: sqlite3.Connection, revision: int) -> dict[str, dict]:
    rows = conn.execute(
        "SELECT parcel_id, geojson FROM parcels WHERE revision = ? ORDER BY parcel_id",
        (revision,),
    ).fetchall()
    return {r[0]: json.loads(r[1]) for r in rows}


def _load_well_geoms(conn: sqlite3.Connection) -> dict[str, dict]:
    rows = conn.execute("SELECT well_id, geojson FROM wells ORDER BY well_id").fetchall()
    return {r[0]: json.loads(r[1]) for r in rows}


def _published_revisions(conn: sqlite3.Connection) -> list[int]:
    rows = conn.execute("SELECT revision FROM versions ORDER BY revision").fetchall()
    return [int(r[0]) for r in rows]


def _used_parcel_ids(conn: sqlite3.Connection) -> set[str]:
    """所有已发布修订中出现过的宗地编号（含已退役的旧号）。"""
    rows = conn.execute("SELECT DISTINCT parcel_id FROM parcels").fetchall()
    return {r[0] for r in rows}


def _lineage_edges(conn: sqlite3.Connection, target: int) -> list[sqlite3.Row]:
    """目标版本及之前所有已发布的分并承接边。"""
    return conn.execute(
        "SELECT revision, group_no, change_type, old_parcel_id, new_parcel_id "
        "FROM parcel_lineage WHERE revision <= ? "
        "ORDER BY revision, group_no, new_parcel_id",
        (target,),
    ).fetchall()


def _resolve_successors(edges: list[sqlite3.Row],
                        parcel_id: str) -> tuple[list[str], list[sqlite3.Row]]:
    """沿承接边求传递闭包：跨多次分并解析到目标版本仍在用的编号（去重）。

    承接边是单调的（旧号退役后永不复活、新号不得复用），因此从原号出发
    广度优先遍历一定终止；同一编号可经多条路径到达，结果按编号去重。
    """
    outgoing: dict[str, list[sqlite3.Row]] = {}
    for row in edges:
        outgoing.setdefault(row["old_parcel_id"], []).append(row)

    seen_edges: list[sqlite3.Row] = []
    queue = [parcel_id]
    visited = {parcel_id}
    leaves: set[str] = set()
    while queue:
        node = queue.pop(0)
        children = outgoing.get(node)
        if not children:
            if node != parcel_id:
                leaves.add(node)
            continue
        for row in children:
            seen_edges.append(row)
            child = row["new_parcel_id"]
            if child not in visited:
                visited.add(child)
                queue.append(child)
    return sorted(leaves), seen_edges


def _load_attributions(conn: sqlite3.Connection, revision: int) -> dict[str, dict]:
    rows = conn.execute(
        "SELECT well_id, status, parcel_id, candidates FROM well_attributions "
        "WHERE revision = ? ORDER BY well_id",
        (revision,),
    ).fetchall()
    return {
        r[0]: {"status": r[1], "parcel_id": r[2], "candidates": json.loads(r[3])}
        for r in rows
    }


def _insert_version(conn: sqlite3.Connection, revision: int,
                    parcels: dict[str, dict], attributions: dict[str, dict],
                    region: Optional[dict], wells: Optional[dict[str, dict]],
                    lineage: Optional[list[tuple[int, str, str, str]]] = None) -> None:
    """在已开启的事务内写入一个完整版本（不含 meta 指针）。"""
    if region is not None:
        conn.execute("INSERT INTO regions (id, geojson) VALUES (1, ?)",
                     (json.dumps(region),))
    if wells is not None:
        conn.executemany(
            "INSERT INTO wells (well_id, geojson) VALUES (?, ?)",
            [(wid, json.dumps(g)) for wid, g in wells.items()],
        )
    conn.execute(
        "INSERT INTO versions (revision, created_at, parcel_count, well_count) "
        "VALUES (?, ?, ?, ?)",
        (revision, _now(), len(parcels),
         len(wells) if wells is not None else len(attributions)),
    )
    conn.executemany(
        "INSERT INTO parcels (revision, parcel_id, geojson) VALUES (?, ?, ?)",
        [(revision, pid, json.dumps(g)) for pid, g in parcels.items()],
    )
    conn.executemany(
        "INSERT INTO well_attributions (revision, well_id, status, parcel_id, candidates) "
        "VALUES (?, ?, ?, ?, ?)",
        [(revision, wid, a["status"], a["parcel_id"], json.dumps(a["candidates"]))
         for wid, a in attributions.items()],
    )
    if lineage:
        conn.executemany(
            "INSERT INTO parcel_lineage "
            "(revision, group_no, change_type, old_parcel_id, new_parcel_id) "
            "VALUES (?, ?, ?, ?, ?)",
            [(revision, group_no, change_type, old_id, new_id)
             for group_no, change_type, old_id, new_id in lineage],
        )


def _validation_error(reasons: list[dict], *, gap_area: Optional[float] = None,
                      overlaps: Optional[list] = None,
                      overlap_parcel_ids: Optional[list] = None) -> JSONResponse:
    return _err(422, {
        "error": "validation_failed",
        "message": "整批新边界未通过核查，当前版本保持不变",
        "gap_area": gap_area,
        "overlaps": overlaps or [],
        "overlap_parcel_ids": overlap_parcel_ids or [],
        "reasons": reasons,
    })


def _well_summary(attributions: dict[str, dict]) -> dict:
    summary = {"assigned": 0, "pending": 0, "uncovered": 0}
    for a in attributions.values():
        summary[a["status"]] += 1
    return summary


def _parse_parcels(items, reasons: list[dict]) -> tuple[dict[str, Any], dict[str, dict]]:
    """解析一批宗地几何，把重复编号与几何错误追加到 reasons。

    返回 (id -> shapely Polygon, id -> 原始 GeoJSON)。
    """
    geoms: dict[str, Any] = {}
    geojson_by_id: dict[str, dict] = {}
    for p in items:
        if p.id in geojson_by_id:
            reasons.append({"code": "duplicate_parcel_id", "parcel_id": p.id,
                            "message": f"宗地编号 {p.id} 在请求中重复"})
            continue
        geom, errs = parse_polygon(p.geometry, parcel_id=p.id, label=f"宗地 {p.id}")
        reasons.extend(errs)
        if geom is not None:
            geoms[p.id] = geom
            geojson_by_id[p.id] = p.geometry
    return geoms, geojson_by_id


# ---------------------------------------------------------------- 首次提交

@app.post("/v1/init", status_code=201)
def initialize(req: InitRequest):
    reasons: list[dict] = []

    region_geom, errs = parse_polygon(req.region, label="区域")
    reasons.extend(errs)

    parcel_geoms, parcel_gj = _parse_parcels(req.parcels, reasons)

    well_geoms: dict[str, Any] = {}
    well_gj: dict[str, dict] = {}
    for w in req.wells:
        if w.id in well_gj:
            reasons.append({"code": "duplicate_well_id", "well_id": w.id,
                            "message": f"井编号 {w.id} 在请求中重复"})
            continue
        geom, errs = parse_point(w.geometry, well_id=w.id, label=f"井 {w.id}")
        reasons.extend(errs)
        if geom is not None:
            well_geoms[w.id] = geom
            well_gj[w.id] = w.geometry

    tiling = None
    if region_geom is not None and len(parcel_geoms) == len(req.parcels):
        tiling = validate_tiling(parcel_geoms, region_geom)
        reasons.extend(tiling.reasons)
    if reasons:
        return _validation_error(
            reasons,
            gap_area=tiling.gap_area if tiling else None,
            overlaps=tiling.overlaps if tiling else None,
            overlap_parcel_ids=tiling.overlap_parcel_ids if tiling else None,
        )

    attributions = attribute_wells(well_geoms, parcel_geoms)

    conn = connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            if _current_revision(conn) is not None:
                conn.execute("ROLLBACK")
                return _err(409, {"error": "already_initialized",
                                  "message": "数据集已完成首次提交，不能重复初始化"})
            _insert_version(conn, 1, parcel_gj, attributions,
                            region=req.region, wells=well_gj)
            conn.execute("INSERT INTO meta (id, current_revision) VALUES (1, 1)")
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    finally:
        conn.close()

    return {"revision": 1, "parcel_count": len(parcel_gj),
            "well_count": len(well_gj), "well_summary": _well_summary(attributions)}


# ---------------------------------------------------------------- 整批替换

@app.put("/v1/parcels")
def replace_parcels(req: ReplaceRequest):
    # 1) 读取 base 版本快照（读事务，不阻塞他人）
    conn = connect()
    try:
        current = _current_revision(conn)
        if current is None:
            return _err(404, {"error": "not_initialized",
                              "message": "尚未首次提交，请先调用 POST /v1/init"})
        if req.base_revision != current:
            return _err(409, {
                "error": "revision_conflict",
                "message": f"所见修订号 {req.base_revision} 已过期，当前为 {current}，"
                           "请重新读取后再提交",
                "current_revision": current,
                "base_revision": req.base_revision,
            })
        region_gj = _load_region(conn)
        old_parcel_gj = _load_parcels(conn, current)
        well_gj = _load_well_geoms(conn)
    finally:
        conn.close()

    # 2) 应用整批替换：只允许替换当前版本中存在的宗地
    reasons: list[dict] = []
    region_geom, _ = parse_polygon(region_gj, label="区域")
    old_geoms = {}
    for pid, gj in old_parcel_gj.items():
        geom, _ = parse_polygon(gj, parcel_id=pid, label=f"宗地 {pid}")
        old_geoms[pid] = geom

    new_geoms = dict(old_geoms)
    new_parcel_gj = dict(old_parcel_gj)
    seen: set[str] = set()
    for p in req.parcels:
        if p.id in seen:
            reasons.append({"code": "duplicate_parcel_id", "parcel_id": p.id,
                            "message": f"宗地编号 {p.id} 在请求中重复"})
            continue
        seen.add(p.id)
        if p.id not in old_parcel_gj:
            reasons.append({"code": "unknown_parcel_id", "parcel_id": p.id,
                            "message": f"宗地 {p.id} 在当前版本中不存在，"
                                       "只能整批替换已有宗地"})
            continue
        geom, errs = parse_polygon(p.geometry, parcel_id=p.id, label=f"宗地 {p.id}")
        reasons.extend(errs)
        if geom is not None:
            new_geoms[p.id] = geom
            new_parcel_gj[p.id] = p.geometry
    if reasons:
        return _validation_error(reasons)

    # 3) 相邻宗地联改按整批新边界核查
    tiling = validate_tiling(new_geoms, region_geom)
    if not tiling.ok:
        return _validation_error(
            tiling.reasons,
            gap_area=tiling.gap_area,
            overlaps=tiling.overlaps,
            overlap_parcel_ids=tiling.overlap_parcel_ids,
        )

    # 4) 依新版边界重算全部井归属
    well_geoms = {}
    for wid, gj in well_gj.items():
        geom, _ = parse_point(gj, well_id=wid, label=f"井 {wid}")
        well_geoms[wid] = geom
    attributions = attribute_wells(well_geoms, new_geoms)

    # 5) 乐观并发提交：同版并发修订只成功一份
    new_revision = current + 1
    conn = connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            if _current_revision(conn) != req.base_revision:
                conn.execute("ROLLBACK")
                return _err(409, {
                    "error": "revision_conflict",
                    "message": "提交期间已有其他修订发布，本次修订作废，请基于新版重试",
                    "current_revision": _current_revision(conn),
                    "base_revision": req.base_revision,
                })
            _insert_version(conn, new_revision, new_parcel_gj, attributions,
                            region=None, wells=None)
            cur = conn.execute(
                "UPDATE meta SET current_revision = ? WHERE id = 1 AND current_revision = ?",
                (new_revision, req.base_revision),
            )
            if cur.rowcount != 1:
                conn.execute("ROLLBACK")
                return _err(409, {"error": "revision_conflict",
                                  "message": "版本指针已被其他修订更新",
                                  "base_revision": req.base_revision})
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    finally:
        conn.close()

    return {"revision": new_revision, "parcel_count": len(new_parcel_gj),
            "well_count": len(well_gj), "well_summary": _well_summary(attributions)}


# ---------------------------------------------------------------- 分宗 / 并宗发布

@app.post("/v1/split-merge")
@app.put("/v1/split-merge")
def publish_split_merge(req: SplitMergeRequest):
    """发布一批分宗/并宗：新边界、重算井归属、承接连线同版生效。

    每组只允许 1→N（拆宗）或 N→1（并宗）。整批校验与写入都是全有或全无：
    任一组的形态/编号/范围失败、基准修订过期、或写入异常，整批不生效。
    """
    return _publish_split_merge(req)


@app.post("/v1/parcels/split-merge")
@app.put("/v1/parcels/split-merge")
def publish_split_merge_alt(req: SplitMergeRequest):
    """`/v1/split-merge` 的别名（与宗地资源路径对齐）。"""
    return _publish_split_merge(req)


def _publish_split_merge(req: SplitMergeRequest):
    # 1) 读取 base 版本快照（读事务，不阻塞他人）
    conn = connect()
    try:
        current = _current_revision(conn)
        if current is None:
            return _err(404, {"error": "not_initialized",
                              "message": "尚未首次提交，请先调用 POST /v1/init"})
        if req.base_revision != current:
            return _err(409, {
                "error": "revision_conflict",
                "message": f"所见修订号 {req.base_revision} 已过期，当前为 {current}，"
                           "请重新读取后再提交",
                "current_revision": current,
                "base_revision": req.base_revision,
            })
        region_gj = _load_region(conn)
        base_parcel_gj = _load_parcels(conn, current)
        used_ids = _used_parcel_ids(conn)
        well_gj = _load_well_geoms(conn)
    finally:
        conn.close()

    region_geom, _ = parse_polygon(region_gj, label="区域")
    base_geoms: dict[str, Any] = {}
    for pid, gj in base_parcel_gj.items():
        geom, _ = parse_polygon(gj, parcel_id=pid, label=f"宗地 {pid}")
        base_geoms[pid] = geom

    # 2) 校验整批分并（旧号唯一、新号唯一且未用过、每组范围一致、整版核查）
    report = validate_split_merge(
        req.groups, base_parcel_gj, base_geoms, region_geom, used_ids,
    )
    if not report.ok:
        tiling = report.tiling
        return _err(422, {
            "error": "validation_failed",
            "message": "分并批次未通过核查，当前版本保持不变",
            "gap_area": tiling.gap_area if tiling else None,
            "overlaps": tiling.overlaps if tiling else [],
            "overlap_parcel_ids": tiling.overlap_parcel_ids if tiling else [],
            "reasons": report.reasons,
        })
    if len(report.new_parcels) > MAX_PARCELS:
        return _err(422, {
            "error": "validation_failed",
            "message": "分并批次未通过核查，当前版本保持不变",
            "gap_area": None, "overlaps": [], "overlap_parcel_ids": [],
            "reasons": [{"code": "overflow",
                         "message": f"分并后宗地数量 {len(report.new_parcels)} "
                                    f"超过上限 {MAX_PARCELS}",
                         "parcel_count": len(report.new_parcels)}],
        })

    # 3) 依新版边界重算全部井归属
    well_geoms = {}
    for wid, gj in well_gj.items():
        geom, _ = parse_point(gj, well_id=wid, label=f"井 {wid}")
        well_geoms[wid] = geom
    attributions = attribute_wells(well_geoms, report.new_geoms)

    # 4) 乐观并发提交：同版并发修订只成功一份；版本/宗地/井归属/承接连线同事务
    new_revision = current + 1
    conn = connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            if _current_revision(conn) != req.base_revision:
                conn.execute("ROLLBACK")
                return _err(409, {
                    "error": "revision_conflict",
                    "message": "提交期间已有其他修订发布，本次修订作废，请基于新版重试",
                    "current_revision": _current_revision(conn),
                    "base_revision": req.base_revision,
                })
            _insert_version(conn, new_revision, report.new_parcels, attributions,
                            region=None, wells=None,
                            lineage=report.lineage_rows)
            cur = conn.execute(
                "UPDATE meta SET current_revision = ? WHERE id = 1 AND current_revision = ?",
                (new_revision, req.base_revision),
            )
            if cur.rowcount != 1:
                conn.execute("ROLLBACK")
                return _err(409, {"error": "revision_conflict",
                                  "message": "版本指针已被其他修订更新",
                                  "base_revision": req.base_revision})
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    finally:
        conn.close()

    return {
        "revision": new_revision,
        "parcel_count": len(report.new_parcels),
        "well_count": len(well_gj),
        "well_summary": _well_summary(attributions),
        "groups": [
            {
                "group_no": g.group_no,
                "change_type": g.change_type,
                "retired_parcel_ids": g.old_ids,
                "created_parcel_ids": g.new_ids,
            }
            for g in report.groups
        ],
        "lineage": [
            {
                "group_no": group_no,
                "change_type": change_type,
                "old_parcel_id": old_id,
                "new_parcel_id": new_id,
            }
            for group_no, change_type, old_id, new_id in report.lineage_rows
        ],
    }


# ---------------------------------------------------------------- 承接查询

@app.get("/v1/parcels/{parcel_id}/successors")
def get_successors(
    parcel_id: str,
    revision: Optional[int] = Query(None, ge=1, alias="revision"),
    target_revision: Optional[int] = Query(None, ge=1),
    rev: Optional[int] = Query(None, ge=1),
    target: Optional[int] = Query(None, ge=1),
    version: Optional[int] = Query(None, ge=1),
):
    """返回该宗地号在指定版本中仍在用的全部承接编号（沿已发布分并记录去重）。

    - 原号在该版本仍在用 → 返回原号；
    - 原号在该版本尚未出现（晚于该版本才启用）→ 404 not_found；
    - 原号在该版本已退役 → 沿该版及之前的已发布承接连线求闭包。

    目标版本可用 `revision`（或 `target_revision` / `rev` / `target` /
    `version`）指定；省略时默认为当前版本。
    """
    wanted = _pick_revision(revision, target_revision, rev, target, version)
    return _query_successors(parcel_id, wanted)


def _pick_revision(*values: Optional[int]) -> Optional[int]:
    for value in values:
        if value is not None:
            return value
    return None


@app.get("/v1/successors")
def get_successors_query(
    parcel_id: Optional[str] = Query(None, min_length=1),
    id: Optional[str] = Query(None, min_length=1),                # noqa: A002
    parcel_no: Optional[str] = Query(None, min_length=1),
    parcelId: Optional[str] = Query(None, min_length=1),          # noqa: N803
    revision: Optional[int] = Query(None, ge=1),
    target_revision: Optional[int] = Query(None, ge=1),
    rev: Optional[int] = Query(None, ge=1),
    target: Optional[int] = Query(None, ge=1),
    version: Optional[int] = Query(None, ge=1),
):
    """承接查询的 query 形式（等价于 `/v1/parcels/{id}/successors?revision=`）。"""
    pid = parcel_id or id or parcel_no or parcelId
    if not pid:
        return _err(422, {"error": "missing_parcel_id",
                          "message": "缺少宗地号参数 parcel_id"})
    wanted = _pick_revision(revision, target_revision, rev, target, version)
    return _query_successors(pid, wanted)


@app.get("/v1/parcels/successors")
def get_successors_query_alt(
    parcel_id: str = Query(..., min_length=1),
    revision: Optional[int] = Query(None, ge=1),
    target_revision: Optional[int] = Query(None, ge=1),
):
    """`/v1/successors` 的资源化别名。"""
    wanted = _pick_revision(revision, target_revision)
    return _query_successors(parcel_id, wanted)


@app.get("/v1/revisions/{revision}/parcels/{parcel_id}/successors")
def get_successors_in_revision(parcel_id: str, revision: int):
    """把目标版本放在路径里的别名。"""
    return _query_successors(parcel_id, revision)


@app.get("/v1/split-merge")
def list_split_merge_records(revision: Optional[int] = Query(None, ge=1)):
    """列出已发布的分并承接记录（默认当前版本及之前）。"""
    conn = connect()
    try:
        conn.execute("BEGIN")
        try:
            current = _current_revision(conn)
            if current is None:
                conn.execute("ROLLBACK")
                return _err(404, {"error": "not_initialized",
                                  "message": "尚未首次提交"})
            target = current if revision is None else revision
            if target > current or (revision is not None and conn.execute(
                "SELECT 1 FROM versions WHERE revision = ?", (target,)
            ).fetchone() is None):
                conn.execute("ROLLBACK")
                return _err(404, {"error": "revision_not_found",
                                  "message": f"版本 {target} 不存在",
                                  "revision": target,
                                  "current_revision": current})
            rows = conn.execute(
                "SELECT revision, group_no, change_type, old_parcel_id, new_parcel_id "
                "FROM parcel_lineage WHERE revision <= ? "
                "ORDER BY revision, group_no, old_parcel_id, new_parcel_id",
                (target,),
            ).fetchall()
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    finally:
        conn.close()
    return {
        "revision": target,
        "current_revision": current,
        "lineage": [dict(row) for row in rows],
    }


def _query_successors(parcel_id: str, wanted: Optional[int]):
    conn = connect()
    try:
        conn.execute("BEGIN")
        try:
            current = _current_revision(conn)
            if current is None:
                conn.execute("ROLLBACK")
                return _err(404, {"error": "not_initialized",
                                  "message": "尚未首次提交"})
            if wanted is None:
                revision = current
            else:
                revision = wanted
                if revision > current or conn.execute(
                    "SELECT 1 FROM versions WHERE revision = ?", (revision,)
                ).fetchone() is None:
                    conn.execute("ROLLBACK")
                    return _err(404, {
                        "error": "revision_not_found",
                        "message": f"版本 {revision} 不存在",
                        "revision": revision, "current_revision": current,
                    })

            in_target = conn.execute(
                "SELECT 1 FROM parcels WHERE revision = ? AND parcel_id = ?",
                (revision, parcel_id),
            ).fetchone() is not None
            # 该编号首次启用（或首次提交）的版本；None 表示从未出现。
            first_row = conn.execute(
                "SELECT MIN(revision) FROM parcels WHERE parcel_id = ?", (parcel_id,)
            ).fetchone()
            first_revision = first_row[0] if first_row else None
            edges = _lineage_edges(conn, revision)
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    finally:
        conn.close()

    if in_target:
        status = "in_use"
        successors = [parcel_id]
        lineage: list[sqlite3.Row] = []
    elif first_revision is None or first_revision > revision:
        return _err(404, {
            "error": "parcel_not_found",
            "message": f"宗地号 {parcel_id} 在版本 {revision} 尚未出现",
            "parcel_id": parcel_id, "revision": revision,
        })
    else:
        # 沿已发布承接连线求闭包：跨多次分并也一并解析并去重。
        successors, lineage = _resolve_successors(edges, parcel_id)
        if not successors:
            return _err(409, {
                "error": "lineage_incomplete",
                "message": f"宗地号 {parcel_id} 已退役，但未能解析出版本 {revision} "
                           "仍在用的承接编号",
                "parcel_id": parcel_id, "revision": revision,
            })
        status = "retired"

    return {
        "parcel_id": parcel_id,
        "revision": revision,
        "target_revision": revision,
        "current_revision": current,
        "status": status,
        "in_use": status == "in_use",
        "parcel_ids": successors,
        "successors": successors,
        "successor_parcel_ids": successors,
        "lineage": [
            {
                "revision": row["revision"],
                "group_no": row["group_no"],
                "change_type": row["change_type"],
                "old_parcel_id": row["old_parcel_id"],
                "new_parcel_id": row["new_parcel_id"],
            }
            for row in lineage
        ],
    }


# ---------------------------------------------------------------- 查询

def _wells_payload(well_gj: dict[str, dict], attributions: dict[str, dict]) -> list[dict]:
    return [
        {"id": wid, "geometry": well_gj[wid], **attributions[wid]}
        for wid in sorted(well_gj)
    ]


@app.get("/v1/current")
def get_current():
    """当前完整版本：区域 + 边界 + 井归属，同一读事务取出，保证同版一致。"""
    conn = connect()
    try:
        conn.execute("BEGIN")
        try:
            revision = _current_revision(conn)
            if revision is None:
                conn.execute("ROLLBACK")
                return _err(404, {"error": "not_initialized",
                                  "message": "尚未首次提交"})
            region = _load_region(conn)
            parcels = _load_parcels(conn, revision)
            well_gj = _load_well_geoms(conn)
            attributions = _load_attributions(conn, revision)
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    finally:
        conn.close()

    return {
        "revision": revision,
        "region": region,
        "parcels": [{"id": pid, "geometry": parcels[pid]} for pid in sorted(parcels)],
        "wells": _wells_payload(well_gj, attributions),
    }


@app.get("/v1/parcels")
def get_parcels():
    """当前宗地边界（响应携带所属修订号）。"""
    conn = connect()
    try:
        revision = _current_revision(conn)
        if revision is None:
            return _err(404, {"error": "not_initialized", "message": "尚未首次提交"})
        parcels = _load_parcels(conn, revision)
    finally:
        conn.close()
    return {"revision": revision,
            "parcels": [{"id": pid, "geometry": parcels[pid]} for pid in sorted(parcels)]}


@app.get("/v1/wells")
def get_wells():
    """当前井归属（响应携带所属修订号，与 /v1/parcels 对号即可验证同版）。"""
    conn = connect()
    try:
        revision = _current_revision(conn)
        if revision is None:
            return _err(404, {"error": "not_initialized", "message": "尚未首次提交"})
        well_gj = _load_well_geoms(conn)
        attributions = _load_attributions(conn, revision)
    finally:
        conn.close()
    return {"revision": revision, "wells": _wells_payload(well_gj, attributions)}


@app.get("/v1/revisions")
def list_revisions():
    conn = connect()
    try:
        rows = conn.execute(
            "SELECT revision, created_at, parcel_count, well_count "
            "FROM versions ORDER BY revision"
        ).fetchall()
    finally:
        conn.close()
    return {"revisions": [dict(r) for r in rows]}


@app.get("/v1/revisions/{revision}")
def get_revision(revision: int):
    """读取指定历史版本（含被替换前的旧版）。"""
    conn = connect()
    try:
        conn.execute("BEGIN")
        try:
            row = conn.execute(
                "SELECT revision, created_at, parcel_count, well_count "
                "FROM versions WHERE revision = ?", (revision,),
            ).fetchone()
            if row is None:
                conn.execute("ROLLBACK")
                return _err(404, {"error": "revision_not_found",
                                  "message": f"版本 {revision} 不存在"})
            region = _load_region(conn)
            parcels = _load_parcels(conn, revision)
            well_gj = _load_well_geoms(conn)
            attributions = _load_attributions(conn, revision)
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    finally:
        conn.close()

    return {
        "revision": row[0],
        "created_at": row[1],
        "region": region,
        "parcels": [{"id": pid, "geometry": parcels[pid]} for pid in sorted(parcels)],
        "wells": _wells_payload(well_gj, attributions),
    }


@app.get("/healthz")
def healthz():
    return {"status": "ok"}
