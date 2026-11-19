"""分宗 / 并宗发布与承接查询的端到端测试。"""
from __future__ import annotations

import sqlite3
import threading

import pytest
from fastapi.testclient import TestClient

from app.main import app


@pytest.fixture()
def env(tmp_path, monkeypatch):
    db = tmp_path / "split.db"
    monkeypatch.setenv("DB_PATH", str(db))
    with TestClient(app, raise_server_exceptions=False) as client:
        yield client, db


def square(x0, y0, x1, y1):
    return {"type": "Polygon",
            "coordinates": [[[x0, y0], [x1, y0], [x1, y1], [x0, y1], [x0, y0]]]}


def point(x, y):
    return {"type": "Point", "coordinates": [x, y]}


REGION = square(0, 0, 100, 100)
P1 = square(0, 0, 50, 100)      # 左半
P2 = square(50, 0, 100, 100)    # 右半

WELLS = [
    {"id": "W-left", "geometry": point(10, 25)},     # P1，拆宗后在 P1-a 内部
    {"id": "W-split", "geometry": point(25, 50)},    # 拆宗后落在 A/B 新共边上
    {"id": "W-edge", "geometry": point(50, 50)},     # P1/P2 共边
    {"id": "W-right", "geometry": point(75, 50)},    # P2
    {"id": "W-out", "geometry": point(150, 50)},
]


def init_ok(client, parcels=None, wells=None):
    r = client.post("/v1/init", json={
        "region": REGION,
        "parcels": parcels if parcels is not None else [
            {"id": "P1", "geometry": P1}, {"id": "P2", "geometry": P2}],
        "wells": WELLS if wells is None else wells,
    })
    assert r.status_code == 201, r.text
    return r.json()


def publish(client, groups, base=None, path="/v1/split-merge"):
    if base is None:
        base = client.get("/v1/current").json()["revision"]
    return client.post(path, json={"base_revision": base, "groups": groups})


def split_group(old, new_defs, group_type=None):
    g = {"old_parcel_ids": [old] if isinstance(old, str) else old,
         "new_parcels": new_defs}
    if group_type:
        g["change_type"] = group_type
    return g


def successors(client, pid, revision, path=None):
    url = path or f"/v1/parcels/{pid}/successors"
    return client.get(url, params={"revision": revision})


# ---------------------------------------------------------------- 发布：拆宗

def test_split_one_into_two(env):
    client, _ = env
    init_ok(client)
    r = publish(client, [split_group("P1", [
        {"id": "P1-a", "geometry": square(0, 0, 50, 50)},
        {"id": "P1-b", "geometry": square(0, 50, 50, 100)},
    ])])
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["revision"] == 2
    assert body["parcel_count"] == 3
    assert body["groups"][0]["change_type"] == "split"
    assert body["groups"][0]["retired_parcel_ids"] == ["P1"]
    assert body["groups"][0]["created_parcel_ids"] == ["P1-a", "P1-b"]

    # 新边界与重算井归属同版生效
    current = client.get("/v1/current").json()
    assert current["revision"] == 2
    assert {p["id"] for p in current["parcels"]} == {"P1-a", "P1-b", "P2"}
    wells = {w["id"]: w for w in current["wells"]}
    assert wells["W-left"]["status"] == "assigned"
    assert wells["W-left"]["parcel_id"] == "P1-a"
    assert wells["W-split"]["status"] == "pending"
    assert wells["W-split"]["candidates"] == ["P1-a", "P1-b"]
    assert wells["W-edge"]["candidates"] == ["P1-a", "P1-b", "P2"]   # 三宗交汇点

    # 历史版本仍可读，旧号在 v1 仍有效
    old = client.get("/v1/revisions/1").json()
    assert {p["id"] for p in old["parcels"]} == {"P1", "P2"}
    assert successors(client, "P1", 1).json()["parcel_ids"] == ["P1"]


# ---------------------------------------------------------------- 发布：并宗

def test_merge_two_into_one(env):
    client, _ = env
    init_ok(client)
    r = publish(client, [split_group(["P1", "P2"], [
        {"id": "P-all", "geometry": square(0, 0, 100, 100)},
    ])])
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["parcel_count"] == 1
    assert body["groups"][0]["change_type"] == "merge"
    wells = {w["id"]: w for w in client.get("/v1/wells").json()["wells"]}
    assert wells["W-edge"]["status"] == "assigned"
    assert wells["W-edge"]["parcel_id"] == "P-all"
    assert wells["W-out"]["status"] == "uncovered"


