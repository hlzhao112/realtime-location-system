import json
import time
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock, patch

from app.engine import customer
from app.engine.customer import (
    TOKEN_CACHE,
    build_customer_payload,
    get_customer_token,
    identify_time_text,
    movement_status,
    post_customer,
    render_template,
)


def _project(**kwargs):
    defaults = dict(
        pid="CSCJ",
        name="HL项目",
        app_id="app",
        app_secret="secret",
        token_url="http://token.example/token",
        push_url="http://push.example/data",
        retry=3,
        tpl_json='{"areaCode":"${areaCode}","beamAssetsCode":"${beamAssetsCode}","beamLineCode":"${beamLineCode}","identifyTime":"${identifyTime}","procedureCode":"${procedureCode}","sportState":"${sportState}"}',
    )
    defaults.update(kwargs)
    return SimpleNamespace(**defaults)


class CustomerPushTests(unittest.TestCase):
    def setUp(self):
        TOKEN_CACHE.clear()

    def test_replace_identify_time_only(self):
        payload = {
            "areaCode": "QY_178",
            "beamAssetsCode": "TZ_254",
            "identifyTime": "2026-07-13 00:00:01",
            "nested": {"identifyTime": "2026-07-13 00:00:01", "keep": 1},
        }
        out = customer.replace_identify_time(payload, "2026-09-06 15:00:00")
        self.assertEqual(out["identifyTime"], "2026-09-06 15:00:00")
        self.assertEqual(out["nested"]["identifyTime"], "2026-09-06 15:00:00")
        self.assertEqual(out["beamAssetsCode"], "TZ_254")
        self.assertEqual(payload["identifyTime"], "2026-07-13 00:00:01")
        self.assertEqual(identify_time_text("2026-07-13 00:00:01:798"), "2026-07-13 00:00:01")

    def test_explicit_sport_state_is_used_in_payload(self):
        trolley = SimpleNamespace(tz="TZ_254", reader="HN-2")
        loc = SimpleNamespace(area_code="QY_178", line_code="ZCX_133", proc_code="GX_0113")
        payload = build_customer_payload(_project(), trolley, loc, datetime.now(), sport_state="静止")
        self.assertEqual(payload["sportState"], "静止")
        copied = customer.replace_sport_state(payload, "运动")
        self.assertEqual(copied["sportState"], "运动")
        self.assertEqual(payload["sportState"], "静止")

    def test_movement_status_uses_20_minute_window(self):
        fresh = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        stale = (datetime.now() - timedelta(minutes=21)).strftime("%Y-%m-%d %H:%M:%S")
        self.assertEqual(movement_status(fresh), "运动")
        self.assertEqual(movement_status(stale), "静止")

    def test_template_render_matches_legacy(self):
        template = {"outer": ["${beamAssetsCode}", "prefix-${areaCode}"], "fixed": 1, "sportState": "${sportState}"}
        trolley = SimpleNamespace(tz="TZ_254", reader="HN-2")
        loc = SimpleNamespace(area_code="QY_178", line_code="ZCX_133", proc_code="GX_0113")
        payload = build_customer_payload(
            _project(tpl_json=json.dumps(template)),
            trolley,
            loc,
            "2026-07-13 00:00:01",
        )
        self.assertEqual(payload["outer"], ["TZ_254", "prefix-QY_178"])
        self.assertEqual(payload["fixed"], 1)
        self.assertIn(payload["sportState"], ("运动", "静止"))

    def test_default_legacy_payload(self):
        trolley = SimpleNamespace(tz="TZ_254", reader="HN-2")
        loc = SimpleNamespace(area_code="QY_178", line_code="ZCX_133", proc_code="GX_0113")
        when = datetime.now()
        payload = build_customer_payload(_project(tpl_json=""), trolley, loc, when)
        self.assertEqual(payload["beamAssetsCode"], "TZ_254")
        self.assertEqual(payload["areaCode"], "QY_178")
        self.assertEqual(payload["sportState"], "运动")
        self.assertEqual(payload["dataSource"], 1)
        self.assertEqual(payload["dataIndex"], 0)
        self.assertEqual(payload["isAutoImported"], True)
        self.assertEqual(payload["serverUrl"], "http://push.example/data")
        self.assertEqual(payload["projectId"], "HL项目")
        self.assertNotIn("deviceCode", payload)
        self.assertNotIn("projectCode", payload)
        self.assertIn("procedureCode", payload)

    def test_hardcoded_false_is_forced_true(self):
        trolley = SimpleNamespace(tz="TZ_254", reader="HN-2")
        loc = SimpleNamespace(area_code="QY_178", line_code="ZCX_133", proc_code="GX_0113")
        payload = build_customer_payload(
            _project(tpl_json='{"isAutoImported": false, "beamAssetsCode": "${beamAssetsCode}"}'),
            trolley,
            loc,
            datetime.now(),
        )
        self.assertEqual(payload["beamAssetsCode"], "TZ_254")
        self.assertTrue(payload["isAutoImported"])

    def test_token_is_cached(self):
        response = Mock()
        response.is_success = True
        response.json.return_value = {"code": 200, "msg": "token-value", "expiresIn": 3600}
        with patch.object(customer, "http_post", return_value=response) as post:
            first, err1 = get_customer_token(_project())
            second, err2 = get_customer_token(_project())
        self.assertEqual(err1, "")
        self.assertEqual(err2, "")
        self.assertEqual(first, second)
        self.assertEqual(post.call_count, 1)
        post.assert_called_with(
            "http://token.example/token",
            json={"appId": "app", "appSecret": "secret"},
            timeout=5.0,
        )

    def test_push_sends_bearer_and_requires_code_200(self):
        TOKEN_CACHE["CSCJ"] = ("token-value", time.time() + 3600)
        push_resp = Mock()
        push_resp.is_success = True
        push_resp.status_code = 200
        push_resp.json.return_value = {"code": 200, "msg": "ok"}
        with patch.object(customer, "http_post", return_value=push_resp) as post:
            ok, result = post_customer(_project(), {"beamAssetsCode": "TZ_254"})
        self.assertTrue(ok)
        self.assertEqual(result["code"], 200)
        self.assertEqual(result["msg"], "ok")
        headers = post.call_args.kwargs["headers"]
        self.assertEqual(headers["Authorization"], "Bearer token-value")
        self.assertEqual(post.call_args.kwargs["json"]["beamAssetsCode"], "TZ_254")
        self.assertTrue(post.call_args.kwargs["json"]["isAutoImported"])

    def test_push_returns_customer_error_body(self):
        TOKEN_CACHE["CSCJ"] = ("token-value", time.time() + 3600)
        push_resp = Mock()
        push_resp.is_success = True
        push_resp.status_code = 200
        push_resp.json.return_value = {"code": 500, "msg": "梁号不存在"}
        with patch.object(customer, "http_post", return_value=push_resp):
            ok, result = post_customer(_project(retry=1), {"beamAssetsCode": "TZ_254"})
        self.assertFalse(ok)
        self.assertEqual(result["code"], 500)
        self.assertEqual(result["msg"], "梁号不存在")


