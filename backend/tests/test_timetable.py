"""班表导入与到站上报业务测试。

覆盖：成批导入、行号定位、整批原子性、重投幂等与版本化、发布互斥、
草稿不参与校验、班表/运单双顺序校验、历史快照不可变、两车班表冲突补报、
首站未确认时发布新版后的湖州/嘉兴接受判定。
"""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

from fastapi import HTTPException


class TimetableTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        db_path = str(Path(self.tmp.name) / "test.sqlite3")
        os.environ["WORKBENCH_DB"] = db_path
        from contextlib import closing
        import json
        from app.store import store, _txn_ctx
        _txn_ctx.set(None)
        store.path = Path(db_path)
        store.path.parent.mkdir(parents=True, exist_ok=True)
        from app.seed import SEED_ROWS
        with closing(store.connect()) as db, db:
            db.execute("DROP TABLE IF EXISTS modules")
            db.execute("CREATE TABLE IF NOT EXISTS modules (name TEXT PRIMARY KEY, records TEXT NOT NULL)")
            db.executemany(
                "INSERT OR IGNORE INTO modules VALUES (?,?)",
                [(name, json.dumps(rows, ensure_ascii=False)) for name, rows in SEED_ROWS.items()],
            )
        from app.services.timetable import TimetableService
        from app.services.tracking import TrackingService
        from app.services.shipment import ShipmentService
        from app.services.dispatch import DispatchService
        self.timetable_svc = TimetableService()
        self.tracking_svc = TrackingService()
        self.shipment_svc = ShipmentService()
        self.dispatch_svc = DispatchService()

    def tearDown(self):
        from app.store import _txn_ctx
        _txn_ctx.set(None)
        self.tmp.cleanup()

    # ── 测试夹具 ──

    def csv_rows(self, code, stops, origin="杭州", destination="南京"):
        rows = []
        for physical, (seq, name, arr, dep) in enumerate(stops, start=2):
            rows.append({
                "班表编号": code, "起点城市": origin, "终点城市": destination,
                "站序": str(seq), "站名": name, "到达窗口": arr, "发车窗口": dep,
                "负责人": "调度王", "备注说明": "", "_line": physical,
            })
        return rows

    def huzhou_stops(self):
        return [
            (0, "杭州", "2026-12-10 07:00/2026-12-10 08:00", "2026-12-10 08:00/2026-12-10 08:30"),
            (1, "湖州", "2026-12-10 11:00/2026-12-10 12:00", "2026-12-10 12:00/2026-12-10 12:30"),
            (2, "南京", "2026-12-10 15:00/2026-12-10 16:30", "2026-12-10 16:30/2026-12-10 17:00"),
        ]

    def jiaxing_stops(self):
        return [
            (0, "杭州", "2026-12-10 07:00/2026-12-10 08:00", "2026-12-10 08:00/2026-12-10 08:30"),
            (1, "嘉兴", "2026-12-10 10:30/2026-12-10 12:00", "2026-12-10 12:00/2026-12-10 12:30"),
            (2, "南京", "2026-12-10 15:00/2026-12-10 16:30", "2026-12-10 16:30/2026-12-10 17:00"),
        ]

    def create_hz_nj_chain(self, vehicle="浙A00001"):
        """杭州→南京运输需求 + 已下发调度 + 运单，返回运单 id。"""
        from app.store import store
        ship, _ = self.shipment_svc.create_entry({
            "货物品名": "丝绸", "起运地": "杭州", "目的地": "南京",
            "要求到达日期": "2027-06-15",
        })
        disp, _ = self.dispatch_svc.create_entry({
            "承运商": "快捷货运", "分配运单": str(ship["id"]),
            "车辆编号": vehicle, "发车时间": "2026-12-10 07:30",
        })
        self.dispatch_svc.run_action(disp["id"], "下发调度")
        waybill = next(
            wb for wb in store.rows("waybill") if str(wb.get("调度单号")) == str(disp["id"])
        )
        return ship["id"], disp["id"], waybill["id"]

    def import_and_publish(self, code, stops):
        result = self.timetable_svc.import_schedule(self.csv_rows(code, stops))
        self.assertTrue(result["ok"], result)
        record = result["created"][0]
        self.assertEqual(record["status"], "草稿")
        published, msg = self.timetable_svc.run_action(record["id"], "发布班表")
        self.assertIsNotNone(published, msg)
        return record["id"], published