def test_mixed_split_and_merge_in_one_batch(env):
    client, _ = env
    init_ok(client)
    r = publish(client, [
        split_group("P1", [{"id": "A", "geometry": square(0, 0, 25, 100)},
                           {"id": "B", "geometry": square(25, 0, 50, 100)}]),
        split_group("P2", [{"id": "C1", "geometry": square(50, 0, 75, 100)},
                           {"id": "C2", "geometry": square(75, 0, 100, 100)}]),
    ])
    assert r.status_code == 200, r.text
    assert {p["id"] for p in client.get("/v1/parcels").json()["parcels"]} == {
        "A", "B", "C1", "C2"}
    assert len(r.json()["groups"]) == 2
    assert all(g["change_type"] == "split" for g in r.json()["groups"])


# ---------------------------------------------------------------- 承接查询

def test_successors_after_split(env):
    client, _ = env
    init_ok(client)
    assert publish(client, [split_group("P1", [
        {"id": "P1-a", "geometry": square(0, 0, 50, 50)},
        {"id": "P1-b", "geometry": square(0, 50, 50, 100)},
    ])]).status_code == 200

    r = successors(client, "P1", 2)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "retired" and body["in_use"] is False
    assert body["parcel_ids"] == ["P1-a", "P1-b"]
    assert body["successors"] == ["P1-a", "P1-b"]
    assert [x["new_parcel_id"] for x in body["lineage"]] == ["P1-a", "P1-b"]

    # 承接编号自身在该版仍有效 → 原样返回
    for pid in ("P1-a", "P1-b", "P2"):
        got = successors(client, pid, 2).json()
        assert got["status"] == "in_use" and got["parcel_ids"] == [pid]


def test_successors_across_multiple_revisions(env):
    """跨多次分并：P1 → A,B；再把 A 拆成 A1,A2，查询闭包去重。"""
    client, _ = env
    init_ok(client)
    assert publish(client, [split_group("P1", [
        {"id": "A", "geometry": square(0, 0, 25, 100)},
        {"id": "B", "geometry": square(25, 0, 50, 100)},
    ])]).status_code == 200
    assert publish(client, [split_group("A", [
        {"id": "A1", "geometry": square(0, 0, 25, 50)},
        {"id": "A2", "geometry": square(0, 50, 25, 100)},
    ])], base=2).status_code == 200

    body = successors(client, "P1", 3).json()
    assert body["parcel_ids"] == ["A1", "A2", "B"]

    # 目标版本在中间时，只解析到该版仍在用的编号
    mid = successors(client, "P1", 2).json()
    assert mid["parcel_ids"] == ["A", "B"]
    # 目标版本更早（原号仍有效）
    assert successors(client, "P1", 1).json()["parcel_ids"] == ["P1"]
    # 中间版本的 A 在最新版已退役
    assert successors(client, "A", 3).json()["parcel_ids"] == ["A1", "A2"]

    # 路径别名与 query 形式等价
    alt = client.get("/v1/successors", params={"parcel_id": "P1", "revision": 3})
    assert alt.status_code == 200
    assert alt.json()["parcel_ids"] == ["A1", "A2", "B"]
    alt2 = client.get("/v1/parcels/successors",
                      params={"parcel_id": "P1", "revision": 3})
    assert alt2.status_code == 200
    assert alt2.json()["parcel_ids"] == ["A1", "A2", "B"]
    alt3 = client.get("/v1/revisions/3/parcels/P1/successors")
    assert alt3.status_code == 200
    assert alt3.json()["parcel_ids"] == ["A1", "A2", "B"]
    alt4 = client.get("/v1/successors",
                      params={"id": "P1", "target_revision": 3})
    assert alt4.status_code == 200
    assert alt4.json()["parcel_ids"] == ["A1", "A2", "B"]
    # 默认目标版本为当前版本
    assert client.get("/v1/parcels/P1/successors").json()["parcel_ids"] == [
        "A1", "A2", "B"]
    # 缺少宗地号
    r = client.get("/v1/successors")
    assert r.status_code == 422


def test_merge_successors_lists_single_target(env):
    client, _ = env
    init_ok(client)
    assert publish(client, [split_group(["P1", "P2"], [
        {"id": "M", "geometry": square(0, 0, 100, 100)},
    ])]).status_code == 200
    for pid in ("P1", "P2"):
        body = successors(client, pid, 2).json()
        assert body["parcel_ids"] == ["M"]
    # 合并产生的编号在 v2 有效
    assert successors(client, "M", 2).json()["parcel_ids"] == ["M"]


