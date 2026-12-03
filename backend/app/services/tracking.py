"""在途跟踪领域服务：上报位置节点，更新对应运单的预计到达时间。

到站上报（report_station）同时校验两条站点顺序：
1. 班表生效单的停靠次序（未发布的草稿不参与校验）；
2. 运单已接受的历史站点顺序（同一段运输只能按一份有效停靠次序接受下一站）。
运单首站确认时锁定车辆实际采用的班表，之后即使调度发布改版班表，补报仍按锁定版本复核；
历史到站记录保存当时的班表编号与站名快照，导入新班表不会改写它。
"""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from app.services.base import BaseModuleService
from app.services.timetable import TimetableService, parse_window
from app.store import store


class TrackingService(BaseModuleService):
    MODULE = "tracking"
    ENTITY = "位置节点"
    OPERATION_TERM = "上报位置"
    ACTION_HOLD = None
    LIST_FIELDS = ["关联运单", "当前坐标", "到达时间", "停留时长", "登记编号", "负责人", "生效版本", "备注说明"]
    REQUIRED_FIELDS = ["关联运单", "当前坐标", "到达时间"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"上报位置": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    def _cross_module_side_effect(self, entry: dict[str, Any], action: str) -> None:
        if action == "上报位置" and entry.get("status") == "已确认":
            waybill_id = str(entry.get("关联运单", ""))
            arrival = entry.get("到达时间", "")
            if not waybill_id or not arrival:
                return
            try:
                arr_dt = datetime.strptime(str(arrival), "%Y-%m-%d %H:%M")
            except ValueError:
                arr_dt = datetime.now()
            new_eta = arr_dt + timedelta(hours=24)
            with store.edit("waybill"):
                wb_rows = store.rows("waybill")
                for wb in wb_rows:
                    if str(wb.get("id", "")) == waybill_id:
                        wb["预计到达"] = new_eta.strftime("%Y-%m-%d %H:%M")
                        break

    def get_last_tracking(self, waybill_id: int) -> dict[str, Any] | None:
        """返回指定运单的最新一条跟踪记录。"""
        rows = store.rows(self.MODULE)
        candidates = [r for r in rows if str(r.get("关联运单")) == str(waybill_id)]
        if not candidates:
            return None
        return max(candidates, key=lambda r: r.get("id", 0))

    # ── 班表到站上报 ──

    def report_station(self, waybill_id: int, station: str, arrival_time: str,
                       vehicle: str | None = None, operator: str | None = None) -> dict[str, Any]:
        """按班表生效单与运单站点顺序接受一次到站上报。

        返回 ``{"ok": True, ...}`` 或 ``{"ok": False, "message": ..., "code": ...}``。
        接受后把到站时刻交给运单（更新 ETA、追加站点顺序快照、首站锁定采用班表）。
        """
        station = str(station or "").strip()
        arrival_time = str(arrival_time or "").strip()
        try:
            arrival_dt = datetime.strptime(arrival_time, "%Y-%m-%d %H:%M")
        except ValueError:
            return {"ok": False, "code": "bad_time",
                    "message": "到达时间格式错误，应为YYYY-MM-DD HH:MM"}

        context = TimetableService().resolve_waybill_context(waybill_id)
        if context is None or context.get("waybill") is None:
            return {"ok": False, "code": "waybill_missing",
                    "message": f"运单{waybill_id}不存在，无法接受到站上报"}
        if not context.get("origin") or not context.get("destination"):
            return {"ok": False, "code": "route_unknown",
                    "message": "运单缺少起讫城市链路（调度单/运输需求不完整），无法匹配班表"}
        if vehicle and context.get("vehicle") and vehicle != context["vehicle"]:
            return {"ok": False, "code": "vehicle_mismatch",
                    "message": f"车辆{vehicle}与运单调度车辆{context['vehicle']}不一致"}

        with store.edit(self.MODULE):
            waybill = store.find("waybill", waybill_id)
            accepted = list(waybill.get("到站次序", []))
            adopted_id = waybill.get("采用班表")

            timetable = None
            if adopted_id:
                # 车辆已确认首站：只按实际采用的那份班表复核，新发布的改版不参与。
                timetable = store.find("timetable", int(adopted_id))
                if timetable is None:
                    return {"ok": False, "code": "timetable_missing",
                            "message": "运单锁定的班表生效单不存在，无法复核到站"}
            else:
                # 首站尚未确认：只有已发布班表参与校验，草稿被排除。
                timetable = TimetableService().effective_timetable(context["origin"], context["destination"])
                if timetable is None:
                    return {"ok": False, "code": "no_effective_timetable",
                            "message": f"{context['origin']}到{context['destination']}暂无已发布的班表生效单，草稿不参与校验"}

            stops = timetable.get("停靠站", [])
            stop_names = [s["站名"] for s in stops]
            if station not in stop_names:
                return {"ok": False, "code": "station_not_on_timetable",
                        "message": f"站「{station}」不在班表{timetable['班表编号']}（{timetable['停靠站次序']}）的停靠次序中",
                        "timetable_id": timetable["id"]}

            # 车辆已发车：站序0为起点，默认隐式确认；首个到站上报期望站序1（首个中转站）。
            expected_index = len(accepted) + 1
            accepted_names = [item["站名"] for item in accepted]
            if station in accepted_names:
                return {"ok": False, "code": "duplicate_station",
                        "message": f"站「{station}」已按班表{timetable['班表编号']}确认过，不能重复接受",
                        "timetable_id": timetable["id"]}
            if expected_index >= len(stop_names):
                return {"ok": False, "code": "route_completed",
                        "message": "班表停靠次序已全部确认，没有可接受的下一站",
                        "timetable_id": timetable["id"]}

            actual_index = stop_names.index(station)
            if actual_index != expected_index:
                expected = stop_names[expected_index]
                return {"ok": False, "code": "out_of_order",
                        "message": f"下一站应为「{expected}」，收到「{station}」，与班表{timetable['班表编号']}停靠次序不符",
                        "timetable_id": timetable["id"], "expected_station": expected}

            stop_def = stops[actual_index]
            try:
                arr_start, arr_end = parse_window(stop_def["到达窗口"])
                if not arr_start <= arrival_dt <= arr_end:
                    return {"ok": False, "code": "outside_window",
                            "message": f"到站时刻{arrival_time}不在「{station}」到达窗口{stop_def['到达窗口']}内",
                            "timetable_id": timetable["id"]}
            except ValueError:
                return {"ok": False, "code": "bad_window",
                        "message": f"班表{timetable['班表编号']}中「{station}」窗口损坏，无法校验",
                        "timetable_id": timetable["id"]}

            first_confirmation = not adopted_id
            if first_confirmation:
                waybill["采用班表"] = timetable["id"]
            accepted_snapshot = {
                "站序": stop_def["站序"],
                "站名": station,
                "到达时间": arrival_time,
                "班表编号": timetable["班表编号"],
                "班表记录": timetable["id"],
                "班表版本": timetable.get("生效版本"),
            }
            accepted.append(accepted_snapshot)
            waybill["到站次序"] = accepted
            waybill["预计到达"] = (arrival_dt + timedelta(hours=24)).strftime("%Y-%m-%d %H:%M")

            tracking_rows = store.rows(self.MODULE)
            new_id = max((int(r.get("id", 0)) for r in tracking_rows), default=0) + 1
            record = {
                "id": new_id,
                "status": "已确认",
                "pending": False,
                "abnormal": False,
                "关联运单": str(waybill_id),
                "当前坐标": station,
                "到达时间": arrival_time,
                "停留时长": "",
                "登记编号": f"TRAC-{new_id:04d}",
                "负责人": operator or "司机",
                "生效版本": timetable.get("生效版本", "v1"),
                "备注说明": f"按班表{timetable['班表编号']}确认到站（第{stop_def['站序']}站）",
                "班表编号": timetable["班表编号"],
                "班表记录": timetable["id"],
                "站序": stop_def["站序"],
                "车辆编号": context.get("vehicle"),
            }
            tracking_rows.append(record)

        return {
            "ok": True,
            "message": f"已接受「{station}」到站，时刻{arrival_time}已交给运单",
            "tracking_id": new_id,
            "timetable_id": timetable["id"],
            "timetable_code": timetable["班表编号"],
            "station_index": stop_def["站序"],
            "first_confirmation": first_confirmation,
            "accepted_sequence": [s["站名"] for s in accepted],
        }

    def adopted_timetable(self, waybill_id: int) -> dict[str, Any] | None:
        """查询该车（运单）实际采用的班表，供后续补报与复核。"""
        return TimetableService().adopted_timetable(waybill_id)
