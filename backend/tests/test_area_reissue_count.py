"""看板「连续补发」按区域独立计数：不改变补发业务规则，只验计数与展示。"""

from __future__ import annotations

import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock, patch


class AreaReissueCountTests(unittest.TestCase):
    def _proc(self, code, name, areas):
        return SimpleNamespace(code=code, name=name, areas=areas, sort_order=1)

    def _area(self, code, name, reissue_count=0):
        return SimpleNamespace(
            code=code,
            name=name,
            reissue_count=reissue_count,
            last_identify_time=None,
            last_tz="",
            sort_order=1,
        )

    def _line_with_steam(self):
        a1 = self._area("QY_1", "蒸养1")
        a9 = self._area("QY_9", "蒸养9")
        a17 = self._area("QY_17", "蒸养17")
        proc = self._proc("GX_STEAM", "养护", [a1, a9, a17])
        line = SimpleNamespace(code="L1", name="线1", procedures=[proc], sort_order=1)
        return line, proc, a1, a9, a17

    def _project(self):
        return SimpleNamespace(
            id=1,
            reissue_enabled=True,
            push_enabled=False,
            test_made=0,
            resend_max=10,
            reissue_after_sec=10,
            reissue_before_sec=10,
        )

    def _emit(self, loc, line, areas_needed, n_pushes_times=None):
        from app.engine import runtime

        project = self._project()
        trolley = SimpleNamespace(tz="TZ_A", name="台车A", id=1)
        times = n_pushes_times or [
            datetime(2026, 5, 1, 8, 0, 10, tzinfo=timezone.utc),
            datetime(2026, 5, 1, 8, 0, 20, tzinfo=timezone.utc),
        ]
        # 按 need 拼够时间点
        flat = []
        for _p, _a, need in areas_needed:
            for i in range(need):
                flat.append(times[i % len(times)] + timedelta(seconds=i + len(flat)))
        pushes = []

        def fake_push(db, project, trolley, loc_like, kind, source, test, sport_state, identify_time, *a, **k):
            pushes.append((kind, loc_like.area_code, identify_time))
            return SimpleNamespace(id=len(pushes))

        with patch.object(runtime, "create_push", side_effect=fake_push), patch.object(
            runtime, "write_log"
        ), patch.object(runtime, "touch_area_seen"):
            runtime._emit_reissue_area_pushes(
                Mock(),
                project,
                trolley,
                loc,
                line,
                areas_needed,
                flat,
                False,
                "测试补发",
            )
        return pushes

    def test_only_reissued_areas_increment(self):
        """同工序三区只补发其中两个：各 +1，未补发区仍为 0。"""
        line, proc, a1, a9, a17 = self._line_with_steam()
        loc = SimpleNamespace(seq_reissue={}, reissue=0)
        pushes = self._emit(
            loc,
            line,
            [(proc, a1, 2), (proc, a17, 2)],
        )
        self.assertEqual(a1.reissue_count, 1)
        self.assertEqual(a9.reissue_count, 0)
        self.assertEqual(a17.reissue_count, 1)
        self.assertEqual(len(pushes), 4)
        self.assertEqual(loc.seq_reissue.get("GX_STEAM|养护"), 2)

    def test_one_batch_two_pushes_counts_once(self):
        """同一区域一次批次生成两条推送：计数只 +1。"""
        line, proc, a1, a9, a17 = self._line_with_steam()
        loc = SimpleNamespace(seq_reissue={}, reissue=0)
        pushes = self._emit(loc, line, [(proc, a1, 2)])
        self.assertEqual(len(pushes), 2)
        self.assertEqual(a1.reissue_count, 1)
        self.assertEqual(a9.reissue_count, 0)

    def test_two_batches_accumulate(self):
        """同一区域连续两次补发批次：计数为 2。"""
        line, proc, a1, a9, a17 = self._line_with_steam()
        loc = SimpleNamespace(seq_reissue={}, reissue=0)
        self._emit(loc, line, [(proc, a1, 2)])
        self._emit(loc, line, [(proc, a1, 2)])
        self.assertEqual(a1.reissue_count, 2)
        self.assertEqual(a9.reissue_count, 0)

    def test_real_visit_clears_only_that_area(self):
        """任意台车真实识别某区：只清该区，其它区不变。"""
        from app.engine import runtime

        line, proc, a1, a9, a17 = self._line_with_steam()
        a1.reissue_count = 1
        a17.reissue_count = 1
        loc = SimpleNamespace(seq_visited=[], seq_reissue={"GX_STEAM|养护": 2}, reissue=2)
        runtime.mark_real_proc_visit(loc, proc, a1)
        self.assertEqual(a1.reissue_count, 0)
        self.assertEqual(a9.reissue_count, 0)
        self.assertEqual(a17.reissue_count, 1)

    def test_shared_area_counter_across_trolleys(self):
        """不同台车影响同一区域计数（区域行共享）。"""
        line, proc, a1, a9, a17 = self._line_with_steam()
        loc1 = SimpleNamespace(seq_reissue={}, reissue=0)
        loc2 = SimpleNamespace(seq_reissue={}, reissue=0)
        self._emit(loc1, line, [(proc, a1, 1)])
        self.assertEqual(a1.reissue_count, 1)
        self._emit(loc2, line, [(proc, a1, 1)])
        self.assertEqual(a1.reissue_count, 2)

    def test_board_payload_shows_per_area(self):
        """看板刷新后各区域显示各自计数，不再取工序 max。"""
        from app.engine import runtime

        line, proc, a1, a9, a17 = self._line_with_steam()
        a1.reissue_count = 1
        a9.reissue_count = 0
        a17.reissue_count = 1
        project = SimpleNamespace(
            id=1,
            lines=[line],
            trolleys=[],
            push_enabled=False,
            reissue_enabled=True,
            monitor_enabled=False,
            offline=0.5,
            resend_max=10,
            tpl_custom=False,
            test_on=False,
            test_made=0,
            test_left=0,
            test_tick=0,
            advance_mode="normal",
            keep_sec=600,
        )
        db = Mock()
        db.scalars.return_value.all.return_value = []
        db.scalar.return_value = 0
        with patch.object(runtime, "offline_minutes", return_value=30), patch.object(
            runtime, "reissue_on", return_value=True
        ), patch.object(runtime, "adv_mode", return_value="normal"), patch.object(
            runtime, "adv_label", return_value=""
        ), patch.object(runtime, "keep_label", return_value=""):
            payload = runtime.board_payload(db, project)
        seen = payload["areaSeen"]
        self.assertEqual(seen["L1|GX_STEAM|养护|QY_1"]["reissue"], 1)
        self.assertEqual(seen["L1|GX_STEAM|养护|QY_9"]["reissue"], 0)
        self.assertEqual(seen["L1|GX_STEAM|养护|QY_17"]["reissue"], 1)

    def test_emit_does_not_depend_on_deliver_success(self):
        """加一时机在生成推送时；deliver 失败不改变已写入的区域计数。"""
        from app.engine import runtime

        line, proc, a1, a9, a17 = self._line_with_steam()
        loc = SimpleNamespace(seq_reissue={}, reissue=0)
        project = self._project()
        trolley = SimpleNamespace(tz="TZ_A", name="台车A", id=1)
        t0 = datetime(2026, 5, 1, 8, 0, 10, tzinfo=timezone.utc)
        t1 = datetime(2026, 5, 1, 8, 0, 50, tzinfo=timezone.utc)

        def fake_push(*args, **kwargs):
            # 模拟写入记录后 deliver 失败：计数已在 create_push 调用前写好
            return SimpleNamespace(id=1, status="failed")

        with patch.object(runtime, "create_push", side_effect=fake_push), patch.object(
            runtime, "write_log"
        ), patch.object(runtime, "touch_area_seen"):
            runtime._emit_reissue_area_pushes(
                Mock(),
                project,
                trolley,
                loc,
                line,
                [(proc, a1, 2)],
                [t0, t1],
                False,
                "失败场景",
            )
        self.assertEqual(a1.reissue_count, 1)

    def test_missing_need_unchanged_by_counter(self):
        """区域计数展示字段不参与是否补发判断（仍看推送统计）。"""
        from app.engine import runtime

        # 已有 2 条连续补发 → need 0，即使 reissue_count 为 0
        self.assertEqual(
            runtime._area_missing_need({"real": False, "reissue_n": 2}),
            0,
        )
        # 无推送 → need 2，即使 reissue_count 很大（判断不读该字段）
        self.assertEqual(runtime._area_missing_need(None), 2)

    def test_squeeze_bumps_vacated_area_without_reissue_push(self):
        """区域挤占：被挤出区域计数 +1；可发位置变更推送，但不因计数额外生成连续补发。"""
        from app.engine import runtime

        vacated = self._area("QY_1", "蒸养1", reissue_count=0)
        next_area = self._area("QY_9", "蒸养9", reissue_count=0)
        proc = self._proc("GX_STEAM", "养护", [vacated, next_area])
        line = SimpleNamespace(code="L1", name="线1", procedures=[proc], sort_order=1)
        loc = SimpleNamespace(
            proc_code="GX_STEAM",
            proc_name="养护",
            area_code="QY_1",
            area_name="蒸养1",
            line_code="L1",
            unassigned=False,
            seq_guard=False,
            retry_proc="",
            identify_time=None,
            kind="实时上报",
            source="auto",
            test=False,
            sport_state="still",
        )
        trolley = SimpleNamespace(id=7, tz="TZ_X", name="台车X")
        project = SimpleNamespace(id=1, test_tick=0)
        db = Mock()
        kinds = []

        def fake_push(db, project, trolley, loc_like, kind, *a, **k):
            kinds.append(kind)
            return SimpleNamespace(id=1)

        with patch.object(runtime, "create_push", side_effect=fake_push), patch.object(
            runtime, "write_log"
        ), patch.object(runtime, "assigned_on", return_value=[]), patch.object(
            runtime, "now_utc", return_value=datetime(2026, 5, 1, 8, 0, tzinfo=timezone.utc)
        ), patch.object(runtime, "update_seq_guard"):
            runtime.squeeze_forward(db, project, line, loc, trolley, vacated, set())

        self.assertEqual(vacated.reissue_count, 1)
        self.assertEqual(next_area.reissue_count, 0)
        self.assertEqual(loc.area_code, "QY_9")
        self.assertTrue(kinds)
        self.assertNotIn("连续补发", kinds)