def _record(**kwargs):
    defaults = dict(
        test=True,
        source="auto",
        trolley_tz="TZ_254",
        proc_name="蒸汽养护",
        area_code="QY_178",
        kind="实时上报",
        payload={"beamAssetsCode": "TZ_254"},
        status="pending",
    )
    defaults.update(kwargs)
    return SimpleNamespace(**defaults)


class DeliverPushTests(unittest.TestCase):
    def test_test_record_is_sent_when_auto_push_enabled(self):
        from app.engine import runtime

        rec = _record(test=True, source="auto")
        project = _project(id=1, push_enabled=True)
        with patch.object(runtime, "post_customer", return_value=(True, {"code": 200, "msg": "ok"})) as post:
            with patch.object(runtime, "write_log"):
                ok, result = runtime.deliver(Mock(), project, rec, force=False)
        self.assertTrue(ok)
        self.assertEqual(rec.status, "success")
        self.assertEqual(result["msg"], "ok")
        post.assert_called_once()

    def test_forced_push_sends_test_record(self):
        from app.engine import runtime

        rec = _record(test=True, source="manual", kind="手动推送")
        project = _project(id=1, push_enabled=False)
        with patch.object(runtime, "post_customer", return_value=(True, {"code": 200, "msg": "ok"})) as post:
            with patch.object(runtime, "write_log"):
                ok, result = runtime.deliver(Mock(), project, rec, force=True)
        self.assertTrue(ok)
        self.assertEqual(result["msg"], "ok")
        post.assert_called_once()

    def test_test_record_stays_local_when_push_stopped(self):
        from app.engine import runtime

        rec = _record(test=True, source="auto")
        project = _project(id=1, push_enabled=False)
        with patch.object(runtime, "post_customer") as post:
            with patch.object(runtime, "write_log"):
                ok, result = runtime.deliver(Mock(), project, rec, force=False)
        self.assertFalse(ok)
        self.assertEqual(rec.status, "pending")
        self.assertIn("自动推送已停止", result["msg"])
        post.assert_not_called()

    def test_prod_auto_stays_pending_when_push_stopped(self):
        from app.engine import runtime

        rec = _record(test=False, source="auto")
        project = _project(id=1, push_enabled=False)
        with patch.object(runtime, "post_customer") as post:
            with patch.object(runtime, "write_log"):
                ok, result = runtime.deliver(Mock(), project, rec, force=False)
        self.assertFalse(ok)
        self.assertEqual(rec.status, "pending")
        self.assertIn("自动推送已停止", result["msg"])
        post.assert_not_called()

    def test_keep_sec_is_10_minutes_when_test_on(self):
        from app.engine import runtime

        fast = SimpleNamespace(test_on=True, test_fast=True, test_adv_mode="fast", keep_sec=3)
        real = SimpleNamespace(test_on=True, test_fast=False, test_adv_mode="real", keep_sec=60)
        hour = SimpleNamespace(test_on=True, test_fast=False, test_adv_mode="hour", keep_sec=60)
        prod = SimpleNamespace(test_on=False, test_fast=False, test_adv_mode="fast", keep_sec=600)
        self.assertEqual(runtime.keep_sec(fast), 600)
        self.assertEqual(runtime.keep_sec(real), 600)
        self.assertEqual(runtime.keep_sec(hour), 600)
        self.assertEqual(runtime.keep_sec(prod), 600)
        self.assertEqual(runtime.keep_label(fast), "10 分钟")
        self.assertEqual(runtime.adv_sec(fast), 6)
        self.assertEqual(runtime.adv_sec(real), 120)
        self.assertEqual(runtime.adv_sec(hour), 3600)
        self.assertEqual(runtime.adv_label(hour), "1 小时")
        self.assertEqual(runtime.normalize_test_adv_mode("hour"), "hour")
        self.assertEqual(runtime.normalize_test_adv_mode(None, True), "fast")
        self.assertEqual(runtime.normalize_test_adv_mode(None, False), "real")

    def test_deferred_deliver_queues_without_http(self):
        from app.engine import runtime

        rec = _record(id=88, test=True, source="auto")
        project = _project(id=1, push_enabled=True)
        runtime.PENDING_OUTBOUND.clear()
        with runtime.defer_outbound():
            with patch.object(runtime, "post_customer") as post:
                with patch.object(runtime, "write_log"):
                    ok, result = runtime.deliver(Mock(), project, rec, force=False)
        self.assertFalse(ok)
        self.assertEqual(rec.status, "pending")
        self.assertEqual(runtime.take_outbound(), [88])
        self.assertIn("排队", result["msg"])
        post.assert_not_called()


