"""班表领域服务：成批导入含停靠站与到发窗口的线路班表，发布后成为班表生效单。

班表以「班表编号」为业务幂等键：
- 导入只生成草稿，草稿不参与到站校验；执行「发布班表」后才生效。
- 同一班表编号重复导入且内容一致时，原样返回已有记录（重投拿回原版本）。
- 内容变化时生成递增版本的新记录；发布新版本会停用同起讫城市的旧生效单。
- 导入错误按文件物理行号定位，整批校验失败时不写入任何记录。
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime
from typing import Any

from app.services.base import BaseModuleService
from app.store import store

WINDOW_FMT = "%Y-%m-%d %H:%M"
WINDOW_SEP = "/"


def parse_window(value: Any) -> tuple[datetime, datetime]:
    """解析「起/止」到发窗口，起止时间非法或起晚于止时抛出 ValueError。"""
    text = str(value or "").strip()
    if WINDOW_SEP not in text:
        raise ValueError(f"窗口「{text}」缺少起止分隔符「{WINDOW_SEP}」")
    start_text, end_text = (part.strip() for part in text.split(WINDOW_SEP, 1))
    start = datetime.strptime(start_text, WINDOW_FMT)
    end = datetime.strptime(end_text, WINDOW_FMT)
    if start > end:
        raise ValueError(f"窗口「{text}」起始时间晚于结束时间")
    return start, end


class TimetableService(BaseModuleService):
    MODULE = "timetable"
    ENTITY = "班表生效单"
    OPERATION_TERM = "发布班表"
    ACTION_HOLD = None
    LIST_FIELDS = [
        "班表编号", "起点城市", "终点城市", "停靠站次序", "班表窗口",
        "登记编号", "负责人", "生效版本", "备注说明",
    ]
    REQUIRED_FIELDS = ["班表编号", "起点城市", "终点城市"]
    STATUS_ORDER = ["草稿", "已发布", "已停用"]
    ACTION_RULES = {"发布班表": "已发布", "停用班表": "已停用"}
    NEGATIVE_ACTIONS = ["停用班表"]

    ROW_FIELDS = ["班表编号", "起点城市", "终点城市", "站序", "站名", "到达窗口", "发车窗口"]

    # ── 动作：发布/停用，发布时停用同起讫城市的其他生效单 ──

    def run_action(self, entry_id, action):
        with store.edit(self.MODULE):
            entry = store.find(self.MODULE, entry_id)
            if entry is None:
                return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
            target = self.ACTION_RULES.get(action)
            if target is None:
                return None, f"动作「{action}」不属于{self.MODULE}可执行范围"
            if action == "发布班表" and entry.get("status") != "草稿":
                return None, "只有草稿班表可以发布，重投已发布班表请使用导入接口取回原版本"
            if action == "停用班表" and entry.get("status") == "已停用":
                return None, "班表已处于停用状态"
            entry["status"] = target
            entry["pending"] = target == "草稿"
            entry["abnormal"] = action in self.NEGATIVE_ACTIONS
            if target == "已发布":
                for other in store.rows(self.MODULE):
                    if other["id"] == entry["id"] or other.get("status") != "已发布":
                        continue
                    if other.get("起点城市") == entry["起点城市"] and \
                            other.get("终点城市") == entry["终点城市"]:
                        other["status"] = "已停用"
                        other["pending"] = False
        return entry, f"{self.ENTITY}已{action}"

    # ── 批量导入 ──

    def import_schedule(self, rows: list[dict[str, Any]], source_name: str = "上传文件") -> dict[str, Any]:
        """按班表编号分组校验并成批落库。

        rows 中每行至少包含 ROW_FIELDS，物理行号放在 ``_line`` 键。
        返回 created/replayed/errors；存在任何错误时整批不写入。
        """
        errors: list[dict[str, Any]] = []
        groups: dict[str, list[dict[str, Any]]] = {}
        order: list[str] = []
        for row in rows:
            code = str(row.get("班表编号", "")).strip()
            if code not in groups:
                groups[code] = []
                order.append(code)
            groups[code].append(row)

        parsed_groups: list[dict[str, Any]] = []
        seen_routes: dict[tuple[str, str, tuple[str, ...]], str] = {}
        for code in order:
            group = groups[code]
            parsed, group_errors = self._validate_group(code, group, seen_routes)
            errors.extend(group_errors)
            if parsed is not None:
                parsed_groups.append(parsed)

        if errors:
            return {"ok": False, "created": [], "replayed": [], "errors": errors, "source": source_name}

        created: list[dict[str, Any]] = []
        replayed: list[dict[str, Any]] = []
        with store.edit(self.MODULE):
            table_rows = store.rows(self.MODULE)
            for parsed in parsed_groups:
                fingerprint = self._fingerprint(parsed)
                existing = self._latest_by_code(table_rows, parsed["班表编号"])
                if existing is not None and existing.get("内容指纹") == fingerprint:
                    # 已发布班表重投（或草稿重复导入）：拿回原版本，不产生新记录。
                    replayed.append(existing)
                    continue
                version = (int(existing["版本"]) + 1) if existing is not None else 1
                record = self._build_record(table_rows, parsed, fingerprint, version, source_name,
                                            existing["id"] if existing else None)
                table_rows.append(record)
                created.append(record)
        return {"ok": True, "created": created, "replayed": replayed, "errors": [], "source": source_name}

    def _validate_group(self, code: str, group: list[dict[str, Any]],
                        seen_routes: dict[tuple[str, str, tuple[str, ...]], str]) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
        errors: list[dict[str, Any]] = []
        first_line = int(group[0].get("_line", 0) or 0)
        if not code:
            errors.append({"line": first_line, "message": "班表编号为空"})
            return None, errors

        origins = {str(r.get("起点城市", "")).strip() for r in group}
        destinations = {str(r.get("终点城市", "")).strip() for r in group}
        origins.discard("")
        destinations.discard("")
        if len(origins) != 1 or len(destinations) != 1:
            errors.append({"line": first_line, "message": f"班表{code}的起讫城市缺失或各行不一致"})
            return None, errors
        origin, destination = origins.pop(), destinations.pop()

        stops: list[dict[str, Any]] = []
        seq_seen: dict[int, int] = {}
        for row in group:
            line = int(row.get("_line", 0) or 0)
            for field in ("站名", "站序", "到达窗口", "发车窗口"):
                if str(row.get(field, "")).strip() == "":
                    errors.append({"line": line, "message": f"班表{code}第{line}行缺少必填字段「{field}」"})
            try:
                seq = int(str(row.get("站序", "")).strip())
                if seq < 0:
                    raise ValueError
            except (ValueError, TypeError):
                errors.append({"line": line, "message": f"班表{code}第{line}行站序「{row.get('站序')}」不是非负整数"})
                continue
            if seq in seq_seen:
                errors.append({"line": line,
                               "message": f"班表{code}站序{seq}在第{seq_seen[seq]}行与第{line}行重复"})
                continue
            seq_seen[seq] = line
            station = str(row.get("站名", "")).strip()
            arr_start = arr_end = dep_start = dep_end = None
            try:
                arr_start, arr_end = parse_window(row.get("到达窗口"))
            except ValueError as exc:
                errors.append({"line": line, "message": f"班表{code}「{station}」到达窗口无效：{exc}"})
            try:
                dep_start, dep_end = parse_window(row.get("发车窗口"))
            except ValueError as exc:
                errors.append({"line": line, "message": f"班表{code}「{station}」发车窗口无效：{exc}"})
            if arr_end and dep_start and arr_end > dep_start:
                errors.append({"line": line,
                               "message": f"班表{code}「{station}」到达窗口结束晚于发车窗口开始，时段损坏"})
            stops.append({
                "站序": seq, "站名": station,
                "到达窗口": str(row.get("到达窗口", "")).strip(),
                "发车窗口": str(row.get("发车窗口", "")).strip(),
                "来源行": line,
                "_arr_start": arr_start, "_dep_end": dep_end,
            })

        if errors:
            return None, errors

        stops.sort(key=lambda item: item["站序"])
        seqs = [stop["站序"] for stop in stops]
        if seqs != list(range(len(seqs))):
            errors.append({"line": first_line, "message": f"班表{code}站序必须从0连续递增，实际为{seqs}"})
        names = [stop["站名"] for stop in stops]
        if len(set(names)) != len(names):
            errors.append({"line": first_line, "message": f"班表{code}停靠站名存在重复：{names}"})
        if names[0] != origin:
            errors.append({"line": stops[0]["来源行"],
                           "message": f"班表{code}首站「{names[0]}」必须等于起点城市「{origin}」"})
        if names[-1] != destination:
            errors.append({"line": stops[-1]["来源行"],
                           "message": f"班表{code}末站「{names[-1]}」必须等于终点城市「{destination}」"})
        for prev, nxt in zip(stops, stops[1:]):
            if prev["_dep_end"] and nxt["_arr_start"] and nxt["_arr_start"] < prev["_dep_end"]:
                errors.append({"line": nxt["来源行"],
                               "message": f"班表{code}「{nxt['站名']}」到达时间早于上一站「{prev['站名']}」发车时间，时段损坏"})

        route_key = (origin, destination, tuple(names))
        if route_key in seen_routes:
            errors.append({"line": first_line,
                           "message": f"班表{code}与第{seen_routes[route_key]}行的班表路线完全重复（同起讫城市与停靠次序）"})
        else:
            seen_routes[route_key] = first_line
        if errors:
            return None, errors

        for stop in stops:
            stop.pop("_arr_start", None)
            stop.pop("_dep_end", None)
        owner = str(next((str(r.get("负责人", "")).strip() for r in group if str(r.get("负责人", "")).strip()), ""))
        remark = str(next((str(r.get("备注说明", "")).strip() for r in group if str(r.get("备注说明", "")).strip()), ""))
        return {
            "班表编号": code, "起点城市": origin, "终点城市": destination,
            "停靠站": stops, "负责人": owner, "备注说明": remark, "来源行": first_line,
        }, errors

    def _build_record(self, table_rows, parsed, fingerprint, version, source_name, replaced_id):
        new_id = max((int(r.get("id", 0)) for r in table_rows), default=0) + 1
        stops = parsed["停靠站"]
        window_summary = "；".join(
            f"{stop['站名']} 到{stop['到达窗口']} 发{stop['发车窗口']}" for stop in stops
        )
        return {
            "id": new_id,
            "status": "草稿",
            "pending": True,
            "abnormal": False,
            "班表编号": parsed["班表编号"],
            "起点城市": parsed["起点城市"],
            "终点城市": parsed["终点城市"],
            "停靠站次序": ">".join(stop["站名"] for stop in stops),
            "班表窗口": window_summary,
            "登记编号": f"TTIM-{new_id:04d}",
            "负责人": parsed["负责人"],
            "生效版本": f"v{version}",
            "备注说明": parsed["备注说明"],
            "版本": version,
            "内容指纹": fingerprint,
            "来源文件": source_name,
            "来源行": parsed["来源行"],
            "替换版本": replaced_id,
            "停靠站": stops,
        }

    @staticmethod
    def _fingerprint(parsed: dict[str, Any]) -> str:
        payload = {
            "班表编号": parsed["班表编号"],
            "起点城市": parsed["起点城市"],
            "终点城市": parsed["终点城市"],
            "停靠站": [
                {"站序": s["站序"], "站名": s["站名"], "到达窗口": s["到达窗口"], "发车窗口": s["发车窗口"]}
                for s in parsed["停靠站"]
            ],
        }
        encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()

    @staticmethod
    def _latest_by_code(table_rows: list[dict[str, Any]], code: str) -> dict[str, Any] | None:
        candidates = [r for r in table_rows if r.get("班表编号") == code]
        return max(candidates, key=lambda r: int(r.get("id", 0)), default=None)

    # ── 查询 ──

    def effective_timetable(self, origin: str, destination: str) -> dict[str, Any] | None:
        """当前唯一生效（已发布）的班表；同段运输只允许一份有效停靠次序。"""
        candidates = [
            r for r in store.rows(self.MODULE)
            if r.get("status") == "已发布"
            and r.get("起点城市") == origin and r.get("终点城市") == destination
        ]
        return max(candidates, key=lambda r: int(r.get("id", 0)), default=None)

    def adopted_timetable(self, waybill_id: int) -> dict[str, Any] | None:
        """车辆实际采用的班表：运单首站确认时锁定，后续班表改版不影响它。"""
        waybill = store.find("waybill", waybill_id)
        if waybill is None or not waybill.get("采用班表"):
            return None
        return store.find(self.MODULE, int(waybill["采用班表"]))

    def resolve_waybill_context(self, waybill_id: int) -> dict[str, Any] | None:
        """沿运单→调度单→运输需求解析车辆编号与起讫城市。"""
        waybill = store.find("waybill", waybill_id)
        if waybill is None:
            return None
        dispatch_ref = str(waybill.get("调度单号", ""))
        dispatch = next(
            (d for d in store.rows("dispatch") if str(d.get("id")) == dispatch_ref),
            None,
        )
        origin = destination = vehicle = None
        shipment = None
        if dispatch is not None:
            vehicle = dispatch.get("车辆编号")
            ship_ref = str(dispatch.get("分配运单", ""))
            shipment = next(
                (s for s in store.rows("shipment") if str(s.get("id")) == ship_ref),
                None,
            )
            if shipment is not None:
                origin = shipment.get("起运地")
                destination = shipment.get("目的地")
        return {
            "waybill": waybill, "dispatch": dispatch, "shipment": shipment,
            "origin": origin, "destination": destination, "vehicle": vehicle,
        }