def test_diamond_merges_dedup_successors(env):
    """一个旧号拆出两块，其中一块又与别的旧号合并 → 承接闭包仍按编号去重。"""
    client, _ = env
    # 初始 3 块：左、右上、右下
    init_ok(client, parcels=[
        {"id": "L", "geometry": square(0, 0, 50, 100)},
        {"id": "T", "geometry": square(50, 0, 100, 50)},
        {"id": "B", "geometry": square(50, 50, 100, 100)},
    ], wells=[])
    # 先把 L 拆成 L1/L2，再把 L1 与 T 并入 M（L2 不动）
    assert publish(client, [
        split_group("L", [
            {"id": "L1", "geometry": square(0, 0, 50, 50)},
            {"id": "L2", "geometry": square(0, 50, 50, 100)}],
        )]).status_code == 200
    assert publish(client, [
        split_group(["L1", "T"], [
            {"id": "M", "geometry": square(0, 0, 100, 50)}]),
        ]).status_code == 200
    body = successors(client, "L", 3).json()
    assert body["parcel_ids"] == ["L2", "M"]
    assert len(body["lineage"]) == 3   # L→L1, L→L2, L1→M
    # T 的承接结果与 L 共享终点 M，但各查各的
    assert successors(client, "T", 3).json()["parcel_ids"] == ["M"]


# ---------------------------------------------------------------- 查询边界

def test_successors_not_yet_existing_is_404(env):
    client, _ = env
    init_ok(client)
    assert publish(client, [split_group("P1", [
        {"id": "P1-a", "geometry": square(0, 0, 50, 50)},
        {"id": "P1-b", "geometry": square(0, 50, 50, 100)},
    ])]).status_code == 200
    r = successors(client, "P1-a", 1)           # 该版尚未出现
    assert r.status_code == 404
    assert r.json()["detail"]["error"] == "parcel_not_found"
    # 从未存在的编号
    assert successors(client, "NOPE", 2).status_code == 404
    # 不存在的版本
    r = client.get("/v1/successors", params={"parcel_id": "P1", "revision": 99})
    assert r.status_code == 404
    assert r.json()["detail"]["error"] == "revision_not_found"


def test_successors_before_init_is_404(tmp_path, monkeypatch):
    monkeypatch.setenv("DB_PATH", str(tmp_path / "empty.db"))
    with TestClient(app) as client:
        r = client.get("/v1/successors", params={"parcel_id": "P1", "revision": 1})
        assert r.status_code == 404
        assert r.json()["detail"]["error"] == "not_initialized"


# ---------------------------------------------------------------- 校验失败：整批不生效

def _assert_unchanged(client, revision=1):
    current = client.get("/v1/current").json()
    assert current["revision"] == revision
    return current


@pytest.mark.parametrize("reason_code", ["unknown_parcel_id", "invalid_split_merge"])
def test_invalid_group_shape_rejected(env, reason_code):
    client, _ = env
    init_ok(client)
    if reason_code == "unknown_parcel_id":
        groups = [split_group("P9", [
            {"id": "X", "geometry": square(0, 0, 50, 100)},
            {"id": "Y", "geometry": square(50, 0, 100, 100)}])]
    else:
        groups = [split_group(["P1", "P2"], [
            {"id": "X", "geometry": square(0, 0, 60, 100)},
            {"id": "Y", "geometry": square(60, 0, 100, 100)}])]   # 2→2
    r = publish(client, groups)
    assert r.status_code == 422
    assert any(x["code"] == reason_code for x in r.json()["detail"]["reasons"])
    _assert_unchanged(client)


def test_same_old_id_twice_in_batch_rejected(env):
    client, _ = env
    init_ok(client)
    groups = [
        split_group("P1", [{"id": "A1", "geometry": square(0, 0, 50, 50)},
                           {"id": "A2", "geometry": square(0, 50, 50, 100)}]),
        split_group("P1", [{"id": "B1", "geometry": square(0, 0, 50, 50)},
                           {"id": "B2", "geometry": square(0, 50, 50, 100)}]),
    ]
    r = publish(client, groups)
    assert r.status_code == 422
    assert any(x["code"] == "duplicate_parcel_id" for x in r.json()["detail"]["reasons"])
    _assert_unchanged(client)