class MergeRowsTests(unittest.TestCase):
    def test_merge_only_consecutive_same_position(self):
        from app.engine import runtime

        def row(rid, tz, line, proc, area):
            return SimpleNamespace(
                id=rid,
                trolley_tz=tz,
                line_code=line,
                proc_code=proc,
                area_code=area,
            )

        # 时间倒序：同位置连续三段应压成一条；中间换位置后再回到原位置应保留
        rows = [
            row(5, "TZ_1", "L1", "P1", "A1"),
            row(4, "TZ_1", "L1", "P1", "A1"),
            row(3, "TZ_1", "L1", "P1", "A1"),
            row(2, "TZ_1", "L1", "P2", "A2"),
            row(1, "TZ_1", "L1", "P1", "A1"),
        ]
        merged = runtime.merge_rows(rows)
        self.assertEqual([r.id for r in merged], [5, 2, 1])


class TestProcRotation(unittest.TestCase):
    def test_next_proc_uses_name_when_code_repeats(self):
        from app.engine import runtime

        pour = SimpleNamespace(code="GX_0", name="浇筑", areas=[])
        steam = SimpleNamespace(code="GX_1", name="蒸汽养护", areas=[])
        natural = SimpleNamespace(code="GX_1", name="自然养护", areas=[])
        pull = SimpleNamespace(code="GX_2", name="张拉", areas=[])
        line = SimpleNamespace(procedures=[pour, steam, natural, pull])
        self.assertEqual(runtime.next_proc(line, "GX_1", "蒸汽养护").name, "自然养护")
        self.assertEqual(runtime.next_proc(line, "GX_1", "自然养护").name, "张拉")
        self.assertEqual(runtime.next_proc(line, "GX_2", "张拉").name, "浇筑")

    def test_unassigned_stays_on_target_proc_even_if_later_has_free(self):
        """未分配不得跳到后续空闲工序，必须按序进入目标工序（可挤占）。"""
        from app.engine import runtime

        pour = SimpleNamespace(code="GX_A", name="浇筑", areas=[SimpleNamespace(code="A1")])
        steam = SimpleNamespace(
            code="GX_B",
            name="蒸汽养护",
            areas=[SimpleNamespace(code="B1"), SimpleNamespace(code="B2"), SimpleNamespace(code="B3")],
        )
        line = SimpleNamespace(procedures=[pour, steam])
        victim = (object(), object())

        def fake_pick(_db, _project, _line, proc, _except_tz):
            if proc.name == "浇筑":
                return proc.areas[0], victim
            return proc.areas[0], None

        with patch.object(runtime, "pick_area", side_effect=fake_pick):
            proc, area, evict = runtime.pick_free_on_line(Mock(), SimpleNamespace(), line, "TZ_1", start_proc=pour)
        self.assertEqual(proc.name, "浇筑")
        self.assertEqual(area.code, "A1")
        self.assertIs(evict, victim)

    def test_unassigned_last_proc_does_not_skip_to_earlier_or_later(self):
        """目标为末工序时，即使前序有空位也必须进入末工序。"""
        from app.engine import runtime

        bind = SimpleNamespace(code="GX_1", name="绑扎", areas=[SimpleNamespace(code="A1")])
        pour = SimpleNamespace(
            code="GX_2",
            name="浇筑",
            areas=[SimpleNamespace(code="B1"), SimpleNamespace(code="B2"), SimpleNamespace(code="B3")],
        )
        pull = SimpleNamespace(code="GX_3", name="张拉", areas=[SimpleNamespace(code="C1")])
        grout = SimpleNamespace(code="GX_4", name="压浆", areas=[SimpleNamespace(code="D1")])
        line = SimpleNamespace(procedures=[bind, pour, pull, grout])
        victim = (object(), object())

        def fake_pick(_db, _project, _line, proc, _except_tz):
            if proc.name == "压浆":
                return proc.areas[0], victim
            return proc.areas[0], None

        with patch.object(runtime, "pick_area", side_effect=fake_pick):
            proc, area, evict = runtime.pick_free_on_line(Mock(), SimpleNamespace(), line, "TZ_1", start_proc=grout)
        self.assertEqual(proc.name, "压浆")
        self.assertEqual(area.code, "D1")
        self.assertIs(evict, victim)


