"""分宗 / 并宗批次校验与承接链解析。

一批分并操作由若干"组"构成，每组只允许两种形态：

- 拆宗（split）：1 个在用宗地 → 至少 2 个新宗地；
- 并宗（merge）：至少 2 个在用宗地 → 恰好 1 个新宗地。

约束（任一组不满足 → 整批拒绝，不产生新版本）：

- 整批内每个旧（待退役）编号只出现一次，每个新编号也各不相同；
- 新编号从未在任何已发布修订中出现过；
- 每组"旧宗地并集"与"新宗地并集"的范围完全相同；
- 替换后整版仍要通过原有的宗地集合核查（在区域内、不重叠、恰好覆盖）。

本模块只做纯计算，不碰数据库；写库与版本指针的原子性由 main.py 负责。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional

from shapely.geometry import Polygon
from shapely.ops import unary_union

from .geo import AREA_TOL, TilingReport, parse_polygon, validate_tiling

MAX_ID_LEN = 64

# 请求字段别名：尽可能兼容不同客户端的命名习惯。
BASE_REVISION_KEYS = (
    "base_revision", "baseRevision", "base_rev", "seen_revision", "seenRevision",
    "seen_rev", "revision", "rev", "base", "based_on_revision", "target_revision",
)
GROUP_KEYS = (
    "groups", "changes", "operations", "ops", "split_merge", "split_merge_groups",
    "split_merges", "adjustments", "batches", "items", "split_merge_batch",
)
OLD_KEYS = (
    "old_parcel_ids", "old_ids", "old_parcel_id", "old_id",
    "retire_parcel_ids", "retired_parcel_ids", "retire_ids", "retired_ids",
    "retire", "retired", "source_ids", "source_parcel_ids", "sources",
    "from_parcel_ids", "from_ids", "from", "old_parcels", "old",
    "in_use_parcel_ids", "parcel_ids", "ids", "parcel_id", "parcelId",
)
NEW_KEYS = (
    "new_parcels", "new_parcel", "new", "parcels", "creates", "create",
    "created_parcels", "target_parcels", "to_parcels", "to", "targets",
    "result_parcels", "outputs", "new_parcel_ids", "new_ids",
)
NEW_ID_KEYS = (
    "id", "parcel_id", "parcelId", "new_id", "new_parcel_id",
    "parcel_no", "parcel_number",
)
OLD_ID_KEYS = (
    "id", "parcel_id", "parcelId", "old_id", "old_parcel_id",
    "parcel_no", "parcel_number",
)
GEOM_KEYS = ("geometry", "geojson", "boundary", "geom", "shape")

CHANGE_SPLIT = "split"
CHANGE_MERGE = "merge"


def _reason(code: str, message: str, **extra: Any) -> dict:
    return {"code": code, "message": message, **extra}


def _norm_id(value: Any, *, field_name: str, group_index: int,
             reasons: list[dict]) -> Optional[str]:
    """把编号统一成非空字符串；非法值追加原因并返回 None。"""
    if isinstance(value, bool) or value is None:
        reasons.append(_reason(
            "invalid_parcel_id",
            f"第 {group_index} 组的 {field_name} 必须是非空字符串或整数编号",
            group_index=group_index,
        ))
        return None
    if isinstance(value, int):
        pid = str(value)
    elif isinstance(value, str):
        pid = value
    else:
        reasons.append(_reason(
            "invalid_parcel_id",
            f"第 {group_index} 组的 {field_name} 必须是非空字符串或整数编号",
            group_index=group_index,
        ))
        return None
    if not pid or len(pid) > MAX_ID_LEN:
        reasons.append(_reason(
            "invalid_parcel_id",
            f"第 {group_index} 组的宗地编号必须为 1~{MAX_ID_LEN} 个字符",
            group_index=group_index,
        ))
        return None
    return pid


def _first_present(mapping: dict, keys: tuple[str, ...]) -> tuple[bool, Any]:
    for key in keys:
        if key in mapping:
            return True, mapping[key]
    return False, None


def _id_from_item(item: Any, keys: tuple[str, ...]) -> tuple[bool, Any]:
    if isinstance(item, dict):
        return _first_present(item, keys)
    return True, item


def _normalize_group(raw: Any, group_index: int,
                     reasons: list[dict]) -> tuple[list[str], list[tuple[str, Any], list[dict]]]:
    """解析一组的旧编号与新宗地条目；所有可读出的内容尽量保留。"""
    if not isinstance(raw, dict):
        reasons.append(_reason(
            "invalid_group",
            f"第 {group_index} 组必须是包含旧宗地号与新宗地定义的对象",
            group_index=group_index,
        ))
        return [], []

    old_ids: list[str] = []
    has_old, old_val = _first_present(raw, OLD_KEYS)
    if not has_old:
        reasons.append(_reason(
            "invalid_group",
            f"第 {group_index} 组缺少待退役的在用宗地号",
            group_index=group_index,
        ))
    else:
        if old_val is None:
            old_items: list[Any] = []
        elif isinstance(old_val, list):
            old_items = old_val
        elif isinstance(old_val, dict) and any(
                k in old_val for k in ("parcels", "ids", "parcel_ids")):
            inner = _first_present(old_val, ("parcels", "ids", "parcel_ids"))[1]
            old_items = inner if isinstance(inner, list) else [inner]
        elif isinstance(old_val, dict) and not any(
                k in old_val for k in OLD_ID_KEYS):
            # {旧号: ...} 的映射写法：键即编号
            old_items = list(old_val.keys())
        else:
            old_items = [old_val]
        for item in old_items:
            ok, idv = _id_from_item(item, OLD_ID_KEYS)
            if not ok:
                reasons.append(_reason(
                    "invalid_group",
                    f"第 {group_index} 组存在无法识别编号的旧宗地条目",
                    group_index=group_index,
                ))
                continue
            pid = _norm_id(idv, field_name="旧宗地号", group_index=group_index,
                           reasons=reasons)
            if pid is not None:
                old_ids.append(pid)

    new_items: list[tuple[str, Any]] = []
    has_new, new_val = _first_present(raw, NEW_KEYS)
    if not has_new:
        reasons.append(_reason(
            "invalid_group",
            f"第 {group_index} 组缺少新宗地的编号与边界",
            group_index=group_index,
        ))
    else:
        if new_val is None:
            raw_new: list[Any] = []
        elif isinstance(new_val, list):
            raw_new = new_val
        elif isinstance(new_val, dict) and not any(
                k in new_val for k in GEOM_KEYS + NEW_ID_KEYS + ("coordinates",)):
            # {新号: 边界} 的映射写法：键为编号，值为几何
            raw_new = []
            for pid, geom in new_val.items():
                if isinstance(geom, dict) and "coordinates" in geom \
                        and "type" not in geom:
                    geom = {"type": "Polygon", "coordinates": geom["coordinates"]}
                raw_new.append({"id": pid, "geometry": geom})
        else:
            raw_new = [new_val]
        for item in raw_new:
            if not isinstance(item, dict):
                reasons.append(_reason(
                    "invalid_group",
                    f"第 {group_index} 组的新宗地必须是包含 id 与 geometry 的对象",
                    group_index=group_index,
                ))
                continue
            ok, idv = _id_from_item(item, NEW_ID_KEYS)
            if not ok:
                reasons.append(_reason(
                    "invalid_group",
                    f"第 {group_index} 组的新宗地缺少编号",
                    group_index=group_index,
                ))
                continue
            pid = _norm_id(idv, field_name="新宗地号", group_index=group_index,
                           reasons=reasons)
            if pid is None:
                continue
            gok, geom = _first_present(item, GEOM_KEYS)
            if not gok and "coordinates" in item:
                # 允许直接把几何摊平在条目里：{"id": ..., "coordinates": [...]}
                gok, geom = True, {"type": "Polygon", "coordinates": item["coordinates"]}
            if not gok:
                reasons.append(_reason(
                    "invalid_group",
                    f"第 {group_index} 组的新宗地 {pid} 缺少边界 geometry",
                    parcel_id=pid, group_index=group_index,
                ))
                continue
            new_items.append((pid, geom))
    return old_ids, new_items


@dataclass
class ParsedGroup:
    group_no: int
    change_type: str
    old_ids: list[str]
    new_ids: list[str]
    new_geojson: dict[str, dict]


@dataclass
class BatchReport:
    ok: bool
    reasons: list[dict] = field(default_factory=list)
    groups: list[ParsedGroup] = field(default_factory=list)
    new_parcels: dict[str, dict] = field(default_factory=dict)
    new_geoms: dict[str, Polygon] = field(default_factory=dict)
    tiling: Optional[TilingReport] = None

    @property
    def lineage_rows(self) -> list[tuple[int, str, str, str]]:
        """(组号, 变更类型, 旧编号, 新编号) —— 每对承接关系一行。"""
        rows: list[tuple[int, str, str, str]] = []
        for group in self.groups:
            for old_id in group.old_ids:
                for new_id in group.new_ids:
                    rows.append((group.group_no, group.change_type, old_id, new_id))
        return rows


def validate_split_merge(
    groups_raw: Any,
    base_parcels: dict[str, dict],
    base_geoms: dict[str, Polygon],
    region_geom: Polygon,
    used_parcel_ids: set[str],
) -> BatchReport:
    """完整校验一批分并操作；失败时 reasons 非空且不产生任何新版本数据。"""
    reasons: list[dict] = []

    if not isinstance(groups_raw, list) or not groups_raw:
        return BatchReport(ok=False, reasons=[_reason(
            "invalid_group", "分并批次必须包含至少一组变更",
        )])

    groups: list[ParsedGroup] = []
    global_old: dict[str, int] = {}
    global_new: dict[str, int] = {}

    for group_index, raw in enumerate(groups_raw, start=1):
        old_ids_raw, new_items_raw = _normalize_group(raw, group_index, reasons)

        # ---- 组内旧编号去重
        old_ids: list[str] = []
        seen_old: set[str] = set()
        for pid in old_ids_raw:
            if pid in seen_old:
                reasons.append(_reason(
                    "duplicate_parcel_id",
                    f"第 {group_index} 组旧宗地号 {pid} 重复",
                    parcel_id=pid, group_index=group_index,
                ))
                continue
            seen_old.add(pid)
            old_ids.append(pid)

        # ---- 整批旧编号唯一 + 必须在 base 版本仍在用
        for pid in old_ids:
            if pid in global_old:
                reasons.append(_reason(
                    "duplicate_parcel_id",
                    f"旧宗地号 {pid} 在整批中出现多次"
                    f"（第 {global_old[pid]} 组与第 {group_index} 组）",
                    parcel_id=pid, group_index=group_index,
                ))
            else:
                global_old[pid] = group_index
            if pid not in base_parcels:
                reasons.append(_reason(
                    "unknown_parcel_id",
                    f"待退役宗地 {pid} 不在基准版本的在用宗地集合中",
                    parcel_id=pid, group_index=group_index,
                ))

        # ---- 组内新编号去重
        new_geojson: dict[str, dict] = {}
        new_ids: list[str] = []
        for pid, geom in new_items_raw:
            if pid in new_geojson:
                reasons.append(_reason(
                    "duplicate_parcel_id",
                    f"第 {group_index} 组新宗地号 {pid} 重复",
                    parcel_id=pid, group_index=group_index,
                ))
                continue
            new_geojson[pid] = geom
            new_ids.append(pid)

        # ---- 整批新编号唯一 + 从未在任何已发布修订中使用
        for pid in new_ids:
            if pid in global_new:
                reasons.append(_reason(
                    "duplicate_parcel_id",
                    f"新宗地号 {pid} 在整批中出现多次"
                    f"（第 {global_new[pid]} 组与第 {group_index} 组）",
                    parcel_id=pid, group_index=group_index,
                ))
            else:
                global_new[pid] = group_index
            if pid in used_parcel_ids:
                reasons.append(_reason(
                    "parcel_id_already_used",
                    f"新宗地号 {pid} 已被已发布修订使用，不能再次作为新宗地",
                    parcel_id=pid, group_index=group_index,
                ))

        # ---- 形态：1 拆 N（N>=2）或 N 并 1（N>=2）
        n_old, n_new = len(old_ids), len(new_ids)
        if n_old == 1 and n_new >= 2:
            change_type = CHANGE_SPLIT
        elif n_new == 1 and n_old >= 2:
            change_type = CHANGE_MERGE
        else:
            change_type = "invalid"
            reasons.append(_reason(
                "invalid_split_merge",
                f"第 {group_index} 组只允许一宗拆多宗（1→N，N≥2）"
                f"或多宗合一（N→1，N≥2），当前为 {n_old}→{n_new}",
                group_index=group_index, old_count=n_old, new_count=n_new,
            ))

        # ---- 新宗地几何：与既有规则一致（无洞、整数坐标、有效 Polygon）
        new_geoms: dict[str, Polygon] = {}
        for pid in new_ids:
            geom, errs = parse_polygon(
                new_geojson[pid], parcel_id=pid, label=f"新宗地 {pid}",
            )
            for err in errs:
                err.setdefault("group_index", group_index)
            reasons.extend(errs)
            if geom is not None:
                new_geoms[pid] = geom

        # ---- 每组新旧并集范围必须完全相同
        old_geoms = [base_geoms[pid] for pid in old_ids if pid in base_geoms]
        if (len(old_geoms) == len(old_ids) and len(new_geoms) == len(new_ids)
                and old_ids and new_ids):
            old_union = unary_union(old_geoms)
            new_union = unary_union(list(new_geoms.values()))
            diff_area = old_union.symmetric_difference(new_union).area
            if diff_area > AREA_TOL:
                reasons.append(_reason(
                    "extent_mismatch",
                    f"第 {group_index} 组新旧宗地并集范围不一致，"
                    f"差异 {diff_area:.6g} 平方单位",
                    group_index=group_index,
                    area=round(diff_area, 6),
                ))

        groups.append(ParsedGroup(
            group_no=group_index,
            change_type=change_type,
            old_ids=old_ids,
            new_ids=new_ids,
            new_geojson=new_geojson,
        ))

    if reasons:
        return BatchReport(ok=False, reasons=reasons, groups=groups)

    # ---- 整版仍要通过原有边界核查
    new_parcels = dict(base_parcels)
    new_geoms = dict(base_geoms)
    for group in groups:
        for pid in group.old_ids:
            new_parcels.pop(pid, None)
            new_geoms.pop(pid, None)
        for pid in group.new_ids:
            new_parcels[pid] = group.new_geojson[pid]
            geom, _ = parse_polygon(group.new_geojson[pid], parcel_id=pid,
                                    label=f"新宗地 {pid}")
            new_geoms[pid] = geom

    tiling = validate_tiling(new_geoms, region_geom)
    if not tiling.ok:
        return BatchReport(
            ok=False, reasons=tiling.reasons, groups=groups, tiling=tiling,
        )
    return BatchReport(
        ok=True,
        groups=groups,
        new_parcels=new_parcels,
        new_geoms=new_geoms,
        tiling=tiling,
    )