def test_new_ids_must_be_globally_unique(env):
    client, _ = env
    init_ok(client)
    groups = [
        split_group("P1", [{"id": "A", "geometry": square(0, 0, 50, 50)},
                           {"id": "A", "geometry": square(0, 50, 50, 100)}]),
    ]
    r = publish(client, groups)
    assert r.status_code == 422
    assert any(x["code"] == "duplicate_parcel_id" for x in r.json()["detail"]["reasons"])
    _assert_unchanged(client)


def test_new_id_may_not_reuse_any_published_id(env):
    client, _ = env
    init_ok(client)
    # P1 拆出的新号不得叫 P2（当前在用）或任何历史编号
    r = publish(client, [split_group("P1", [
        {"id": "P2", "geometry": square(0, 0, 50, 50)},
        {"id": "X", "geometry": square(0, 50, 50, 100)}])])
    assert r.status_code == 422
    assert any(x["code"] == "parcel_id_already_used"
               for x in r.json()["detail"]["reasons"])

    # 已退役的历史编号也不能复用（先让 P2 退役）
    assert publish(client, [split_group("P2", [
        {"id": "Q1", "geometry": square(50, 0, 75, 100)},
        {"id": "Q2", "geometry": square(75, 0, 100, 100)}])]).status_code == 200
    r = publish(client, [split_group("Q1", [
        {"id": "P2", "geometry": square(50, 0, 75, 50)},
        {"id": "Q3", "geometry": square(50, 50, 75, 100)}])], base=2)
    assert r.status_code == 422
    assert any(x["code"] == "parcel_id_already_used"
               for x in r.json()["detail"]["reasons"])
    _assert_unchanged(client, 2)


def test_group_extent_mismatch_rejected(env):
    client, _ = env
    init_ok(client)
    # 拆出的两块并集比原来少一块
    r = publish(client, [split_group("P1", [
        {"id": "A", "geometry": square(0, 0, 50, 50)},
        {"id": "B", "geometry": square(0, 50, 40, 100)}])])
    assert r.status_code == 422
    assert any(x["code"] == "extent_mismatch" for x in r.json()["detail"]["reasons"])
    _assert_unchanged(client)

    # 两块中间留缝（面积守恒与否都不影响：并集不同）
    r = publish(client, [split_group("P1", [
        {"id": "A", "geometry": square(0, 0, 50, 45)},
        {"id": "B", "geometry": square(0, 55, 50, 100)}])])
    assert r.status_code == 422
    assert any(x["code"] == "extent_mismatch" for x in r.json()["detail"]["reasons"])

    # 两块互有重叠：并集仍等于原范围，但整版核查发现内部重叠
    r = publish(client, [split_group("P1", [
        {"id": "A", "geometry": square(0, 0, 50, 60)},
        {"id": "B", "geometry": square(0, 40, 50, 100)}])])
    assert r.status_code == 422
    assert any(x["code"] == "overlap" for x in r.json()["detail"]["reasons"])
    _assert_unchanged(client)


def test_whole_version_tiling_still_checked(env):
    """每组都自洽，但整版与区域不符（并宗范围超出区域）仍需拒绝。"""
    client, _ = env
    init_ok(client)
    r = publish(client, [split_group(["P1", "P2"], [
        {"id": "M", "geometry": square(0, 0, 110, 100)}])])
    assert r.status_code == 422
    detail = r.json()["detail"]
    codes = {x["code"] for x in detail["reasons"]}
    assert "extent_mismatch" in codes or "outside_region" in codes
    _assert_unchanged(client)


def test_stale_base_revision_rejected(env):
    client, _ = env
    init_ok(client)
    assert publish(client, [split_group("P1", [
        {"id": "A", "geometry": square(0, 0, 50, 50)},
        {"id": "B", "geometry": square(0, 50, 50, 100)}])]).status_code == 200
    r = publish(client, [split_group("P2", [
        {"id": "C", "geometry": square(50, 0, 75, 100)},
        {"id": "D", "geometry": square(75, 0, 100, 100)}])], base=1)
    assert r.status_code == 409
    assert r.json()["detail"]["current_revision"] == 2
    _assert_unchanged(client, 2)


