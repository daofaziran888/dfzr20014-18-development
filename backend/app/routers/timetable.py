"""班表导入与到站上报路由。

导入载荷支持两种文件形态（均以 JSON 承载，环境未安装 multipart 解析依赖）：
- ``format=csv``：``content`` 为带表头的 CSV 文本，错误定位到物理文件行；
- ``format=json``：``rows`` 为结构化行列表，``_line`` 可显式指定来源行。
"""
from __future__ import annotations

import csv
import io
from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from app.schemas import ActionResult
from app.services.timetable import TimetableService
from app.services.tracking import TrackingService

router = APIRouter(prefix="/api/timetable", tags=["班表导入"])

CSV_HEADER = ["班表编号", "起点城市", "终点城市", "站序", "站名", "到达窗口", "发车窗口",
              "负责人", "备注说明"]


class ImportPayload(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=False)

    format: str = Field(default="csv")
    content: str | None = None
    rows: list[dict[str, Any]] | None = None
    source: str | None = Field(default="上传文件", max_length=200)


class StationReport(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    waybill_id: int = Field(gt=0)
    station: str = Field(min_length=1)
    arrival_time: str = Field(min_length=1)
    vehicle: str | None = None
    operator: str | None = None


def _parse_csv(content: str) -> list[dict[str, Any]]:
    reader = csv.reader(io.StringIO(content))
    rows: list[dict[str, Any]] = []
    header: list[str] | None = None
    for physical, raw in enumerate(reader, start=1):
        if not raw or all(cell.strip() == "" for cell in raw):
            continue
        if header is None:
            header = [cell.strip() for cell in raw]
            unknown = [name for name in header if name not in CSV_HEADER]
            if unknown:
                raise HTTPException(status_code=422, detail={
                    "ok": False,
                    "errors": [{"line": physical, "message": f"CSV表头含未知列：{'、'.join(unknown)}"}],
                })
            missing = [name for name in TimetableService.ROW_FIELDS if name not in header]
            if missing:
                raise HTTPException(status_code=422, detail={
                    "ok": False,
                    "errors": [{"line": physical, "message": f"CSV表头缺少必填列：{'、'.join(missing)}"}],
                })
            continue
        if len(raw) != len(header):
            raise HTTPException(status_code=422, detail={
                "ok": False,
                "errors": [{"line": physical, "message": f"列数{len(raw)}与表头{len(header)}不一致"}],
            })
        row = {header[i]: raw[i].strip() for i in range(len(header))}
        row["_line"] = physical
        rows.append(row)
    if header is None:
        raise HTTPException(status_code=422, detail={
            "ok": False,
            "errors": [{"line": 1, "message": "CSV内容为空或缺少表头"}],
        })
    return rows


@router.post("/import", response_model=dict)
def import_timetable(payload: ImportPayload) -> dict[str, Any]:
    """成批导入班表；任一行校验失败则整批不写入，错误带文件行号。"""
    if payload.format == "csv":
        if not payload.content:
            raise HTTPException(status_code=422, detail={"ok": False, "errors": [
                {"line": 0, "message": "format=csv 时必须提供 content 文件文本"}]})
        rows = _parse_csv(payload.content)
    elif payload.format == "json":
        if not payload.rows:
            raise HTTPException(status_code=422, detail={"ok": False, "errors": [
                {"line": 0, "message": "format=json 时必须提供非空 rows"}]})
        rows = []
        for index, row in enumerate(payload.rows, start=1):
            clean = {key: value for key, value in row.items() if key != "_line"}
            clean["_line"] = int(row.get("_line") or index)
            rows.append(clean)
    else:
        raise HTTPException(status_code=422, detail={"ok": False, "errors": [
            {"line": 0, "message": "format 仅支持 csv 或 json"}]})

    result = TimetableService().import_schedule(rows, source_name=payload.source or "上传文件")
    if not result["ok"]:
        raise HTTPException(status_code=422, detail=result)
    return result


@router.get("/effective", response_model=dict)
def effective_timetable(origin: str, destination: str) -> dict[str, Any]:
    """查询起讫城市当前唯一生效的班表生效单。"""
    timetable = TimetableService().effective_timetable(origin.strip(), destination.strip())
    if timetable is None:
        raise HTTPException(status_code=404, detail=f"{origin}到{destination}暂无已发布的班表生效单")
    return timetable


@router.get("/waybills/{waybill_id}/adopted", response_model=dict)
def adopted_timetable(waybill_id: int) -> dict[str, Any]:
    """查询车辆（运单）实际采用的班表，两份班表冲突时补报仍以它为准。"""
    timetable = TimetableService().adopted_timetable(waybill_id)
    if timetable is None:
        raise HTTPException(status_code=404, detail=f"运单{waybill_id}尚未确认首站，未锁定班表")
    return timetable


@router.post("/stations/report", response_model=ActionResult)
def report_station(payload: StationReport) -> ActionResult:
    """司机到站上报：同时校验班表生效单与运单已有站点顺序。"""
    result = TrackingService().report_station(
        waybill_id=payload.waybill_id,
        station=payload.station,
        arrival_time=payload.arrival_time,
        vehicle=payload.vehicle,
        operator=payload.operator,
    )
    if not result["ok"]:
        raise HTTPException(status_code=409, detail=result)
    return ActionResult(ok=True, message=result["message"], entry={
        "tracking_id": result["tracking_id"],
        "timetable_id": result["timetable_id"],
        "timetable_code": result["timetable_code"],
        "station_index": result["station_index"],
        "first_confirmation": result["first_confirmation"],
        "accepted_sequence": result["accepted_sequence"],
    })