class TimetableImportTests(TimetableTestBase):

    def test_import_creates_draft_with_stops_and_windows(self):
        result = self.timetable_svc.import_schedule(self.csv_rows("TT-01", self.huzhou_stops()))
        self.assertTrue(result["ok"])
        self.assertEqual(len(result["created"]), 1)
        record = result["created"][0]
        self.assertEqual(record["status"], "草稿")
        self.assertTrue(record["pending"])
        self.assertEqual(record["停靠站次序"], "杭州>湖州>南京")
        self.assertEqual([s["站名"] for s in record["停靠站"]], ["杭州", "湖州", "南京"])
        self.assertIn("2026-12-10 11:00", record["班表窗口"])
        # 通用资源接口字段齐全
        for field in self.timetable_svc.LIST_FIELDS:
            self.assertIn(field, record)

    def test_draft_not_effective_and_not_used_for_validation(self):
        result = self.timetable_svc.import_schedule(self.csv_rows("TT-01", self.huzhou_stops()))
        self.assertIsNone(self.timetable_svc.effective_timetable("杭州", "南京"))
        _, _, waybill_id = self.create_hz_nj_chain()
        report = self.tracking_svc.report_station(waybill_id, "湖州", "2026-12-10 11:30")
        self.assertFalse(report["ok"])
        self.assertEqual(report["code"], "no_effective_timetable")

    def test_bad_window_is_located_to_file_line(self):
        stops = self.huzhou_stops()
        stops[1] = (1, "湖州", "2026-12-10 12:30/2026-12-10 11:00", "2026-12-10 12:00/2026-12-10 12:30")
        result = self.timetable_svc.import_schedule(self.csv_rows("TT-BAD", stops))
        self.assertFalse(result["ok"])
        self.assertEqual(result["created"], [])
        lines = {e["line"] for e in result["errors"]}
        self.assertIn(3, lines)  # 湖州在物理第3行
        self.assertTrue(any("窗口" in e["message"] or "时段" in e["message"] for e in result["errors"]))

    def test_bad_cross_stop_window_is_located_to_file_line(self):
        # 湖州到达早于杭州发车，跨站时段损坏，定位在湖州所在行
        stops = [
            (0, "杭州", "2026-12-10 07:00/2026-12-10 08:00", "2026-12-10 09:30/2026-12-10 10:00"),
            (1, "湖州", "2026-12-10 08:30/2026-12-10 09:00", "2026-12-10 09:00/2026-12-10 09:30"),
            (2, "南京", "2026-12-10 15:00/2026-12-10 16:30", "2026-12-10 16:30/2026-12-10 17:00"),
        ]
        result = self.timetable_svc.import_schedule(self.csv_rows("TT-BAD2", stops))
        self.assertFalse(result["ok"])
        self.assertEqual([e["line"] for e in result["errors"]], [3])
        self.assertIn("时段损坏", result["errors"][0]["message"])

    def test_duplicate_route_in_same_file_reports_line(self):
        rows_a = self.csv_rows("TT-A", self.huzhou_stops())
        rows_b = self.csv_rows("TT-B", self.huzhou_stops())
        # B 组整体物理行号后移3行
        for row in rows_b:
            row["_line"] += 3
        result = self.timetable_svc.import_schedule(rows_a + rows_b)
        self.assertFalse(result["ok"])
        self.assertEqual(len(result["errors"]), 1)
        self.assertEqual(result["errors"][0]["line"], 5)  # B 组首行
        self.assertIn("重复", result["errors"][0]["message"])
        # 整批原子：任何班表都没写入
        from app.store import store
        self.assertEqual([r for r in store.rows("timetable") if r["班表编号"] in ("TT-A", "TT-B")], [])

    def test_first_and_last_station_must_match_od(self):
        stops = [
            (0, "上海", "2026-12-10 07:00/2026-12-10 08:00", "2026-12-10 08:00/2026-12-10 08:30"),
            (1, "湖州", "2026-12-10 11:00/2026-12-10 12:00", "2026-12-10 12:00/2026-12-10 12:30"),
            (2, "南京", "2026-12-10 15:00/2026-12-10 16:30", "2026-12-10 16:30/2026-12-10 17:00"),
        ]
        result = self.timetable_svc.import_schedule(self.csv_rows("TT-OD", stops))
        self.assertFalse(result["ok"])
        self.assertIn("首站", result["errors"][0]["message"])

    def test_replay_published_timetable_returns_original_version(self):
        record_id, published = self.import_and_publish("TT-REP", self.huzhou_stops())
        replay = self.timetable_svc.import_schedule(self.csv_rows("TT-REP", self.huzhou_stops()))
        self.assertTrue(replay["ok"])
        self.assertEqual(replay["created"], [])
        self.assertEqual(len(replay["replayed"]), 1)
        self.assertEqual(replay["replayed"][0]["id"], record_id)
        self.assertEqual(replay["replayed"][0]["status"], "已发布")

    def test_changed_content_creates_new_version_and_replay_supersedes(self):
        old_id, _ = self.import_and_publish("TT-VER", self.huzhou_stops())
        new = self.timetable_svc.import_schedule(self.csv_rows("TT-VER", self.jiaxing_stops()))
        self.assertTrue(new["ok"])
        self.assertEqual(len(new["created"]), 1)
        new_record = new["created"][0]
        self.assertEqual(new_record["版本"], 2)
        self.assertEqual(new_record["替换版本"], old_id)
        self.assertEqual(new_record["status"], "草稿")
        # 发布前老班表仍然是唯一生效单
        self.assertEqual(self.timetable_svc.effective_timetable("杭州", "南京")["id"], old_id)
        self.timetable_svc.run_action(new_record["id"], "发布班表")
        from app.store import store
        old_after = store.find("timetable", old_id)
        self.assertEqual(old_after["status"], "已停用")
        self.assertEqual(self.timetable_svc.effective_timetable("杭州", "南京")["id"], new_record["id"])
        # 老版本记录仍可按 id 取回（历史复核）
        self.assertEqual([s["站名"] for s in old_after["停靠站"]], ["杭州", "湖州", "南京"])

    def test_publish_twice_is_rejected_but_import_replay_works(self):
        record_id, _ = self.import_and_publish("TT-2X", self.huzhou_stops())
        again, msg = self.timetable_svc.run_action(record_id, "发布班表")
        self.assertIsNone(again)
        self.assertIn("草稿", msg)


