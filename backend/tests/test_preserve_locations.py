"""表格保存：清空原有位置 vs 保留原有位置。"""

from __future__ import annotations

import unittest
from datetime import datetime, timezone

from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app.db import Base
from app.engine.runtime import loc_of
from app.models import Area, Epc, LatestLocation, Line, Procedure, Project, TagNo, Trolley
from app.services import project_svc


def _now():
    return datetime(2026, 6, 1, 8, 0, tzinfo=timezone.utc)


class Dump(dict):
    def model_dump(self):
        return dict(self)


class PreserveLocationsTests(unittest.TestCase):
    def setUp(self):
        engine = create_engine("sqlite:///:memory:")
        Base.metadata.create_all(engine)
        self.Session = sessionmaker(bind=engine)
        self.db = self.Session()
        self.p = self._seed()

    def tearDown(self):
        self.db.close()

    def _seed(self):
        db = self.db
        p = Project(pid="P1", name="测试", ingest_token="tok-preserve", area_single=True)
        db.add(p)
        db.flush()
        line = Line(code="L1", name="线1", sort_order=1, project_id=p.id)
        db.add(line)
        db.flush()
        proc = Procedure(code="G1", name="合模", sort_order=1, line_id=line.id)
        db.add(proc)
        db.flush()
        area = Area(code="A1", name="钢筋区", sort_order=1, procedure_id=proc.id)
        db.add(area)
        db.flush()
        tag = TagNo(no="N1", sort_order=1, area_id=area.id)
        db.add(tag)
        db.flush()
        db.add(Epc(project_id=p.id, tag_no_id=tag.id, epc_raw="E2AA", epc_norm="E2AA"))
        t1 = Trolley(project_id=p.id, tz="TZ1", name="台车1", reader="R1")
        t2 = Trolley(project_id=p.id, tz="TZ2", name="台车2", reader="R2")
        db.add_all([t1, t2])
        db.flush()
        loc = loc_of(db, p, t1)
        loc.unassigned = False
        loc.line_code = "L1"
        loc.line_name = "线1"
        loc.proc_code = "G1"
        loc.proc_name = "合模"
        loc.area_code = "A1"
        loc.area_name = "钢筋区"
        loc.identify_time = _now()
        loc.cycle_started_at = _now()
        loc.seq_visited = ["G1|合模"]
        db.commit()
        return db.get(Project, p.id)

    def _lines(self, extra_areas=None):
        areas = [{"id": "A1", "name": "钢筋区", "nos": ["N1"], "epcs": ["E2AA"]}]
        if extra_areas:
            areas.extend(extra_areas)
        return [
            {
                "id": "L1",
                "name": "线1",
                "procs": [{"code": "G1", "name": "合模", "order": 1, "areas": areas}],
            }
        ]

    def _trolleys(self, extra=None):
        rows = [
            {"tz": "TZ1", "name": "台车1", "reader": "R1"},
            {"tz": "TZ2", "name": "台车2", "reader": "R2"},
        ]
        if extra:
            rows.extend(extra)
        return rows

    def _body(self, *, preserve, lines=None, trolleys=None, tag_nos=None):
        from types import SimpleNamespace

        return SimpleNamespace(
            pid="P1",
            name="测试",
            folder="",
            backup="",
            scan=5,
            stable=2,
            offline=0.5,
            batch=20,
            resendMax=10,
            reissueAfterSec=10,
            reissueBeforeSec=10,
            retry=3,
            logClean=30,
            keepSec=600,
            areaSingle=True,
            rawKeepMonth=1,
            pushKeepMonth=1,
            hexAggMin=0,
            inactiveDays=30,
            appId="",
            appSecret="",
            tokenUrl="",
            pushUrl="",
            lines=[Dump(x) for x in (lines or self._lines())],
            trolleys=[Dump(x) for x in (trolleys or self._trolleys())],
            tagNos=tag_nos or {"N1": ["E2AA"]},
            tpl=None,
            push=None,
            preserveLocations=preserve,
            baseUpdatedAt=None,
        )

    def _save(self, **kwargs):
        project_svc.apply_save(self.db, self.p, self._body(**kwargs))
        self.db.commit()
        self.p = self.db.get(Project, self.p.id)

    def test_clear_wipes_locations(self):
        t1 = next(t for t in self.p.trolleys if t.tz == "TZ1")
        old_loc_id = self.db.scalar(
            select(LatestLocation.id).where(LatestLocation.trolley_id == t1.id)
        )
        self.assertIsNotNone(old_loc_id)
        self._save(
            preserve=False,
            lines=self._lines([{"id": "A2", "name": "蒸养区", "nos": ["N2"], "epcs": ["E2BB"]}]),
            tag_nos={"N1": ["E2AA"], "N2": ["E2BB"]},
        )
        locs = self.db.scalars(select(LatestLocation).where(LatestLocation.project_id == self.p.id)).all()
        self.assertEqual(locs, [])
        self.assertIsNone(self.db.get(LatestLocation, old_loc_id))
        self.assertEqual({t.tz for t in self.p.trolleys}, {"TZ1", "TZ2"})

    def test_preserve_keeps_location_when_adding_area(self):
        t1 = next(t for t in self.p.trolleys if t.tz == "TZ1")
        old_id = t1.id
        self._save(
            preserve=True,
            lines=self._lines([{"id": "A2", "name": "蒸养区", "nos": ["N2"], "epcs": ["E2BB"]}]),
            tag_nos={"N1": ["E2AA"], "N2": ["E2BB"]},
        )
        t1b = next(t for t in self.p.trolleys if t.tz == "TZ1")
        self.assertEqual(t1b.id, old_id)
        loc = self.db.scalar(
            select(LatestLocation).where(
                LatestLocation.project_id == self.p.id, LatestLocation.trolley_id == old_id
            )
        )
        self.assertIsNotNone(loc)
        self.assertEqual(loc.area_code, "A1")
        areas = [a.code for pr in self.p.lines[0].procedures for a in pr.areas]
        self.assertEqual(set(areas), {"A1", "A2"})

    def test_preserve_add_trolley_no_fake_location(self):
        self._save(
            preserve=True,
            trolleys=self._trolleys([{"tz": "TZ3", "name": "台车3", "reader": "R3"}]),
        )
        t1 = next(t for t in self.p.trolleys if t.tz == "TZ1")
        loc1 = self.db.scalar(select(LatestLocation).where(LatestLocation.trolley_id == t1.id))
        self.assertEqual(loc1.area_code, "A1")
        t3 = next(t for t in self.p.trolleys if t.tz == "TZ3")
        loc3 = self.db.scalar(select(LatestLocation).where(LatestLocation.trolley_id == t3.id))
        self.assertIsNone(loc3)

    def test_preserve_both_tables_add(self):
        self._save(
            preserve=True,
            lines=self._lines([{"id": "A2", "name": "蒸养区", "nos": ["N2"], "epcs": ["E2BB"]}]),
            trolleys=self._trolleys([{"tz": "TZ3", "name": "台车3", "reader": "R3"}]),
            tag_nos={"N1": ["E2AA"], "N2": ["E2BB"]},
        )
        t1 = next(t for t in self.p.trolleys if t.tz == "TZ1")
        loc = self.db.scalar(select(LatestLocation).where(LatestLocation.trolley_id == t1.id))
        self.assertEqual(loc.area_code, "A1")
        self.assertEqual({t.tz for t in self.p.trolleys}, {"TZ1", "TZ2", "TZ3"})

    def test_preserve_blocks_missing_area_for_located_trolley(self):
        lines = [
            {
                "id": "L1",
                "name": "线1",
                "procs": [
                    {
                        "code": "G1",
                        "name": "合模",
                        "order": 1,
                        "areas": [{"id": "A9", "name": "新区", "nos": ["N9"], "epcs": ["E299"]}],
                    }
                ],
            }
        ]
        with self.assertRaises(ValueError) as ctx:
            project_svc.apply_save(
                self.db, self.p, self._body(preserve=True, lines=lines, tag_nos={"N9": ["E299"]})
            )
        self.db.rollback()
        self.p = self.db.get(Project, self.p.id)
        self.assertIn("TZ1", str(ctx.exception))
        self.assertIn("找不到对应区域", str(ctx.exception))
        t1 = next(t for t in self.p.trolleys if t.tz == "TZ1")
        loc = self.db.scalar(select(LatestLocation).where(LatestLocation.trolley_id == t1.id))
        self.assertEqual(loc.area_code, "A1")

    def test_preserve_blocks_missing_trolley(self):
        with self.assertRaises(ValueError) as ctx:
            project_svc.apply_save(
                self.db,
                self.p,
                self._body(preserve=True, trolleys=[{"tz": "TZ1", "name": "台车1", "reader": "R1"}]),
            )
        self.db.rollback()
        self.assertIn("TZ2", str(ctx.exception))

    def test_preserve_does_not_create_push(self):
        from unittest.mock import patch

        with patch.object(project_svc, "write_log"):
            with patch("app.engine.runtime.create_push") as push:
                self._save(
                    preserve=True,
                    lines=self._lines([{"id": "A2", "name": "蒸养区", "nos": ["N2"], "epcs": ["E2BB"]}]),
                    tag_nos={"N1": ["E2AA"], "N2": ["E2BB"]},
                )
                push.assert_not_called()

    def test_preserve_allows_moving_epc_to_new_area(self):
        """EPC 从旧区域改挂到新区时，须先清旧 EPC 再插入，不能报唯一约束冲突。"""
        self._save(
            preserve=True,
            lines=[
                {
                    "id": "L1",
                    "name": "线1",
                    "procs": [
                        {
                            "code": "G1",
                            "name": "合模",
                            "order": 1,
                            "areas": [
                                {"id": "A1", "name": "钢筋区", "nos": ["N1"], "epcs": []},
                                {"id": "A2", "name": "蒸养区", "nos": ["N2"], "epcs": ["E2AA"]},
                            ],
                        }
                    ],
                }
            ],
            tag_nos={"N1": [], "N2": ["E2AA"]},
        )
        norms = [
            e.epc_norm
            for e in self.db.scalars(select(Epc).where(Epc.project_id == self.p.id)).all()
        ]
        self.assertEqual(norms, ["E2AA"])


if __name__ == "__main__":
    unittest.main()