class AreaReissueMigrationTests(unittest.TestCase):
    def test_reset_zeros_counts_once_and_skips_rerun(self):
        """一次性清零会把区域计数归零，重复 migrate 不会再次清零。"""
        from sqlalchemy import create_engine, text
        from sqlalchemy.orm import sessionmaker

        from app.db import Base
        from app.migrate import MIG_AREA_REISSUE_COUNT_RESET_V1, migrate
        from app.models import Area, Line, Procedure, Project

        engine = create_engine("sqlite:///:memory:")
        Base.metadata.create_all(engine)
        Session = sessionmaker(bind=engine)
        db = Session()
        p = Project(pid="T1", name="测", ingest_token="tok")
        db.add(p)
        db.flush()
        line = Line(project_id=p.id, code="L1", name="线1", sort_order=1)
        db.add(line)
        db.flush()
        proc = Procedure(line_id=line.id, code="G1", name="养护", sort_order=1)
        db.add(proc)
        db.flush()
        a1 = Area(procedure_id=proc.id, code="A1", name="蒸养1", sort_order=1, reissue_count=7)
        a2 = Area(procedure_id=proc.id, code="A2", name="蒸养9", sort_order=2, reissue_count=3)
        db.add_all([a1, a2])
        db.commit()
        db.close()

        migrate(engine)

        db = Session()
        counts = {
            r.code: r.reissue_count
            for r in db.query(Area).order_by(Area.code).all()
        }
        self.assertEqual(counts, {"A1": 0, "A2": 0})
        flags = [
            r[0]
            for r in db.execute(
                text("SELECT id FROM schema_migrations WHERE id = :id"),
                {"id": MIG_AREA_REISSUE_COUNT_RESET_V1},
            )
        ]
        self.assertEqual(flags, [MIG_AREA_REISSUE_COUNT_RESET_V1])
        db.close()

        # 新业务累计后再 migrate：不得再次清零
        db = Session()
        a1 = db.query(Area).filter_by(code="A1").one()
        a1.reissue_count = 5
        db.commit()
        db.close()

        migrate(engine)
        migrate(engine)

        db = Session()
        self.assertEqual(db.query(Area).filter_by(code="A1").one().reissue_count, 5)
        self.assertEqual(db.query(Area).filter_by(code="A2").one().reissue_count, 0)
        n = db.execute(
            text("SELECT COUNT(*) FROM schema_migrations WHERE id = :id"),
            {"id": MIG_AREA_REISSUE_COUNT_RESET_V1},
        ).scalar()
        self.assertEqual(n, 1)
        db.close()
        engine.dispose()

    def test_reset_does_not_touch_locations_or_pushes(self):
        """清零只动 areas.reissue_count，位置与推送记录保持不变。"""
        from sqlalchemy import create_engine, text
        from sqlalchemy.orm import sessionmaker

        from app.db import Base
        from app.migrate import migrate
        from app.models import Area, LatestLocation, Line, Procedure, Project, PushRecord, Trolley

        engine = create_engine("sqlite:///:memory:")
        Base.metadata.create_all(engine)
        Session = sessionmaker(bind=engine)
        db = Session()
        p = Project(pid="T2", name="测2", ingest_token="tok2")
        db.add(p)
        db.flush()
        line = Line(project_id=p.id, code="L1", name="线1", sort_order=1)
        db.add(line)
        db.flush()
        proc = Procedure(line_id=line.id, code="G1", name="养护", sort_order=1)
        db.add(proc)
        db.flush()
        area = Area(procedure_id=proc.id, code="A1", name="蒸养1", sort_order=1, reissue_count=9)
        db.add(area)
        t = Trolley(project_id=p.id, tz="TZ1", name="1#", reader="R1")
        db.add(t)
        db.flush()
        loc = LatestLocation(
            project_id=p.id,
            trolley_id=t.id,
            line_code="L1",
            proc_code="G1",
            proc_name="养护",
            area_code="A1",
            area_name="蒸养1",
            unassigned=False,
        )
        db.add(loc)
        push = PushRecord(
            project_id=p.id,
            trolley_tz="TZ1",
            seat_name="1#",
            line_code="L1",
            proc_code="G1",
            proc_name="养护",
            area_code="A1",
            kind="连续补发",
            status="pending",
        )
        db.add(push)
        db.commit()
        loc_id, push_id, area_id = loc.id, push.id, area.id
        db.close()

        migrate(engine)

        db = Session()
        self.assertEqual(db.get(Area, area_id).reissue_count, 0)
        loc2 = db.get(LatestLocation, loc_id)
        self.assertEqual(loc2.area_code, "A1")
        self.assertFalse(loc2.unassigned)
        push2 = db.get(PushRecord, push_id)
        self.assertEqual(push2.kind, "连续补发")
        self.assertEqual(push2.status, "pending")
        db.close()
        engine.dispose()


if __name__ == "__main__":
    unittest.main()