class StationReportTests(TimetableTestBase):

    def test_report_validates_timetable_order_and_hands_time_to_waybill(self):
        self.import_and_publish("TT-HZ", self.huzhou_stops())
        _, _, waybill_id = self.create_hz_nj_chain()
        from app.store import store
        before_eta = store.find("waybill", waybill_id)["预计到达"]

        ok = self.tracking_svc.report_station(waybill_id, "湖州", "2026-12-10 11:30")
        self.assertTrue(ok["ok"], ok)
        self.assertEqual(ok["accepted_sequence"], ["湖州"])
        self.assertTrue(ok["first_confirmation"])

        waybill = store.find("waybill", waybill_id)
        self.assertEqual(waybill["到站次序"][0]["站名"], "湖州")
        self.assertEqual(waybill["到站次序"][0]["到达时间"], "2026-12-10 11:30")
        self.assertNotEqual(waybill["预计到达"], before_eta)
        self.assertTrue(waybill["采用班表"])

    def test_out_of_window_rejected(self):
        self.import_and_publish("TT-HZ", self.huzhou_stops())
        _, _, waybill_id = self.create_hz_nj_chain()
        report = self.tracking_svc.report_station(waybill_id, "湖州", "2026-12-10 13:30")
        self.assertFalse(report["ok"])
        self.assertEqual(report["code"], "outside_window")

    def test_station_not_on_timetable_rejected(self):
        self.import_and_publish("TT-HZ", self.huzhou_stops())
        _, _, waybill_id = self.create_hz_nj_chain()
        report = self.tracking_svc.report_station(waybill_id, "嘉兴", "2026-12-10 11:30")
        self.assertFalse(report["ok"])
        self.assertEqual(report["code"], "station_not_on_timetable")

    def test_must_follow_waybill_accepted_sequence(self):
        self.import_and_publish("TT-HZ", self.huzhou_stops())
        _, _, waybill_id = self.create_hz_nj_chain()
        # 跳过湖州直接报南京
        report = self.tracking_svc.report_station(waybill_id, "南京", "2026-12-10 15:30")
        self.assertFalse(report["ok"])
        self.assertEqual(report["code"], "out_of_order")
        self.assertEqual(report["expected_station"], "湖州")
        # 正常报湖州后再报南京成功
        self.assertTrue(self.tracking_svc.report_station(
            waybill_id, "湖州", "2026-12-10 11:30")["ok"])
        ok = self.tracking_svc.report_station(waybill_id, "南京", "2026-12-10 15:30")
        self.assertTrue(ok["ok"], ok)
        self.assertEqual(ok["accepted_sequence"], ["湖州", "南京"])
        # 重复上报同一站被拒绝
        dup = self.tracking_svc.report_station(waybill_id, "湖州", "2026-12-10 11:45")
        self.assertFalse(dup["ok"])
        self.assertEqual(dup["code"], "duplicate_station")

    def test_historical_records_keep_original_station_after_new_import(self):
        old_id, _ = self.import_and_publish("TT-CONF", self.huzhou_stops())
        _, _, waybill_id = self.create_hz_nj_chain()
        ok = self.tracking_svc.report_station(waybill_id, "湖州", "2026-12-10 11:30")
        self.assertTrue(ok["ok"])
        from app.store import store
        tracking_before = store.find("tracking", ok["tracking_id"])
        snapshot_before = list(store.find("waybill", waybill_id)["到站次序"])

        # 调度发布改经嘉兴的新班表
        new = self.timetable_svc.import_schedule(self.csv_rows("TT-CONF", self.jiaxing_stops()))
        self.timetable_svc.run_action(new["created"][0]["id"], "发布班表")

        # 已认定的历史到站记录原站名与班表编号不被导入改写
        tracking_after = store.find("tracking", ok["tracking_id"])
        self.assertEqual(tracking_after["当前坐标"], "湖州")
        self.assertEqual(tracking_after["班表记录"], old_id)
        snapshot_after = store.find("waybill", waybill_id)["到站次序"]
        self.assertEqual(snapshot_before, snapshot_after)
        self.assertEqual(snapshot_after[0]["站名"], "湖州")

    def test_conflicting_timetables_backfill_uses_adopted_one(self):
        old_id, _ = self.import_and_publish("TT-CAR", self.huzhou_stops())
        _, _, waybill_id = self.create_hz_nj_chain()
        # 司机正在上报首个中转站
        first = self.tracking_svc.report_station(waybill_id, "湖州", "2026-12-10 11:30")
        self.assertTrue(first["ok"])
        # 调度同时发布改经嘉兴的新表
        new = self.timetable_svc.import_schedule(self.csv_rows("TT-CAR", self.jiaxing_stops()))
        new_id = new["created"][0]["id"]
        self.timetable_svc.run_action(new_id, "发布班表")

        # 车辆实际采用的班表仍可查，且是老版本
        adopted = self.tracking_svc.adopted_timetable(waybill_id)
        self.assertIsNotNone(adopted)
        self.assertEqual(adopted["id"], old_id)
        self.assertEqual(self.timetable_svc.effective_timetable("杭州", "南京")["id"], new_id)

        # 后续补报按采用的老班表：报嘉兴（新表站点）被拒，报南京（老表下一站）成功
        jiaxing = self.tracking_svc.report_station(waybill_id, "嘉兴", "2026-12-10 11:00")
        self.assertFalse(jiaxing["ok"])
        self.assertEqual(jiaxing["code"], "station_not_on_timetable")
        nanjing = self.tracking_svc.report_station(waybill_id, "南京", "2026-12-10 15:30")
        self.assertTrue(nanjing["ok"], nanjing)
        self.assertEqual(nanjing["timetable_id"], old_id)

    def test_publish_jiaxing_before_first_station_then_only_jiaxing_accepted(self):
        # 老表（湖州）与新表（嘉兴）都先只导入为草稿
        old = self.timetable_svc.import_schedule(self.csv_rows("TT-SW", self.huzhou_stops()))
        old_id = old["created"][0]["id"]
        new = self.timetable_svc.import_schedule(self.csv_rows("TT-SW", self.jiaxing_stops()))
        self.assertEqual(new["created"][0]["版本"], 2)
        _, _, waybill_id = self.create_hz_nj_chain()

        # 车辆尚未确认首站时，直接发布嘉兴版本
        self.timetable_svc.run_action(new["created"][0]["id"], "发布班表")
        # 同编号老草稿仍为草稿；生效单唯一且是嘉兴版
        from app.store import store
        self.assertEqual(store.find("timetable", old_id)["status"], "草稿")
        effective = self.timetable_svc.effective_timetable("杭州", "南京")
        self.assertEqual(effective["停靠站次序"], "杭州>嘉兴>南京")

        # 分别报湖州与嘉兴：湖州不在生效停靠次序中，无法完成上报
        huzhou = self.tracking_svc.report_station(waybill_id, "湖州", "2026-12-10 11:30")
        self.assertFalse(huzhou["ok"])
        self.assertEqual(huzhou["code"], "station_not_on_timetable")
        # 嘉兴是生效表的下一站，可以完成下一步上报并锁定该班表
        jiaxing = self.tracking_svc.report_station(waybill_id, "嘉兴", "2026-12-10 11:00")
        self.assertTrue(jiaxing["ok"], jiaxing)
        self.assertEqual(jiaxing["timetable_id"], effective["id"])
        self.assertEqual(store.find("waybill", waybill_id)["采用班表"], effective["id"])

    def test_vehicle_mismatch_rejected(self):
        self.import_and_publish("TT-V", self.huzhou_stops())
        _, _, waybill_id = self.create_hz_nj_chain(vehicle="浙A00001")
        report = self.tracking_svc.report_station(
            waybill_id, "湖州", "2026-12-10 11:30", vehicle="浙B99999")
        self.assertFalse(report["ok"])
        self.assertEqual(report["code"], "vehicle_mismatch")