class TestSeqGuard(unittest.TestCase):
    def _line(self):
        procs = [
            SimpleNamespace(code="P1", name="一", areas=[]),
            SimpleNamespace(code="P2", name="二", areas=[]),
            SimpleNamespace(code="P3", name="三", areas=[]),
            SimpleNamespace(code="P4", name="四", areas=[]),
        ]
        return SimpleNamespace(code="L1", name="线1", procedures=procs), procs

    def test_guard_turns_on_at_second_and_off_at_last(self):
        from app.engine import runtime

        line, procs = self._line()
        loc = SimpleNamespace(seq_guard=False)
        runtime.update_seq_guard(loc, line, procs[0])
        self.assertFalse(loc.seq_guard)
        runtime.update_seq_guard(loc, line, procs[1])
        self.assertTrue(loc.seq_guard)
        runtime.update_seq_guard(loc, line, procs[2])
        self.assertTrue(loc.seq_guard)
        runtime.update_seq_guard(loc, line, procs[3])
        self.assertFalse(loc.seq_guard)

    def test_blocks_history_and_cross_line_when_guard_on(self):
        from app.engine import runtime

        line, procs = self._line()
        project = SimpleNamespace(lines=[line])
        loc = SimpleNamespace(
            seq_guard=True,
            unassigned=False,
            line_code="L1",
            proc_code="P3",
            proc_name="三",
        )
        blocked, _ = runtime.seq_guard_blocks(project, loc, "L1", "P1", "一")
        self.assertTrue(blocked)
        blocked, _ = runtime.seq_guard_blocks(project, loc, "L2", "P4", "四")
        self.assertTrue(blocked)
        blocked, _ = runtime.seq_guard_blocks(project, loc, "L1", "P3", "三")
        self.assertFalse(blocked)
        blocked, _ = runtime.seq_guard_blocks(project, loc, "L1", "P4", "四")
        self.assertFalse(blocked)

    def test_no_block_when_guard_off(self):
        from app.engine import runtime

        line, _ = self._line()
        project = SimpleNamespace(lines=[line])
        loc = SimpleNamespace(
            seq_guard=False,
            unassigned=False,
            line_code="L1",
            proc_code="P1",
            proc_name="一",
        )
        blocked, _ = runtime.seq_guard_blocks(project, loc, "L2", "PX", "x")
        self.assertFalse(blocked)

    def _fill_areas(self, procs, n=1):
        for i, p in enumerate(procs):
            p.areas = [
                SimpleNamespace(code=f"A{i + 1}{j + 1}", name=f"{p.name}{j + 1}", reissue_count=0)
                for j in range(n)
            ]

    def _project(self, after=10, before=10):
        return SimpleNamespace(
            id=1, resend_max=10, reissue_after_sec=after, reissue_before_sec=before, push_enabled=False, test_made=0
        )

    def test_plan_reissue_times_example_two_minutes(self):
        from app.engine import runtime

        t0 = datetime(2026, 1, 1, 10, 6, 20, tzinfo=timezone.utc)
        t1 = datetime(2026, 1, 1, 10, 8, 20, tzinfo=timezone.utc)
        times, mode = runtime.plan_reissue_times(t0, t1, 8)
        self.assertEqual(mode, "offset")
        expected = [
            datetime(2026, 1, 1, 10, 6, 30, tzinfo=timezone.utc),
            datetime(2026, 1, 1, 10, 6, 44, tzinfo=timezone.utc),
            datetime(2026, 1, 1, 10, 6, 59, tzinfo=timezone.utc),
            datetime(2026, 1, 1, 10, 7, 13, tzinfo=timezone.utc),
            datetime(2026, 1, 1, 10, 7, 27, tzinfo=timezone.utc),
            datetime(2026, 1, 1, 10, 7, 41, tzinfo=timezone.utc),
            datetime(2026, 1, 1, 10, 7, 56, tzinfo=timezone.utc),
            datetime(2026, 1, 1, 10, 8, 10, tzinfo=timezone.utc),
        ]
        self.assertEqual(times, expected)

    def test_plan_reissue_times_example_one_minute(self):
        from app.engine import runtime

        t0 = datetime(2026, 1, 1, 10, 6, 20, tzinfo=timezone.utc)
        t1 = datetime(2026, 1, 1, 10, 7, 20, tzinfo=timezone.utc)
        times, mode = runtime.plan_reissue_times(t0, t1, 8)
        self.assertEqual(mode, "offset")
        expected = [
            datetime(2026, 1, 1, 10, 6, 30, tzinfo=timezone.utc),
            datetime(2026, 1, 1, 10, 6, 36, tzinfo=timezone.utc),
            datetime(2026, 1, 1, 10, 6, 41, tzinfo=timezone.utc),
            datetime(2026, 1, 1, 10, 6, 47, tzinfo=timezone.utc),
            datetime(2026, 1, 1, 10, 6, 53, tzinfo=timezone.utc),
            datetime(2026, 1, 1, 10, 6, 59, tzinfo=timezone.utc),
            datetime(2026, 1, 1, 10, 7, 4, tzinfo=timezone.utc),
            datetime(2026, 1, 1, 10, 7, 10, tzinfo=timezone.utc),
        ]
        self.assertEqual(times, expected)

    def test_plan_reissue_times_even_when_gap_le_20(self):
        from app.engine import runtime

        t0 = datetime(2026, 1, 1, 10, 0, 0, tzinfo=timezone.utc)
        t1 = datetime(2026, 1, 1, 10, 0, 20, tzinfo=timezone.utc)
        times, mode = runtime.plan_reissue_times(t0, t1, 2)
        self.assertEqual(mode, "even")
        self.assertEqual(times[0], datetime(2026, 1, 1, 10, 0, 7, tzinfo=timezone.utc))
        self.assertEqual(times[1], datetime(2026, 1, 1, 10, 0, 13, tzinfo=timezone.utc))

    def test_reissue_missing_before_second_proc(self):
        from app.engine import runtime

        line, procs = self._line()
        self._fill_areas(procs)
        project = self._project()
        trolley = SimpleNamespace(tz="TZ_1", name="t")
        cycle_start = datetime(2026, 5, 1, 8, 0, 0, tzinfo=timezone.utc)
        when = datetime(2026, 5, 1, 9, 0, 0, tzinfo=timezone.utc)
        loc = SimpleNamespace(
            seq_visited=[],
            seq_reissue={},
            reissue=0,
            cycle_started_at=cycle_start,
            unassigned=True,
            proc_code="",
            proc_name="",
            area_code="",
            identify_time=None,
        )
        pushes = []
        db = Mock()
        db.scalar.return_value = None

        def fake_push(db, project, trolley, loc_like, kind, source, test, sport_state, identify_time, *args, **kwargs):
            pushes.append((kind, loc_like.proc_code, loc_like.area_code, identify_time))
            return SimpleNamespace(id=1)

        with patch.object(runtime, "create_push", side_effect=fake_push), patch.object(
            runtime, "write_log"
        ), patch.object(runtime, "touch_area_seen"):
            done = runtime.reissue_missing_procs(
                db, project, trolley, loc, line, procs[1], procs[1].areas[0], when, restarted=True
            )
        self.assertEqual(done, ["P1|一|A11"])
        self.assertEqual(loc.seq_reissue["P1|一"], 1)
        self.assertEqual(procs[0].areas[0].reissue_count, 1)
        self.assertEqual(len(pushes), 2)
        self.assertEqual(pushes[0][0], "连续补发")
        self.assertEqual(pushes[0][3], cycle_start + timedelta(seconds=10))
        self.assertEqual(pushes[1][3], when - timedelta(seconds=10))

    def test_reissue_skips_area_within_adjacent_procs(self):
        """蒸养1 → 张拉2：工序相邻，仍补蒸养2 和张拉1。"""
        from app.engine import runtime

        line, procs = self._line()
        self._fill_areas(procs, n=2)
        project = self._project()
        trolley = SimpleNamespace(tz="TZ_1", name="t")
        t0 = datetime(2026, 1, 1, 10, 6, 20, tzinfo=timezone.utc)
        t1 = datetime(2026, 1, 1, 10, 8, 20, tzinfo=timezone.utc)
        loc = SimpleNamespace(
            seq_visited=["P2|二"],
            seq_reissue={},
            reissue=0,
            cycle_started_at=t0,
            unassigned=False,
            proc_code="P2",
            proc_name="二",
            area_code="A21",
            identify_time=t0,
        )
        pushes = []
        db = Mock()

        def fake_push(db, project, trolley, loc_like, kind, source, test, sport_state, identify_time, *args, **kwargs):
            pushes.append((loc_like.proc_code, loc_like.area_code, identify_time))
            return SimpleNamespace(id=1)

        with patch.object(runtime, "create_push", side_effect=fake_push), patch.object(
            runtime, "write_log"
        ), patch.object(runtime, "touch_area_seen"):
            done = runtime.reissue_missing_procs(
                db, project, trolley, loc, line, procs[2], procs[2].areas[1], t1
            )
        self.assertEqual(done, ["P2|二|A22", "P3|三|A31"])
        self.assertEqual(len(pushes), 4)
        self.assertEqual([p[:2] for p in pushes], [("P2", "A22"), ("P2", "A22"), ("P3", "A31"), ("P3", "A31")])
        self.assertEqual(pushes[0][2], t0 + timedelta(seconds=10))
        self.assertEqual(pushes[-1][2], t1 - timedelta(seconds=10))

    def test_reissue_each_skipped_area_twice_for_two_procs(self):
        """缺 2 道、每道 2 区：补 8 条，顺序工序→区域→第1/2条。"""
        from app.engine import runtime

        line, procs = self._line()
        self._fill_areas(procs, n=2)
        project = self._project()
        trolley = SimpleNamespace(tz="TZ_1", name="t")
        t0 = datetime(2026, 1, 1, 10, 6, 20, tzinfo=timezone.utc)
        t1 = datetime(2026, 1, 1, 10, 8, 20, tzinfo=timezone.utc)
        loc = SimpleNamespace(
            seq_visited=["P1|一"],
            seq_reissue={},
            reissue=0,
            cycle_started_at=t0,
            unassigned=False,
            proc_code="P1",
            proc_name="一",
            area_code="A12",
            identify_time=t0,
        )
        pushes = []
        db = Mock()

        def fake_push(db, project, trolley, loc_like, kind, source, test, sport_state, identify_time, *args, **kwargs):
            pushes.append((loc_like.proc_code, loc_like.area_code, identify_time))
            return SimpleNamespace(id=1)

        with patch.object(runtime, "create_push", side_effect=fake_push), patch.object(
            runtime, "write_log"
        ), patch.object(runtime, "touch_area_seen"):
            done = runtime.reissue_missing_procs(
                db, project, trolley, loc, line, procs[3], procs[3].areas[0], t1
            )
        self.assertEqual(
            done, ["P2|二|A21", "P2|二|A22", "P3|三|A31", "P3|三|A32"]
        )
        self.assertEqual(len(pushes), 8)
        times, _mode = runtime.plan_reissue_times(t0, t1, 8)
        self.assertEqual([p[2] for p in pushes], times)

    def test_reissue_skips_when_three_missing(self):
        from app.engine import runtime

        line, procs = self._line()
        self._fill_areas(procs)
        project = self._project()
        trolley = SimpleNamespace(tz="TZ_1", name="t")
        loc = SimpleNamespace(
            seq_visited=[],
            seq_reissue={},
            reissue=0,
            cycle_started_at=datetime.now(timezone.utc),
            unassigned=True,
            proc_code="",
            proc_name="",
            area_code="",
            identify_time=None,
        )
        db = Mock()
        db.scalar.return_value = None
        with patch.object(runtime, "create_push") as push, patch.object(runtime, "write_log"), patch.object(
            runtime, "touch_area_seen"
        ):
            done = runtime.reissue_missing_procs(
                db, project, trolley, loc, line, procs[3], procs[3].areas[0], datetime.now(timezone.utc), restarted=True
            )
        self.assertEqual(done, [])
        push.assert_not_called()

    def test_reissue_first_time_is_last_push_plus_after_sec(self):
        """从后道拖回第 2 道时，补发第 1 道第一条 = 上一手实际 + after_sec。"""
        from app.engine import runtime

        line, procs = self._line()
        self._fill_areas(procs)
        project = self._project()
        trolley = SimpleNamespace(tz="TZ_1", name="t")
        prev_manual = datetime(2026, 12, 15, 12, 58, 6, tzinfo=timezone.utc)
        when = datetime(2026, 12, 15, 12, 58, 31, tzinfo=timezone.utc)
        loc = SimpleNamespace(
            seq_visited=[],
            seq_reissue={},
            reissue=0,
            cycle_started_at=when,
            unassigned=False,
            proc_code="P4",
            proc_name="四",
            area_code="A41",
            identify_time=prev_manual,
        )
        pushes = []
        db = Mock()
        db.scalar.return_value = None

        def fake_push(db, project, trolley, loc_like, kind, source, test, sport_state, identify_time, *args, **kwargs):
            pushes.append(identify_time)
            return SimpleNamespace(id=1)

        with patch.object(runtime, "create_push", side_effect=fake_push), patch.object(
            runtime, "write_log"
        ), patch.object(runtime, "touch_area_seen"):
            done = runtime.reissue_missing_procs(
                db, project, trolley, loc, line, procs[1], procs[1].areas[0], when, restarted=True
            )
        self.assertEqual(done, ["P1|一|A11"])
        self.assertEqual(pushes[0], prev_manual + timedelta(seconds=10))
        self.assertEqual(pushes[1], when - timedelta(seconds=10))

    def test_already_reissued_proc_not_filled_again_when_advancing(self):
        """拖到第 2 道补过第 1 道后，再进第 3 道不应把第 1 道再补一遍。"""
        from app.engine import runtime

        line, procs = self._line()
        self._fill_areas(procs)
        project = self._project()
        trolley = SimpleNamespace(tz="TZ_1", name="t")
        when = datetime(2026, 12, 15, 12, 49, 50, tzinfo=timezone.utc)
        loc = SimpleNamespace(
            seq_visited=["P2|二"],
            seq_reissue={"P1|一": 1},
            reissue=1,
            cycle_started_at=datetime(2026, 12, 15, 12, 49, 22, tzinfo=timezone.utc),
            unassigned=False,
            proc_code="P2",
            proc_name="二",
            area_code="A21",
            identify_time=when - timedelta(seconds=28),
        )
        db = Mock()
        db.scalar.return_value = None
        with patch.object(runtime, "create_push") as push, patch.object(runtime, "write_log"), patch.object(
            runtime, "touch_area_seen"
        ):
            done = runtime.reissue_missing_procs(
                db, project, trolley, loc, line, procs[2], procs[2].areas[0], when
            )
        self.assertEqual(done, [])
        push.assert_not_called()
        self.assertEqual(loc.seq_reissue.get("P1|一"), 1)

    def test_new_production_starts_when_process_goes_backward(self):
        from app.engine import runtime

        line, _procs = self._line()
        mid = SimpleNamespace(unassigned=False, line_code="L1", proc_code="P3", proc_name="三", cycle_started_at=datetime.now(timezone.utc))
        self.assertFalse(runtime.production_restart(mid, line, "L1", "P4", "四"))
        self.assertTrue(runtime.production_restart(mid, line, "L1", "P1", "一"))
        self.assertTrue(runtime.production_restart(mid, line, "L2", "P1", "一"))
        idle = SimpleNamespace(unassigned=True, line_code="L1", proc_code="P4", proc_name="四")
        self.assertTrue(runtime.production_restart(idle, line, "L1", "P2", "二"))

    def test_real_visit_clears_reissue(self):
        from app.engine import runtime

        line, procs = self._line()
        procs[0].areas = [SimpleNamespace(code="A1", reissue_count=3)]
        loc = SimpleNamespace(seq_visited=[], seq_reissue={"P1|一": 3}, reissue=3)
        runtime.mark_real_proc_visit(loc, procs[0])
        self.assertIn("P1|一", loc.seq_visited)
        self.assertNotIn("P1|一", loc.seq_reissue)
        self.assertEqual(loc.reissue, 0)
        self.assertEqual(procs[0].areas[0].reissue_count, 0)


if __name__ == "__main__":
    unittest.main()
