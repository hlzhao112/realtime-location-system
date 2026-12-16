import unittest
from datetime import datetime, timedelta, timezone

from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app.db import Base
from app.engine.parse import apply_report, should_write_raw
from app.engine.runtime import (
    add_calendar_months,
    apply_place,
    asset_details,
    batch_repush_ids,
    cleanup_retention,
    list_pushes,
    loc_of,
    place_trolley,
)
from app.models import Area, Epc, Line, Procedure, Project, PushRecord, RawReport, TagNo, Trolley


def _now():
    return datetime(2026, 11, 15, 8, 0, tzinfo=timezone.utc)


class OccupyHexTests(unittest.TestCase):
    def setUp(self):
        engine = create_engine("sqlite:///:memory:")
        Base.metadata.create_all(engine)
        self.Session = sessionmaker(bind=engine)
        self.db = self.Session()
        self.project, self.trolleys = self._seed(area_single=True)

    def tearDown(self):
        self.db.close()

    def _seed(self, area_single=True, hex_agg_min=5, inactive_days=30):
        db = self.db
        p = Project(
            pid="OF",
            name="制梁",
            ingest_token="tok-occupy",
            area_single=area_single,
            hex_agg_min=hex_agg_min,
            inactive_days=inactive_days,
            raw_keep_month=1,
            push_keep_month=1,
        )
        db.add(p)
        db.flush()
        line = Line(code="L1", name="1#线", sort_order=1, project_id=p.id)
        db.add(line)
        db.flush()
        trolleys = []
        epc_n = 1
        for i in range(3):
            proc = Procedure(code=f"G{i+1}", name=f"工序{i+1}", sort_order=i + 1, line_id=line.id)
            db.add(proc)
            db.flush()
            for j in range(2):
                area = Area(code=f"A{i+1}{j+1}", name=f"区域{i+1}-{j+1}", sort_order=j + 1, procedure_id=proc.id)
                db.add(area)
                db.flush()
                tag = TagNo(no=f"NO{i+1}{j+1}", sort_order=1, area_id=area.id)
                db.add(tag)
                db.flush()
                epc = f"E2806894000040E1ECCC8C{epc_n:02d}"
                epc_n += 1
                db.add(Epc(project_id=p.id, tag_no_id=tag.id, epc_raw=epc, epc_norm=epc))
        for i in range(4):
            t = Trolley(project_id=p.id, tz=f"TZ{i+1}", name=f"台座{i+1}", reader=f"R{i+1}")
            db.add(t)
            trolleys.append(t)
        db.commit()
        p = db.get(Project, p.id)
        db.refresh(p)
        line = p.lines[0]
        for proc in line.procedures:
            _ = list(proc.areas)
        return p, trolleys

    def _reload(self):
        self.project = self.db.get(Project, self.project.id)
        self.trolleys = list(self.project.trolleys)
        return self.project.lines[0]

    def _place(self, trolley, proc_i, area_i, make_push=False):
        line = self._reload()
        proc = line.procedures[proc_i]
        area = proc.areas[area_i]
        apply_place(
            self.db,
            self.project,
            trolley,
            line,
            proc,
            area,
            source="auto",
            kind="实时上报",
            test=False,
            sport_state="moving",
            identify_time=_now(),
            make_push=make_push,
        )
        self.db.flush()
        return loc_of(self.db, self.project, trolley)

    def test_same_proc_next_area(self):
        t1, t2 = self.trolleys[0], self.trolleys[1]
        self._place(t1, 0, 0)
        self._place(t2, 0, 0)
        loc1 = loc_of(self.db, self.project, t1)
        loc2 = loc_of(self.db, self.project, t2)
        self.assertFalse(loc2.unassigned)
        self.assertEqual(loc2.area_code, "A11")
        self.assertFalse(loc1.unassigned)
        self.assertEqual(loc1.proc_code, "G1")
        self.assertEqual(loc1.area_code, "A12")
        line = self._reload()
        vacated = line.procedures[0].areas[0]
        self.assertEqual(vacated.reissue_count, 1)

    def test_first_proc_last_area_goes_idle(self):
        t1, t2 = self.trolleys[0], self.trolleys[1]
        self._place(t1, 0, 1)
        self._place(t2, 0, 1)
        loc1 = loc_of(self.db, self.project, t1)
        self.assertTrue(loc1.unassigned)
        self.assertEqual(loc1.area_code, "")

    def test_middle_proc_last_area_to_next_proc(self):
        t1, t2 = self.trolleys[0], self.trolleys[1]
        self._place(t1, 1, 1)
        self._place(t2, 1, 1)
        loc1 = loc_of(self.db, self.project, t1)
        self.assertFalse(loc1.unassigned)
        self.assertEqual(loc1.proc_code, "G3")
        self.assertEqual(loc1.area_code, "A31")

    def test_last_proc_last_area_goes_idle(self):
        t1, t2 = self.trolleys[0], self.trolleys[1]
        self._place(t1, 2, 1)
        self._place(t2, 2, 1)
        loc1 = loc_of(self.db, self.project, t1)
        self.assertTrue(loc1.unassigned)

    def test_cascade_middle_slots(self):
        t1, t2, t3 = self.trolleys[0], self.trolleys[1], self.trolleys[2]
        self._place(t1, 1, 0)
        self._place(t2, 1, 1)
        self._place(t3, 1, 0)
        loc1 = loc_of(self.db, self.project, t1)
        loc2 = loc_of(self.db, self.project, t2)
        loc3 = loc_of(self.db, self.project, t3)
        self.assertEqual(loc3.area_code, "A21")
        self.assertEqual(loc1.area_code, "A22")
        self.assertEqual(loc2.proc_code, "G3")
        self.assertEqual(loc2.area_code, "A31")

    def test_multi_mode_no_squeeze(self):
        self.project.area_single = False
        self.db.flush()
        t1, t2 = self.trolleys[0], self.trolleys[1]
        self._place(t1, 0, 0)
        self._place(t2, 0, 0)
        loc1 = loc_of(self.db, self.project, t1)
        loc2 = loc_of(self.db, self.project, t2)
        self.assertEqual(loc1.area_code, "A11")
        self.assertEqual(loc2.area_code, "A11")
        self.assertFalse(loc1.unassigned)
        self.assertFalse(loc2.unassigned)

    def test_hex_agg_same_skips_and_diff_resets(self):
        p = self.project
        t0 = _now()
        hex_a = "BB02220011C3300E2806894000040E1ECCC8C53DDFA07E"
        hex_b = "BB02220011C3300E2806894000040E1ECCC8C99DDFA07E"
        self.assertTrue(should_write_raw(self.db, p, "R1", hex_a, t0))
        self.db.add(RawReport(project_id=p.id, device_id="R1", hex_data=hex_a, epcs=[], report_day="2026-11-15", ts=t0))
        self.db.flush()
        self.assertFalse(should_write_raw(self.db, p, "R1", hex_a, t0 + timedelta(minutes=4)))
        self.assertTrue(should_write_raw(self.db, p, "R1", hex_b, t0 + timedelta(minutes=1)))
        self.assertTrue(should_write_raw(self.db, p, "R2", hex_a, t0 + timedelta(minutes=1)))
        self.assertTrue(should_write_raw(self.db, p, "R1", hex_a, t0 + timedelta(minutes=6)))

    def test_apply_report_hex_agg_keeps_one_row(self):
        p = self.project
        hex_a = "BB02220011C3300E2806894000040E1ECCC8C53DDFA07E"
        t0 = _now()
        apply_report(self.db, p, "R1", hex_a, [], t0, None)
        apply_report(self.db, p, "R1", hex_a, [], t0 + timedelta(minutes=2), None)
        n = self.db.scalar(select(RawReport).where(RawReport.project_id == p.id).order_by(RawReport.id))
        count = len(self.db.scalars(select(RawReport).where(RawReport.project_id == p.id)).all())
        self.assertEqual(count, 1)
        self.assertIsNotNone(n)
        t1 = self.trolleys[0]
        self.db.refresh(t1)
        last = t1.last_report_time
        self.assertIsNotNone(last)
        if last.tzinfo is None:
            last = last.replace(tzinfo=timezone.utc)
        self.assertEqual(last, t0 + timedelta(minutes=2))

    def test_location_change_creates_realtime_push(self):
        p = self.project
        epc = "E2806894000040E1ECCC8C01"
        t0 = _now()
        apply_report(self.db, p, "R1", "", [epc], t0, None)
        apply_report(self.db, p, "R1", "", [epc], t0 + timedelta(seconds=2), None)
        pushes = self.db.scalars(select(PushRecord).where(PushRecord.project_id == p.id, PushRecord.trolley_tz == "TZ1")).all()
        # 首次入位立刻实时上报；同位置刷新不再重复建实时上报
        self.assertEqual(len(pushes), 1)
        self.assertEqual(pushes[0].kind, "实时上报")
        loc = loc_of(self.db, p, self.trolleys[0])
        self.assertEqual(loc.area_code, "A11")
        seen = loc.identify_time
        if seen.tzinfo is None:
            seen = seen.replace(tzinfo=timezone.utc)
        self.assertEqual(seen, t0 + timedelta(seconds=2))

    def test_line_switch_reissue_times_do_not_overlap(self):
        """换线：旧线尾部补发与新线开轮补发识别时间不得重叠（对齐 TZ_4829 场景）。"""
        p = self.project
        p.reissue_after_sec = 10
        p.reissue_before_sec = 10
        self.db.flush()
        # 第二条：L1 / L2，各 3 工序 × 1 区
        line1 = self._reload()
        line2 = Line(code="L2", name="2#线", sort_order=2, project_id=p.id)
        self.db.add(line2)
        self.db.flush()
        for i, name in enumerate(("浇筑", "蒸养", "张拉"), start=1):
            proc = Procedure(code=f"N{i}", name=name, sort_order=i, line_id=line2.id)
            self.db.add(proc)
            self.db.flush()
            self.db.add(Area(code=f"B{i}1", name=f"{name}区", sort_order=1, procedure_id=proc.id))
        self.db.flush()
        t1 = self.trolleys[0]
        t_cast = _now()
        t_mid = t_cast + timedelta(seconds=30)
        t_last = t_cast + timedelta(seconds=54)
        t_switch = t_cast + timedelta(seconds=111)  # ~57s after 张拉，对齐现场间隔
        # 旧线走到第 3 道（末道前一），留下尾部第… 本 seed 只有 3 道，把 L1 的 G3 当「张拉」，无更尾部
        # 改为：先在 L1 走到 G2，再造一条「假尾部」——扩展 L1 第 4 道压浆
        line1 = self._reload()
        proc4 = Procedure(code="G4", name="压浆", sort_order=4, line_id=line1.id)
        self.db.add(proc4)
        self.db.flush()
        self.db.add(Area(code="A41", name="压浆区", sort_order=1, procedure_id=proc4.id))
        self.db.commit()
        p = self.db.get(Project, p.id)
        line1 = self._reload()
        # 浇筑 → 蒸养 → 张拉（留下压浆）
        for proc_i, when in ((0, t_cast), (1, t_mid), (2, t_last)):
            line1 = self._reload()
            apply_place(
                self.db,
                p,
                t1,
                line1,
                line1.procedures[proc_i],
                line1.procedures[proc_i].areas[0],
                source="manual",
                kind="手动拖拽",
                test=False,
                sport_state="still",
                identify_time=when,
                make_push=True,
            )
        # 换到 L2 蒸养（跳过浇筑）
        p = self.db.get(Project, p.id)
        line2 = next(l for l in p.lines if l.code == "L2")
        apply_place(
            self.db,
            p,
            t1,
            line2,
            line2.procedures[1],
            line2.procedures[1].areas[0],
            source="manual",
            kind="手动拖拽",
            test=False,
            sport_state="still",
            identify_time=t_switch,
            make_push=True,
        )
        rows = self.db.scalars(
            select(PushRecord)
            .where(PushRecord.project_id == p.id, PushRecord.trolley_tz == "TZ1", PushRecord.kind == "连续补发")
            .order_by(PushRecord.identify_time.asc(), PushRecord.id.asc())
        ).all()
        # 换线当刻产生的：旧线压浆 + 新线浇筑
        switch_reissues = [
            r
            for r in rows
            if (r.identify_time.replace(tzinfo=timezone.utc) if r.identify_time.tzinfo is None else r.identify_time)
            >= t_last
        ]
        old_ys = [r for r in switch_reissues if r.line_code == "L1" and r.proc_code == "G4"]
        new_cast = [r for r in switch_reissues if r.line_code == "L2" and r.proc_code == "N1"]
        self.assertEqual(len(old_ys), 2, [(r.line_code, r.proc_code, r.identify_time) for r in switch_reissues])
        self.assertEqual(len(new_cast), 2, [(r.line_code, r.proc_code, r.identify_time) for r in switch_reissues])

        def _ts(r):
            t = r.identify_time
            return t.replace(tzinfo=timezone.utc) if t.tzinfo is None else t

        old_times = sorted(_ts(r) for r in old_ys)
        new_times = sorted(_ts(r) for r in new_cast)
        self.assertLessEqual(old_times[-1], new_times[0])
        self.assertNotEqual(old_times, new_times)

    def test_manual_drag_to_unassigned(self):
        """台车可从区域拖回未分配：清空落位，保留产线，不新增客户推送。"""
        p = self.project
        t1 = self.trolleys[0]
        self._place(t1, 0, 0, make_push=True)
        n_before = len(
            self.db.scalars(
                select(PushRecord).where(PushRecord.project_id == p.id, PushRecord.trolley_tz == "TZ1")
            ).all()
        )
        out = place_trolley(self.db, p, t1.tz, "L1", "", "", unassigned=True)
        self.assertTrue(out.get("unassigned"))
        loc = loc_of(self.db, p, t1)
        self.assertTrue(loc.unassigned)
        self.assertEqual(loc.area_code, "")
        self.assertEqual(loc.proc_code, "")
        self.assertEqual(loc.line_code, "L1")
        n_after = len(
            self.db.scalars(
                select(PushRecord).where(PushRecord.project_id == p.id, PushRecord.trolley_tz == "TZ1")
            ).all()
        )
        self.assertEqual(n_after, n_before)

    def test_rollback_one_step_is_ignored(self):
        """第三道 → 第二道：回退一道，忽略，看板与推送保持第三道。"""
        p = self.project
        t1 = self.trolleys[0]
        t0 = _now()
        self._place(t1, 2, 0, make_push=True)
        loc_before = loc_of(self.db, p, t1)
        self.assertEqual(loc_before.proc_code, "G3")
        n_before = len(
            self.db.scalars(
                select(PushRecord).where(PushRecord.project_id == p.id, PushRecord.trolley_tz == "TZ1")
            ).all()
        )
        line = self._reload()
        apply_place(
            self.db,
            p,
            t1,
            line,
            line.procedures[1],
            line.procedures[1].areas[0],
            source="manual",
            kind="手动拖拽",
            test=False,
            sport_state="still",
            identify_time=t0 + timedelta(hours=1),
            make_push=True,
        )
        loc = loc_of(self.db, p, t1)
        self.assertEqual(loc.proc_code, "G3")
        self.assertEqual(loc.area_code, "A31")
        pushes = self.db.scalars(
            select(PushRecord).where(PushRecord.project_id == p.id, PushRecord.trolley_tz == "TZ1")
        ).all()
        self.assertEqual(len(pushes), n_before)
        self.assertFalse(any(r.proc_code == "G2" and r.kind == "手动拖拽" for r in pushes))

    def test_rollback_two_steps_restarts_and_reissues_prior(self):
        """第三道 → 第一道：回退两道，开新轮；落在首道无前置补发，看板更新并上报。"""
        p = self.project
        t1 = self.trolleys[0]
        t0 = _now()
        self._place(t1, 2, 0, make_push=True)
        n_before = len(
            self.db.scalars(
                select(PushRecord).where(PushRecord.project_id == p.id, PushRecord.trolley_tz == "TZ1")
            ).all()
        )
        line = self._reload()
        apply_place(
            self.db,
            p,
            t1,
            line,
            line.procedures[0],
            line.procedures[0].areas[0],
            source="manual",
            kind="手动拖拽",
            test=False,
            sport_state="still",
            identify_time=t0 + timedelta(hours=1),
            make_push=True,
        )
        loc = loc_of(self.db, p, t1)
        self.assertEqual(loc.proc_code, "G1")
        self.assertEqual(loc.area_code, "A11")
        pushes = self.db.scalars(
            select(PushRecord).where(PushRecord.project_id == p.id, PushRecord.trolley_tz == "TZ1")
        ).all()
        new_pushes = pushes[n_before:]
        self.assertTrue(any(r.proc_code == "G1" and r.kind == "手动拖拽" for r in new_pushes))
        # 落在首道首区，新一轮无跳过区域 → 本轮不应新增连续补发
        self.assertFalse(any(r.kind == "连续补发" for r in new_pushes))

    def test_continuous_ignore_then_two_step_restart(self):
        """第三道→第二道忽略后，再识别第一道：按有效第三道→第一道开新轮。"""
        p = self.project
        t1 = self.trolleys[0]
        t0 = _now()
        self._place(t1, 2, 0, make_push=True)
        line = self._reload()
        apply_place(
            self.db,
            p,
            t1,
            line,
            line.procedures[1],
            line.procedures[1].areas[0],
            source="manual",
            kind="手动拖拽",
            test=False,
            sport_state="still",
            identify_time=t0 + timedelta(minutes=10),
            make_push=True,
        )
        self.assertEqual(loc_of(self.db, p, t1).proc_code, "G3")
        line = self._reload()
        apply_place(
            self.db,
            p,
            t1,
            line,
            line.procedures[0],
            line.procedures[0].areas[0],
            source="manual",
            kind="手动拖拽",
            test=False,
            sport_state="still",
            identify_time=t0 + timedelta(minutes=20),
            make_push=True,
        )
        loc = loc_of(self.db, p, t1)
        self.assertEqual(loc.proc_code, "G1")
        self.assertEqual(loc.area_code, "A11")

    def test_advance_to_third_does_not_repeat_first_reissue(self):
        """手动拖到第 2 道会补第 1 道；再拖到第 3 道不应把第 1 道再补一遍。"""
        p = self.project
        t1 = self.trolleys[0]
        t0 = _now()
        line = self._reload()
        apply_place(
            self.db,
            p,
            t1,
            line,
            line.procedures[1],
            line.procedures[1].areas[0],
            source="manual",
            kind="手动拖拽",
            test=False,
            sport_state="still",
            identify_time=t0,
            make_push=True,
        )
        line = self._reload()
        apply_place(
            self.db,
            p,
            t1,
            line,
            line.procedures[2],
            line.procedures[2].areas[0],
            source="manual",
            kind="手动拖拽",
            test=False,
            sport_state="still",
            identify_time=t0 + timedelta(seconds=30),
            make_push=True,
        )
        pushes = self.db.scalars(
            select(PushRecord)
            .where(PushRecord.project_id == p.id, PushRecord.trolley_tz == "TZ1")
            .order_by(PushRecord.id.asc())
        ).all()
        kinds = [(r.proc_code, r.kind) for r in pushes]
        reissue_g1 = [r for r in pushes if r.proc_code == "G1" and r.kind == "连续补发"]
        self.assertEqual(len(reissue_g1), 4, kinds)
        self.assertIn(("G2", "手动拖拽"), kinds)
        self.assertIn(("G3", "手动拖拽"), kinds)

    def test_restart_onto_first_proc_via_mqtt(self):
        """MQTT：末道回退到第 1 道（≥2 道）开新轮并更新位置；回退到第 2 道则忽略。"""
        p = self.project
        t1 = self.trolleys[0]
        self._place(t1, proc_i=2, area_i=0, make_push=True)
        # 回退一道到 G2：忽略
        epc_g2 = "E2806894000040E1ECCC8C03"
        when = _now() + timedelta(hours=1)
        out = apply_report(self.db, p, "R1", "", [epc_g2], when, None)
        self.assertEqual(out.get("reason"), "ignore_rollback_1")
        self.assertEqual(loc_of(self.db, p, t1).proc_code, "G3")
        # 回退两道到 G1：开新轮
        epc_g1 = "E2806894000040E1ECCC8C01"
        out2 = apply_report(self.db, p, "R1", "", [epc_g1], when + timedelta(minutes=1), None)
        self.assertNotEqual(out2.get("reason"), "ignore_rollback_1")
        loc = loc_of(self.db, p, t1)
        self.assertEqual(loc.proc_code, "G1")
        self.assertEqual(loc.area_code, "A11")
        pushes = self.db.scalars(
            select(PushRecord)
            .where(PushRecord.project_id == p.id, PushRecord.trolley_tz == "TZ1")
            .order_by(PushRecord.id.asc())
        ).all()
        kinds = [(r.proc_code, r.kind) for r in pushes]
        self.assertIn(("G1", "实时上报"), kinds)
        self.assertNotIn(("G2", "实时上报"), kinds)

    def test_retain_same_place_does_not_refresh_identify_time(self):
        """MQTT retain/回补同位置时不应把识别时间刷成服务器同一秒。"""
        p = self.project
        epc = "E2806894000040E1ECCC8C01"
        t0 = _now() - timedelta(minutes=30)
        apply_report(self.db, p, "R1", "", [epc], t0, None, refresh_seen=True)
        apply_report(
            self.db, p, "R1", "", [epc], _now(), None, refresh_seen=False
        )
        loc = loc_of(self.db, p, self.trolleys[0])
        seen = loc.identify_time
        if seen.tzinfo is None:
            seen = seen.replace(tzinfo=timezone.utc)
        self.assertEqual(seen, t0)

    def test_list_pushes_orders_by_identify_time_desc(self):
        """推送记录按识别时间倒序，最近的在最上面；时间相同再按 id 倒序。"""
        p = self.project
        t0 = _now()
        older = PushRecord(
            project_id=p.id,
            trolley_tz="TZ1",
            seat_name="台座1",
            identify_time=t0,
            payload={},
            status="success",
        )
        newer = PushRecord(
            project_id=p.id,
            trolley_tz="TZ1",
            seat_name="台座1",
            identify_time=t0 + timedelta(seconds=20),
            payload={},
            status="success",
        )
        backdated = PushRecord(
            project_id=p.id,
            trolley_tz="TZ1",
            seat_name="台座1",
            identify_time=t0 + timedelta(seconds=10),
            payload={},
            status="success",
        )
        self.db.add_all([older, newer, backdated])
        self.db.flush()
        rows, total = list_pushes(self.db, p, paginate=False)
        self.assertEqual(total, 3)
        self.assertEqual([r.id for r in rows], [newer.id, backdated.id, older.id])

    def test_calendar_month_cleanup(self):
        p = self.project
        old = _now() - timedelta(days=40)
        fresh = _now()
        self.db.add(RawReport(project_id=p.id, device_id="R1", hex_data="AA", epcs=[], report_day="2026-10-01", ts=old))
        self.db.add(RawReport(project_id=p.id, device_id="R1", hex_data="BB", epcs=[], report_day="2026-11-15", ts=fresh))
        self.db.add(
            PushRecord(
                project_id=p.id,
                trolley_tz="TZ1",
                seat_name="台座1",
                identify_time=old,
                payload={},
                status="success",
            )
        )
        self.db.add(
            PushRecord(
                project_id=p.id,
                trolley_tz="TZ1",
                seat_name="台座1",
                identify_time=fresh,
                payload={},
                status="success",
            )
        )
        self.db.flush()
        cleanup_retention(self.db, p)
        self.db.flush()
        raws = self.db.scalars(select(RawReport).where(RawReport.project_id == p.id)).all()
        pushes = self.db.scalars(select(PushRecord).where(PushRecord.project_id == p.id)).all()
        self.assertEqual([r.hex_data for r in raws], ["BB"])
        self.assertEqual(len(pushes), 1)
        when = pushes[0].identify_time
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        self.assertEqual(when, fresh)

    def test_add_calendar_months_jan_to_feb(self):
        dt = datetime(2026, 1, 31, 12, 0, tzinfo=timezone.utc)
        out = add_calendar_months(dt, 1)
        self.assertEqual(out.month, 2)
        self.assertEqual(out.day, 28)

    def test_batch_repush_ids_time_range(self):
        p = self.project
        t0 = _now()
        ids = []
        for i, when in enumerate([t0 - timedelta(hours=3), t0 - timedelta(hours=1), t0 + timedelta(hours=1)]):
            rec = PushRecord(
                project_id=p.id,
                trolley_tz="TZ1",
                seat_name="台座1",
                identify_time=when,
                payload={"i": i},
                status="success",
            )
            self.db.add(rec)
            self.db.flush()
            ids.append(rec.id)
        got = batch_repush_ids(self.db, p, t0 - timedelta(hours=2), t0)
        self.assertEqual(got, [ids[1]])

    def test_asset_details_never_and_abnormal(self):
        p = self.project
        t1 = self.trolleys[0]
        t1.last_report_time = _now() - timedelta(days=40)
        epc = self.db.scalars(select(Epc).where(Epc.project_id == p.id)).first()
        epc.last_read_time = None
        epc.last_hex = ""
        self.db.flush()
        data = asset_details(self.db, p)
        tz_row = next(r for r in data["trolleys"] if r["tz"] == "TZ1")
        self.assertTrue(tz_row["abnormal"])
        self.assertEqual(tz_row["status"], "可能存在异常")
        never = next(r for r in data["trolleys"] if r["tz"] == "TZ2")
        self.assertEqual(never["last"], "— / 从未上报")
        tag = next(r for r in data["tags"] if r["epc"] == (epc.epc_raw or epc.epc_norm))
        self.assertEqual(tag["last"], "— / 从未读取")
        self.assertTrue(tag["never"])


if __name__ == "__main__":
    unittest.main()