class TimetableRouterTests(TimetableTestBase):

    def test_csv_import_endpoint_and_error_payload(self):
        from app.routers.timetable import import_timetable, ImportPayload
        header = "班表编号,起点城市,终点城市,站序,站名,到达窗口,发车窗口,负责人,备注说明"
        lines = [header]
        for seq, name, arr, dep in self.huzhou_stops():
            lines.append(f"TT-CSV,杭州,南京,{seq},{name},{arr},{dep},调度王,")
        payload = ImportPayload(format="csv", content="\n".join(lines), source="hz_nj.csv")
        result = import_timetable(payload)
        self.assertTrue(result["ok"])
        self.assertEqual(result["source"], "hz_nj.csv")
        self.assertEqual(result["created"][0]["停靠站"][1]["来源行"], 3)

        bad_lines = [header,
                     "TT-BAD,杭州,南京,0,杭州,2026-12-10 07:00/2026-12-10 08:00,2026-12-10 08:00/2026-12-10 08:30,调度王,",
                     "TT-BAD,杭州,南京,1,湖州,2026-12-10 13:00/2026-12-10 11:00,2026-12-10 12:00/2026-12-10 12:30,调度王,"]
        with self.assertRaises(HTTPException) as ctx:
            import_timetable(ImportPayload(format="csv", content="\n".join(bad_lines)))
        self.assertEqual(ctx.exception.status_code, 422)
        self.assertEqual(ctx.exception.detail["errors"][0]["line"], 3)

    def test_report_endpoint_conflict_and_success(self):
        from app.routers.timetable import report_station, StationReport
        self.import_and_publish("TT-API", self.huzhou_stops())
        _, _, waybill_id = self.create_hz_nj_chain()
        with self.assertRaises(HTTPException) as ctx:
            report_station(StationReport(
                waybill_id=waybill_id, station="嘉兴", arrival_time="2026-12-10 11:00"))
        self.assertEqual(ctx.exception.status_code, 409)
        result = report_station(StationReport(
            waybill_id=waybill_id, station="湖州", arrival_time="2026-12-10 11:30"))
        self.assertTrue(result.ok)
        self.assertEqual(result.entry["timetable_code"], "TT-API")

    def test_effective_and_adopted_endpoints(self):
        from app.routers.timetable import effective_timetable, adopted_timetable
        record_id, _ = self.import_and_publish("TT-EP", self.huzhou_stops())
        _, _, waybill_id = self.create_hz_nj_chain()
        self.assertEqual(effective_timetable("杭州", "南京")["id"], record_id)
        with self.assertRaises(HTTPException):
            adopted_timetable(waybill_id)
        self.tracking_svc.report_station(waybill_id, "湖州", "2026-12-10 11:30")
        self.assertEqual(adopted_timetable(waybill_id)["id"], record_id)


if __name__ == "__main__":
    unittest.main()