def test_one_bad_group_rolls_back_whole_batch(env):
    client, _ = env
    init_ok(client)
    groups = [
        split_group("P1", [{"id": "A", "geometry": square(0, 0, 50, 50)},
                           {"id": "B", "geometry": square(0, 50, 50, 100)}]),
        split_group("P2", [{"id": "C", "geometry": square(50, 0, 75, 100)},
                           {"id": "D", "geometry": square(75, 0, 100, 100)}]),
        split_group("P2", [{"id": "E", "geometry": square(0, 0, 100, 100)}]),
    ]
    r = publish(client, groups)
    assert r.status_code == 422
    _assert_unchanged(client)
    conn = sqlite3.connect(env[1])
    try:
        assert conn.execute("SELECT COUNT(*) FROM versions").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM parcel_lineage").fetchone()[0] == 0
    finally:
        conn.close()


def test_write_failure_rolls_back_whole_batch(env, monkeypatch):
    client, db = env
    init_ok(client)
    import app.main as main_mod

    original = main_mod._insert_version

    def boom(*args, **kwargs):
        raise RuntimeError("simulated cr、ash")
    monkeypatch.setattr(main_mod, "_insert_version", boom)
    r = publish(client, [
        split_group("P1", [{"id": "A", "geometry": square(0, 0, 50, 50)},
                           {"id": "B", "geometry": square(0, 50, 50, 100)}])])
    assert r.status_code == 500
    monkeypatch.setattr(main_mod, "_insert_version", original)

    assert client.get("/v1/current").json()["revision"] == 1
    conn = sqlite3.connect(db)
    try:
        assert conn.execute("SELECT COUNT(*) FROM versions").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM parcel_lineage").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM parcels WHERE revision > 1").fetchone()[0] == 0
    finally:
        conn.close()
    # 失败后服务照常可用
    r = publish(client, [split_group("P1", [
        {"id": "A", "geometry": square(0, 0, 50, 50)},
        {"id": "B", "geometry": square(0, 50, 50, 100)}])])
    assert r.status_code == 200 and r.json()["revision"] == 2


def test_restart_keeps_lineage(env):
    client, db = env
    init_ok(client)
    assert publish(client, [split_group("P1", [
        {"id": "A", "geometry": square(0, 0, 50, 50)},
        {"id": "B", "geometry": square(0, 50, 50, 100)}])]).status_code == 200
    with TestClient(app) as client2:
        body = successors(client2, "P1", 2).json()
        assert body["parcel_ids"] == ["A", "B"]
        assert client2.get("/v1/current").json()["revision"] == 2


# ---------------------------------------------------------------- 兼容性

def test_existing_replace_still_works_after_split_merge(env):
    client, _ = env
    init_ok(client)
    assert publish(client, [split_group("P1", [
        {"id": "A", "geometry": square(0, 0, 50, 50)},
        {"id": "B", "geometry": square(0, 50, 50, 100)}])]).status_code == 200
    # 分并后仍可做整批替换（只改已存在编号的边界）
    r = client.put("/v1/parcels", json={"base_revision": 2, "parcels": [
        {"id": "A", "geometry": square(0, 0, 50, 60)},
        {"id": "B", "geometry": square(0, 60, 50, 100)}]})
    assert r.status_code == 200, r.text
    assert r.json()["revision"] == 3
    # 承接关系仍按已发布分并记录解析到该版仍在用的编号
    assert successors(client, "P1", 3).json()["parcel_ids"] == ["A", "B"]


def test_alias_paths_and_fields(env):
    client, _ = env
    init_ok(client)
    r = client.post("/v1/parcels/split-merge", json={
        "seen_revision": 1,
        "changes": [{
            "old_parcel_ids": "P1",
            "new_parcels": [
                {"id": "A", "coordinates": square(0, 0, 50, 50)["coordinates"]},
                {"id": "B", "geometry": square(0, 50, 50, 100)},
            ],
        }],
    })
    assert r.status_code == 200, r.text
    assert r.json()["revision"] == 2


def test_mapping_style_group(env):
    """支持 {旧号: ...} / {新号: 几何} 这类映射写法。"""
    client, _ = env
    init_ok(client)
    r = client.post("/v1/split-merge", json={
        "base_revision": 1,
        "changes": {
            "old": {"P1": True},
            "new_parcels": {
                "A": square(0, 0, 50, 50),
                "B": square(0, 50, 50, 100),
            },
        },
    })
    # "changes" 是 dict 时视作单组
    assert r.status_code == 200, r.text
    assert r.json()["groups"][0]["created_parcel_ids"] == ["A", "B"]


