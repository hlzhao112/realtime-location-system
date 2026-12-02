import unittest
from datetime import timedelta

from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import sessionmaker

from app.db import Base
from app.engine.acceptance import (
    AcceptanceError,
    _epc_rows,
    acceptance_export_rows,
    acceptance_view,
    clear_acceptance,
    confirm_seat,
    disable_acceptance,
    enable_acceptance,
    record_sighting,
    set_valid_days,
    start_acceptance,
)
from app.engine.parse import extract_epcs
from app.engine.runtime import now_utc
from app.models import AcceptanceHit, Area, Epc, Line, Procedure, Project, RawReport, TagNo, Trolley

SAMPLE_HEX = "BB02220011C3300E2806894000040E1ECCC8C53DDFA07E"
SAMPLE_EPC = "E2806894000040E1ECCC8C53"
OTHER_EPC = "E2806894000040E1ECCC8C99"


class AcceptanceTests(unittest.TestCase):
    def setUp(self):
        engine = create_engine("sqlite://")
        Base.metadata.create_all(engine)
        self.db = sessionmaker(bind=engine)()
        self.project = self._project("P-A", "瓯飞", "R1")
        self.other = self._project("P-B", "连云港项目", "R2")

    def tearDown(self):
        self.db.close()

    def _project(self, pid, name, reader):
        project = Project(pid=pid, name=name, ingest_token=f"tok-{pid}")
        self.db.add(project)
        self.db.flush()
        line = Line(project_id=project.id, code="L1", name="一线", sort_order=0)
        self.db.add(line)
        self.db.flush()
        proc = Procedure(line_id=line.id, code="GX", name="钢筋", sort_order=0)
        self.db.add(proc)
        self.db.flush()
        area = Area(procedure_id=proc.id, code="QY", name="钢筋区", sort_order=0)
        self.db.add(area)
        self.db.flush()
        tag = TagNo(area_id=area.id, no="TN-1", sort_order=0)
        self.db.add(tag)
        self.db.flush()
        self.db.add(Epc(project_id=project.id, tag_no_id=tag.id, epc_raw=SAMPLE_EPC, epc_norm=SAMPLE_EPC))
        self.db.add(Epc(project_id=project.id, tag_no_id=tag.id, epc_raw=OTHER_EPC, epc_norm=OTHER_EPC))
        self.db.add(Trolley(project_id=project.id, tz=f"TZ-{pid}", name="台座1", reader=reader, last_report_time=now_utc()))
        self.db.commit()
        self.db.refresh(project)
        return project

    def _epc(self, project, norm):
        view = acceptance_view(self.db, project)
        return next(row for row in view["epcs"] if row["epcNorm"] == norm)

    def test_flow_is_isolated_from_production(self):
        view = acceptance_view(self.db, self.project)
        self.assertEqual(view["phase"], "off")
        self.assertEqual(view["validDays"], 30)
        self.assertEqual(view["trolleys"][0]["seatId"], "R1")
        self.assertEqual(view["trolleys"][0]["name"], "台座1")
        self.assertNotEqual(view["trolleys"][0]["last"], "—")

        armed = enable_acceptance(self.db, self.project)
        self.assertEqual(armed["phase"], "armed")
        self.assertTrue(armed["enabled"])
        ready = confirm_seat(self.db, self.project, "外部读卡器-9")
        self.assertEqual(ready["phase"], "ready")
        self.assertEqual(ready["seatId"], "外部读卡器-9")
        self.assertTrue(ready["canStart"])
        self.assertEqual(ready["statusText"], "可以开始验收")

        when = now_utc()
        record_sighting(self.db, self.project.id, "外部读卡器-9", SAMPLE_HEX, when)
        self.db.commit()
        self.assertEqual(self._epc(self.project, SAMPLE_EPC)["status"], "未识别")

        started = start_acceptance(self.db, self.project)
        self.assertEqual(started["phase"], "running")
        self.assertTrue(all(row["status"] == "未识别" for row in started["epcs"]))

        record_sighting(self.db, self.project.id, "外部读卡器-9", SAMPLE_HEX, when)
        record_sighting(self.db, self.project.id, "OTHER", SAMPLE_HEX, when)
        record_sighting(self.db, self.project.id, "外部读卡器-9", "E2806894000040E1ECCC8C00", when)
        self.db.commit()
        hit = self._epc(self.project, SAMPLE_EPC)
        other = self._epc(self.project, OTHER_EPC)
        self.assertEqual(hit["status"], "有效")
        self.assertTrue(hit["seenText"])
        self.assertEqual(other["status"], "未识别")
        self.assertEqual(other["seenText"], "")
        stored = self.db.scalar(select(Epc).where(Epc.project_id == self.project.id, Epc.epc_norm == SAMPLE_EPC))
        self.assertIsNone(stored.last_read_time)
        self.assertEqual(self.db.scalar(select(func.count()).select_from(RawReport)), 0)

        cleared = clear_acceptance(self.db, self.project)
        self.assertTrue(all(row["seenText"] == "" for row in cleared["epcs"]))
        self.assertEqual(self.db.scalar(select(func.count()).select_from(AcceptanceHit)), 0)

        record_sighting(self.db, self.project.id, "外部读卡器-9", SAMPLE_HEX, when)
        self.db.commit()
        self.assertEqual(self._epc(self.project, SAMPLE_EPC)["status"], "有效")
        disable_acceptance(self.db, self.project)
        enable_acceptance(self.db, self.project)
        confirm_seat(self.db, self.project, "R1")
        restarted = start_acceptance(self.db, self.project)
        self.assertEqual(restarted["sessionNo"], 2)
        self.assertTrue(all(row["status"] == "未识别" for row in restarted["epcs"]))

        with self.assertRaises(AcceptanceError) as caught:
            enable_acceptance(self.db, self.other)
        self.assertEqual(caught.exception.status, 409)
        self.assertIn("瓯飞", str(caught.exception))

        ended = disable_acceptance(self.db, self.project)
        self.assertEqual(ended["phase"], "ended")
        self.assertFalse(ended["enabled"])
        opened = enable_acceptance(self.db, self.other)
        self.assertEqual(opened["phase"], "armed")

    def test_without_acceptance_shows_project_seat_reads(self):
        epc = self.db.scalar(select(Epc).where(Epc.project_id == self.project.id, Epc.epc_norm == SAMPLE_EPC))
        epc.last_read_time = now_utc()
        self.db.commit()
        self.db.refresh(self.project)
        shown = self._epc(self.project, SAMPLE_EPC)
        self.assertEqual(shown["status"], "有效")
        self.assertTrue(shown["seenText"])
        self.assertEqual(self._epc(self.project, OTHER_EPC)["status"], "未识别")

        enable_acceptance(self.db, self.project)
        confirm_seat(self.db, self.project, "外部读卡器-9")
        started = start_acceptance(self.db, self.project)
        self.assertEqual(started["phase"], "running")
        self.assertEqual(self._epc(self.project, SAMPLE_EPC)["status"], "未识别")
        disable_acceptance(self.db, self.project)
        self.assertEqual(self._epc(self.project, SAMPLE_EPC)["status"], "有效")

    def test_expiry_boundary_and_export_name(self):
        now = now_utc()
        hits = {SAMPLE_EPC: now - timedelta(days=30), OTHER_EPC: now - timedelta(days=30, seconds=2)}
        rows = {row["epcNorm"]: row for row in _epc_rows(self.project, hits, 30, now)}
        self.assertEqual(rows[SAMPLE_EPC]["status"], "有效")
        self.assertEqual(rows[OTHER_EPC]["status"], "已过期")

        set_valid_days(self.db, self.project, 7)
        self.assertEqual(acceptance_view(self.db, self.project)["validDays"], 7)
        with self.assertRaises(AcceptanceError):
            set_valid_days(self.db, self.project, 0)

        enable_acceptance(self.db, self.project)
        confirm_seat(self.db, self.project, "R1")
        start_acceptance(self.db, self.project)
        record_sighting(self.db, self.project.id, "R1", SAMPLE_HEX, now)
        self.db.commit()
        name, exported = acceptance_export_rows(self.db, self.project, q="钢筋")
        self.assertEqual(name, "瓯飞项目epc识别记录.xlsx")
        self.assertEqual(len(exported), 2)
        named, _rows = acceptance_export_rows(self.db, self.other)
        self.assertEqual(named, "连云港项目epc识别记录.xlsx")
        self.assertEqual(extract_epcs(SAMPLE_HEX, []), [SAMPLE_EPC])

    def test_seat_stays_locked_until_acceptance_ends(self):
        enable_acceptance(self.db, self.project)
        confirm_seat(self.db, self.project, "R1")
        with self.assertRaises(AcceptanceError):
            confirm_seat(self.db, self.project, "R1")
        start_acceptance(self.db, self.project)
        with self.assertRaises(AcceptanceError):
            confirm_seat(self.db, self.project, "R9")