def test_new_geojson_with_non_integer_or_invalid_geometry(env):
    client, _ = env
    init_ok(client)
    # 新宗地几何不符合既有规则 → 整组拒绝
    r = publish(client, [split_group("P1", [
        {"id": "A", "geometry": square(0, 0, 50, 50.5)},
        {"id": "B", "geometry": square(0, 50.5, 50, 100)},
    ])])
    assert r.status_code == 422
    assert any(x["code"] == "non_integer_coordinate"
               for x in r.json()["detail"]["reasons"])

    holey = {"type": "Polygon", "coordinates": [
        [[0, 0], [50, 0], [50, 50], [0, 50], [0, 0]],
        [[10, 10], [20, 10], [20, 20], [10, 20], [10, 10]],
    ]}
    r = publish(client, [split_group("P1", [
        {"id": "A", "geometry": holey},
        {"id": "B", "geometry": square(0, 50, 50, 100)},
    ])])
    assert r.status_code == 422
    assert any(x["code"] == "hole_not_allowed"
               for x in r.json()["detail"]["reasons"])
    _assert_unchanged(client)


def test_group_without_old_or_new_is_rejected(env):
    client, _ = env
    init_ok(client)
    r = publish(client, [{"old_parcel_ids": ["P1"], "new_parcels": []}])
    assert r.status_code == 422
    assert any(x["code"] == "invalid_split_merge"
               for x in r.json()["detail"]["reasons"])
    r = publish(client, [{"old_parcel_ids": [], "new_parcels": [
        {"id": "A", "geometry": square(0, 0, 50, 50)},
        {"id": "B", "geometry": square(0, 50, 50, 100)}]}])
    assert r.status_code == 422
    r = publish(client, [{"new_parcels": [
        {"id": "A", "geometry": square(0, 0, 50, 50)},
        {"id": "B", "geometry": square(0, 50, 50, 100)}]}])
    assert r.status_code == 422
    assert any(x["code"] == "invalid_group"
               for x in r.json()["detail"]["reasons"])
    _assert_unchanged(client)


def test_split_and_replace_share_one_optimistic_gate(env):
    """分并发布与整批替换共用同一基版闸门：并发时只有一份成功。"""
    client, _ = env
    init_ok(client)
    results = []
    barrier = threading.Barrier(2)

    def run_split():
        with TestClient(app) as c:
            barrier.wait()
            results.append(c.post("/v1/split-merge", json={
                "base_revision": 1,
                "groups": [split_group("P1", [
                    {"id": "A", "geometry": square(0, 0, 50, 50)},
                    {"id": "B", "geometry": square(0, 50, 50, 100)}])],
            }).status_code)

    def run_merge():
        with TestClient(app) as c:
            barrier.wait()
            results.append(c.post("/v1/split-merge", json={
                "base_revision": 1,
                "groups": [split_group(["P1", "P2"], [
                    {"id": "M", "geometry": square(0, 0, 100, 100)}])],
            }).status_code)

    t1 = threading.Thread(target=run_split)
    t2 = threading.Thread(target=run_merge)
    t1.start(); t2.start(); t1.join(); t2.join()

    assert sorted(results) == [200, 409], results
    revision = client.get("/v1/current").json()["revision"]
    assert revision == 2
    assert [r["revision"] for r in client.get("/v1/revisions").json()["revisions"]] == [1, 2]
    # 获胜那一版要么是拆宗结果，要么是并宗结果，且承接记录与边界同版
    parcels = client.get("/v1/parcels").json()["parcels"]
    assert {p["id"] for p in parcels} in ({"A", "B", "P2"}, {"M"})


def test_max_parcel_count_enforced_after_merge(env):
    """40 块满额时再拆一块会得到 41 块，应整体拒绝。"""
    client, _ = env
    # 40 条 2x2 竖条铺满 80x2 区域
    region = square(0, 0, 80, 2)
    parcels = [
        {"id": f"P{i}", "geometry": square(i * 2, 0, i * 2 + 2, 2)}
        for i in range(40)
    ]
    r = client.post("/v1/init", json={"region": region, "parcels": parcels})
    assert r.status_code == 201, r.text
    r = publish(client, [split_group("P0", [
        {"id": "A", "geometry": square(0, 0, 2, 1)},
        {"id": "B", "geometry": square(0, 1, 2, 2)}])])
    assert r.status_code == 422
    assert any(x["code"] == "overflow" for x in r.json()["detail"]["reasons"])
    assert client.get("/v1/current").json()["revision"] == 1
