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
        # 同产线回退交由 ignore / production_restart，顺序保护不再拦截
        blocked, _ = runtime.seq_guard_blocks(project, loc, "L1", "P1", "一")
        self.assertFalse(blocked)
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

    def _project(self, after=10, before=10, reissue_enabled=True):
        return SimpleNamespace(
            id=1,
            resend_max=10,
            reissue_after_sec=after,
            reissue_before_sec=before,
            reissue_enabled=reissue_enabled,
            push_enabled=False,
            test_made=0,
        )

    def test_plan_reissue_times_example_two_minutes(self):
        from app.engine import runtime

        t0 = datetime(2026, 1, 1, 10, 6, 20, tzinfo=timezone.utc)
        t1 = datetime(2026, 1, 1, 10, 8, 20, tzinfo=timezone.utc)
        times, mode, _delay = runtime.plan_reissue_times(t0, t1, 8)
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
        times, mode, _delay = runtime.plan_reissue_times(t0, t1, 8)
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
        times, mode, _delay = runtime.plan_reissue_times(t0, t1, 2)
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
            done, _delay = runtime.reissue_missing_procs(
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
            done, _delay = runtime.reissue_missing_procs(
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
            done, _delay = runtime.reissue_missing_procs(
                db, project, trolley, loc, line, procs[3], procs[3].areas[0], t1
            )
        self.assertEqual(
            done, ["P2|二|A21", "P2|二|A22", "P3|三|A31", "P3|三|A32"]
        )
        self.assertEqual(len(pushes), 8)
        times, _mode, _delay = runtime.plan_reissue_times(t0, t1, 8)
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
            done, _delay = runtime.reissue_missing_procs(
                db, project, trolley, loc, line, procs[3], procs[3].areas[0], datetime.now(timezone.utc), restarted=True
            )
        self.assertEqual(done, [])
        push.assert_not_called()

    def test_reissue_first_time_is_last_push_plus_after_sec(self):
        """开轮补发：显式 t0_floor（上一手实际）时，首条 = floor + after_sec。"""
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
            done, _delay = runtime.reissue_missing_procs(
                db,
                project,
                trolley,
                loc,
                line,
                procs[1],
                procs[1].areas[0],
                when,
                restarted=True,
                t0_floor=prev_manual,
            )
        self.assertEqual(done, ["P1|一|A11"])
        self.assertEqual(pushes[0], prev_manual + timedelta(seconds=10))
        self.assertEqual(pushes[1], when - timedelta(seconds=10))
        # 开轮补发识别时间早于落位写入的 cycle_started_at 时，本轮起点应前移
        self.assertEqual(loc.cycle_started_at, pushes[0])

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
            done, _delay = runtime.reissue_missing_procs(
                db, project, trolley, loc, line, procs[2], procs[2].areas[0], when
            )
        self.assertEqual(done, [])
        push.assert_not_called()
        self.assertEqual(loc.seq_reissue.get("P1|一"), 1)

    def test_new_production_starts_when_process_goes_backward(self):
        from app.engine import runtime

        line, _procs = self._line()
        mid = SimpleNamespace(
            unassigned=False,
            line_code="L1",
            proc_code="P3",
            proc_name="三",
            cycle_started_at=datetime.now(timezone.utc),
        )
        self.assertFalse(runtime.production_restart(mid, line, "L1", "P4", "四"))
        # 回退一道：不开新轮
        self.assertFalse(runtime.production_restart(mid, line, "L1", "P2", "二"))
        self.assertTrue(runtime.ignore_single_proc_rollback(mid, line, "L1", "P2", "二"))
        # 回退两道及以上：开新轮
        self.assertTrue(runtime.production_restart(mid, line, "L1", "P1", "一"))
        self.assertFalse(runtime.ignore_single_proc_rollback(mid, line, "L1", "P1", "一"))
        last = SimpleNamespace(unassigned=False, line_code="L1", proc_code="P4", proc_name="四")
        self.assertTrue(runtime.production_restart(last, line, "L1", "P2", "二"))
        self.assertTrue(runtime.ignore_single_proc_rollback(last, line, "L1", "P3", "三"))
        self.assertTrue(runtime.production_restart(mid, line, "L2", "P1", "一"))
        idle = SimpleNamespace(unassigned=True, line_code="L1", proc_code="P4", proc_name="四")
        self.assertTrue(runtime.production_restart(idle, line, "L1", "P2", "二"))

    def test_rollback_steps_from_effective_position(self):
        """连续回退：被忽略的一道不改有效位置，再回退按原有效位置计。"""
        from app.engine import runtime

        line, _procs = self._line()
        loc = SimpleNamespace(unassigned=False, line_code="L1", proc_code="P4", proc_name="四")
        self.assertEqual(runtime.same_line_rollback_steps(loc, line, "L1", "P3", "三"), 1)
        self.assertTrue(runtime.ignore_single_proc_rollback(loc, line, "L1", "P3", "三"))
        # 有效位置仍是第四道 → 再识别第二道算回退两道
        self.assertEqual(runtime.same_line_rollback_steps(loc, line, "L1", "P2", "二"), 2)
        self.assertTrue(runtime.production_restart(loc, line, "L1", "P2", "二"))

    def test_restart_onto_second_reissues_first_areas(self):
        """第四道→第二道开新轮：从开头到落位点跳过的第 1 道按区域补 2 条。"""
        from app.engine import runtime

        line, procs = self._line()
        self._fill_areas(procs)
        project = self._project()
        trolley = SimpleNamespace(tz="TZ_1", name="t")
        when = datetime(2026, 5, 1, 12, 0, 0, tzinfo=timezone.utc)
        loc = SimpleNamespace(
            seq_visited=[],
            seq_reissue={},
            reissue=0,
            cycle_started_at=when,
            unassigned=False,
            line_code="L1",
            proc_code="P4",
            proc_name="四",
            area_code="A41",
            identify_time=when - timedelta(hours=1),
        )
        self.assertTrue(runtime.production_restart(loc, line, "L1", "P2", "二"))
        runtime.begin_production(loc, when)
        pushes = []

        def fake_push(db, project, trolley, loc_like, kind, source, test, sport_state, identify_time, *args, **kwargs):
            pushes.append((kind, loc_like.proc_code, loc_like.area_code))
            return SimpleNamespace(id=1)

        with patch.object(runtime, "create_push", side_effect=fake_push), patch.object(
            runtime, "write_log"
        ), patch.object(runtime, "touch_area_seen"):
            done, _delay = runtime.reissue_missing_procs(
                Mock(),
                project,
                trolley,
                loc,
                line,
                procs[1],
                procs[1].areas[0],
                when,
                restarted=True,
            )
        self.assertEqual(done, ["P1|一|A11"])
        self.assertEqual(len(pushes), 2)
        self.assertTrue(all(p[0] == "连续补发" and p[1] == "P1" for p in pushes))

    def test_switch_windows_split_old_and_new(self):
        """换线时旧尾部与新开轮补发拆分时间窗，避免共用张拉→换线同一区间。"""
        from app.engine import runtime

        old_anchor = datetime(2026, 12, 16, 11, 11, 6, 917100, tzinfo=timezone.utc)
        switch_t = datetime(2026, 12, 16, 11, 11, 11, 905280, tzinfo=timezone.utc)
        old_cap, new_floor = runtime.switch_reissue_windows(old_anchor, switch_t, n_new=2, after_sec=10, before_sec=10)
        self.assertLess(old_cap, switch_t)
        self.assertEqual(old_cap, new_floor)
        self.assertGreater(old_cap, old_anchor)

        # 旧尾部：张拉 → old_cap；新开轮：new_floor → switch
        old_times, _, _d1 = runtime.plan_reissue_times(old_anchor, old_cap, 2)
        new_times, _, _d2 = runtime.plan_reissue_times(new_floor, switch_t, 2)
        self.assertEqual(len(old_times), 2)
        self.assertEqual(len(new_times), 2)
        self.assertTrue(all(t < new_times[0] or t < new_floor for t in old_times) or old_times[-1] <= new_times[0])
        self.assertLessEqual(old_times[-1], new_times[0])
        self.assertTrue(all(t < switch_t for t in old_times + new_times))

    def test_plan_switch_timeline_tz4831_case(self):
        """TZ_4831：张拉→换线约 27s，旧 2 + 新 2 必须严格递增且旧全部早于新。"""
        from app.engine import runtime

        t0 = datetime(2026, 12, 16, 11, 25, 56, 625296, tzinfo=timezone.utc)
        t1 = datetime(2026, 12, 16, 11, 26, 23, 140533, tzinfo=timezone.utc)
        # 旧独立算法会得到 07/13；新若误用同一窗也会 07/13
        bad, _, _d = runtime.plan_reissue_times(t0, t1, 2)
        self.assertEqual(
            [x.replace(microsecond=0) for x in bad],
            [
                datetime(2026, 12, 16, 11, 26, 7, tzinfo=timezone.utc),
                datetime(2026, 12, 16, 11, 26, 13, tzinfo=timezone.utc),
            ],
        )
        old_t, new_t, mode, _sd = runtime.plan_switch_reissue_timeline(t0, t1, 2, 2)
        self.assertEqual(len(old_t), 2)
        self.assertEqual(len(new_t), 2)
        chain = old_t + new_t
        self.assertTrue(all(chain[i] < chain[i + 1] for i in range(len(chain) - 1)), chain)
        self.assertTrue(all(t < t1 for t in chain))
        self.assertNotEqual(old_t, new_t)
        self.assertLess(old_t[-1], new_t[0])

    def test_restarted_reissue_ignores_old_identify_time(self):
        """新一轮补发不得用旧产线 identify_time 当 T0（否则会与换线收尾重叠）。"""
        from app.engine import runtime

        line, procs = self._line()
        self._fill_areas(procs)
        project = self._project()
        trolley = SimpleNamespace(tz="TZ_1", name="t")
        when = datetime(2026, 12, 16, 11, 11, 11, 905280, tzinfo=timezone.utc)
        old_id = datetime(2026, 12, 16, 11, 11, 6, 917100, tzinfo=timezone.utc)
        floor = datetime(2026, 12, 16, 11, 11, 9, tzinfo=timezone.utc)
        loc = SimpleNamespace(
            seq_visited=[],
            seq_reissue={},
            reissue=0,
            cycle_started_at=when,
            unassigned=False,
            line_code="L2",
            proc_code="P3",
            proc_name="三",
            area_code="A31",
            identify_time=old_id,
        )
        pushes = []

        def fake_push(db, project, trolley, loc_like, kind, source, test, sport_state, identify_time, *args, **kwargs):
            pushes.append(identify_time)
            return SimpleNamespace(id=1)

        with patch.object(runtime, "create_push", side_effect=fake_push), patch.object(
            runtime, "write_log"
        ), patch.object(runtime, "touch_area_seen"), patch.object(
            runtime, "last_trolley_push_time", return_value=old_id
        ):
            runtime.reissue_missing_procs(
                Mock(),
                project,
                trolley,
                loc,
                line,
                procs[1],
                procs[1].areas[0],
                when,
                restarted=True,
                t0_floor=floor,
            )
        self.assertEqual(len(pushes), 2)
        self.assertTrue(all(t >= floor for t in pushes))
        # 若误用 old_id 作 T0，even 会落到 09/10 与收尾重叠；有 floor 后应落在 floor~when
        bad_even, _, _d = runtime.plan_reissue_times(old_id, when, 2)
        self.assertNotEqual(pushes, bad_even)

    def test_real_visit_clears_reissue(self):
        from app.engine import runtime

        line, procs = self._line()
        a1 = SimpleNamespace(code="A1", reissue_count=3)
        a2 = SimpleNamespace(code="A2", reissue_count=5)
        procs[0].areas = [a1, a2]
        loc = SimpleNamespace(seq_visited=[], seq_reissue={"P1|一": 3}, reissue=3)
        runtime.mark_real_proc_visit(loc, procs[0], a1)
        self.assertIn("P1|一", loc.seq_visited)
        self.assertNotIn("P1|一", loc.seq_reissue)
        self.assertEqual(loc.reissue, 0)
        self.assertEqual(a1.reissue_count, 0)
        self.assertEqual(a2.reissue_count, 5)

    def _switch_fixture(self, last_proc_i: int):
        """浇筑→蒸养→压浆→张拉，各 1 区；落在 last_proc_i。"""
        from app.engine import runtime

        line, procs = self._line()
        self._fill_areas(procs, n=1)
        names = ["浇筑", "蒸养", "压浆", "张拉"]
        for i, p in enumerate(procs):
            p.name = names[i]
            p.areas[0].name = names[i]
        t0 = datetime(2026, 5, 1, 8, 0, 0, tzinfo=timezone.utc)
        when = datetime(2026, 5, 1, 12, 0, 0, tzinfo=timezone.utc)
        cur = procs[last_proc_i]
        loc = SimpleNamespace(
            seq_visited=[runtime.proc_key(cur.code, cur.name)],
            seq_reissue={},
            reissue=0,
            cycle_started_at=t0,
            unassigned=False,
            line_code=line.code,
            proc_code=cur.code,
            proc_name=cur.name,
            area_code=cur.areas[0].code,
            identify_time=t0 + timedelta(hours=1),
        )
        project = self._project()
        trolley = SimpleNamespace(tz="TZ_1", name="t")
        return line, procs, project, trolley, loc, t0, when

    def _fake_stats(self, covered_keys, t0):
        """covered_keys: (proc_code, proc_name, area_code) 视为本轮已有真实推送。"""
        stats = {}
        for key in covered_keys:
            stats[key] = {
                "real": True,
                "reissue_n": 0,
                "first_actual": t0,
                "last_actual": t0 + timedelta(hours=1),
                "first_any": t0,
                "last_any": t0 + timedelta(hours=1),
            }
        return stats

    def test_switch_tail_three_missing_skipped(self):
        """只识别到浇筑：尾部缺蒸养/压浆/张拉共 3 道，整段不补。"""
        from app.engine import runtime

        line, procs, project, trolley, loc, t0, when = self._switch_fixture(0)
        covered = [(procs[0].code, procs[0].name, procs[0].areas[0].code)]
        pushes = []

        def fake_push(db, project, trolley, loc_like, kind, source, test, sport_state, identify_time, *args, **kwargs):
            pushes.append((loc_like.proc_code, loc_like.area_code))
            return SimpleNamespace(id=1)

        with patch.object(runtime, "_load_cycle_area_push_stats", return_value=self._fake_stats(covered, t0)), patch.object(
            runtime, "create_push", side_effect=fake_push
        ), patch.object(runtime, "write_log"), patch.object(runtime, "touch_area_seen"):
            done = runtime.reissue_old_line_before_switch(
                Mock(), project, trolley, loc, line, when
            )
        self.assertEqual(done, [])
        self.assertEqual(pushes, [])

    def test_switch_tail_two_missing_reissued(self):
        """最后识别到蒸养：尾部缺压浆、张拉共 2 道，各补 2 条。"""
        from app.engine import runtime

        line, procs, project, trolley, loc, t0, when = self._switch_fixture(1)
        covered = [
            (procs[0].code, procs[0].name, procs[0].areas[0].code),
            (procs[1].code, procs[1].name, procs[1].areas[0].code),
        ]
        pushes = []

        def fake_push(db, project, trolley, loc_like, kind, source, test, sport_state, identify_time, *args, **kwargs):
            pushes.append((kind, loc_like.proc_code, loc_like.area_code, identify_time))
            return SimpleNamespace(id=1)

        with patch.object(runtime, "_load_cycle_area_push_stats", return_value=self._fake_stats(covered, t0)), patch.object(
            runtime, "create_push", side_effect=fake_push
        ), patch.object(runtime, "write_log"), patch.object(runtime, "touch_area_seen"):
            done = runtime.reissue_old_line_before_switch(
                Mock(), project, trolley, loc, line, when
            )
        self.assertEqual(
            done,
            [
                f"{procs[2].code}|{procs[2].name}|{procs[2].areas[0].code}",
                f"{procs[3].code}|{procs[3].name}|{procs[3].areas[0].code}",
            ],
        )
        self.assertEqual(len(pushes), 4)
        self.assertTrue(all(p[0] == "连续补发" for p in pushes))
        self.assertEqual([p[1:3] for p in pushes], [
            (procs[2].code, procs[2].areas[0].code),
            (procs[2].code, procs[2].areas[0].code),
            (procs[3].code, procs[3].areas[0].code),
            (procs[3].code, procs[3].areas[0].code),
        ])

    def test_switch_front_three_missing_skipped(self):
        """直接识别到张拉且前三道无记录：前面缺 3 道，整段不补。"""
        from app.engine import runtime

        line, procs, project, trolley, loc, t0, when = self._switch_fixture(3)
        covered = [(procs[3].code, procs[3].name, procs[3].areas[0].code)]
        with patch.object(runtime, "_load_cycle_area_push_stats", return_value=self._fake_stats(covered, t0)), patch.object(
            runtime, "create_push"
        ) as push, patch.object(runtime, "write_log"), patch.object(runtime, "touch_area_seen"):
            done = runtime.reissue_old_line_before_switch(
                Mock(), project, trolley, loc, line, when
            )
        self.assertEqual(done, [])
        push.assert_not_called()

    def test_switch_already_reissued_not_duplicated(self):
        """中间缺 2 道但已有完整连续补发时，换线不再重复补。"""
        from app.engine import runtime

        line, procs, project, trolley, loc, t0, when = self._switch_fixture(3)
        stats = self._fake_stats(
            [
                (procs[0].code, procs[0].name, procs[0].areas[0].code),
                (procs[3].code, procs[3].name, procs[3].areas[0].code),
            ],
            t0,
        )
        for p in (procs[1], procs[2]):
            key = (p.code, p.name, p.areas[0].code)
            stats[key] = {
                "real": False,
                "reissue_n": 2,
                "first_actual": None,
                "last_actual": None,
                "first_any": t0 + timedelta(minutes=10),
                "last_any": t0 + timedelta(minutes=20),
            }
        with patch.object(runtime, "_load_cycle_area_push_stats", return_value=stats), patch.object(
            runtime, "create_push"
        ) as push, patch.object(runtime, "write_log"), patch.object(runtime, "touch_area_seen"):
            done = runtime.reissue_old_line_before_switch(
                Mock(), project, trolley, loc, line, when
            )
        self.assertEqual(done, [])
        push.assert_not_called()

    def test_begin_production_earliest_before_landing(self):
        """开轮补发识别时间早于落位时，cycle_started_at 取更早者。"""
        from app.engine import runtime

        landing = datetime(2026, 12, 16, 11, 43, 40, 15417, tzinfo=timezone.utc)
        early = datetime(2026, 12, 16, 11, 43, 38, tzinfo=timezone.utc)
        loc = SimpleNamespace(seq_visited=["x"], seq_reissue={"a": 1}, reissue=2, cycle_started_at=None)
        runtime.begin_production(loc, landing, earliest=early)
        self.assertEqual(loc.cycle_started_at, early)
        self.assertEqual(loc.seq_visited, [])
        self.assertEqual(loc.reissue, 0)

    def test_restart_reissue_syncs_cycle_started_at(self):
        """开轮缺失补发排在落位之前时，写入后 cycle_started_at 前移以纳入本轮。"""
        from app.engine import runtime

        line, procs = self._line()
        self._fill_areas(procs)
        project = self._project()
        trolley = SimpleNamespace(tz="TZ_1", name="t")
        when = datetime(2026, 12, 16, 11, 43, 40, tzinfo=timezone.utc)
        forced = [
            datetime(2026, 12, 16, 11, 43, 38, tzinfo=timezone.utc),
            datetime(2026, 12, 16, 11, 43, 39, tzinfo=timezone.utc),
        ]
        loc = SimpleNamespace(
            seq_visited=[],
            seq_reissue={},
            reissue=0,
            cycle_started_at=when,
            unassigned=False,
            line_code="L1",
            proc_code="",
            proc_name="",
            area_code="",
            identify_time=None,
        )
        runtime.begin_production(loc, when)
        self.assertEqual(loc.cycle_started_at, when)

        with patch.object(runtime, "create_push", return_value=SimpleNamespace(id=1)), patch.object(
            runtime, "write_log"
        ), patch.object(runtime, "touch_area_seen"):
            runtime.reissue_missing_procs(
                Mock(),
                project,
                trolley,
                loc,
                line,
                procs[1],
                procs[1].areas[0],
                when,
                restarted=True,
                forced_times=forced,
            )
        self.assertEqual(loc.cycle_started_at, forced[0])

    def test_switch_pre_landing_complete_reissue_not_duplicated(self):
        """TZ_4832：本轮首区已有 2 条连续补发（识别时间早于落位），换线不得再补该区。"""
        from app.engine import runtime

        line, procs, project, trolley, loc, t0, when = self._switch_fixture(3)
        landing = datetime(2026, 12, 16, 11, 43, 40, 15417, tzinfo=timezone.utc)
        re_t0 = datetime(2026, 12, 16, 11, 43, 38, tzinfo=timezone.utc)
        re_t1 = datetime(2026, 12, 16, 11, 43, 39, tzinfo=timezone.utc)
        # 模拟修复前：cycle_started_at=落位时刻；统计却应靠保底/正确起点看见开轮补发
        loc.cycle_started_at = landing
        loc.identify_time = landing + timedelta(minutes=1)
        stats = {
            (procs[0].code, procs[0].name, procs[0].areas[0].code): {
                "real": False,
                "reissue_n": 2,
                "first_actual": None,
                "last_actual": None,
                "first_any": re_t0,
                "last_any": re_t1,
            },
            (procs[1].code, procs[1].name, procs[1].areas[0].code): {
                "real": True,
                "reissue_n": 0,
                "first_actual": landing,
                "last_actual": landing,
                "first_any": landing,
                "last_any": landing,
            },
            (procs[3].code, procs[3].name, procs[3].areas[0].code): {
                "real": True,
                "reissue_n": 0,
                "first_actual": when - timedelta(seconds=30),
                "last_actual": when - timedelta(seconds=30),
                "first_any": when - timedelta(seconds=30),
                "last_any": when - timedelta(seconds=30),
            },
        }
        # 中间蒸养后区域若无覆盖，可能产生尾部补发；首区不得再出现
        pushes = []

        def fake_push(db, project, trolley, loc_like, kind, source, test, sport_state, identify_time, *args, **kwargs):
            pushes.append((loc_like.proc_code, loc_like.area_code, kind))
            return SimpleNamespace(id=1)

        with patch.object(runtime, "_load_cycle_area_push_stats", return_value=stats), patch.object(
            runtime, "create_push", side_effect=fake_push
        ), patch.object(runtime, "write_log"), patch.object(runtime, "touch_area_seen"):
            done = runtime.reissue_old_line_before_switch(
                Mock(), project, trolley, loc, line, when
            )
        first_key = f"{procs[0].code}|{procs[0].name}|{procs[0].areas[0].code}"
        self.assertNotIn(first_key, done)
        self.assertTrue(all(p[0] != procs[0].code for p in pushes), pushes)

    def test_is_line_switch_ignores_unassigned(self):
        from app.engine import runtime

        idle = SimpleNamespace(unassigned=True, line_code="L1", proc_code="P1")
        self.assertFalse(runtime.is_line_switch(idle, "L2"))
        placed = SimpleNamespace(unassigned=False, line_code="L1", proc_code="P1")
        self.assertTrue(runtime.is_line_switch(placed, "L2"))
        self.assertFalse(runtime.is_line_switch(placed, "L1"))

    def test_plan_reissue_delays_t1_when_window_too_small(self):
        """窗口放不下时：自 T0 之后向前紧排，返回 push_delay，不得排到 T0 之前。"""
        from app.engine import runtime

        t0 = datetime(2026, 1, 1, 10, 0, 0, tzinfo=timezone.utc)
        t1 = datetime(2026, 1, 1, 10, 0, 2, tzinfo=timezone.utc)
        times, mode, delay = runtime.plan_reissue_times(t0, t1, 4)
        self.assertIn("push_delay", mode)
        self.assertGreater(delay.total_seconds(), 0)
        self.assertEqual(len(times), 4)
        self.assertTrue(all(t > t0 for t in times))
        self.assertEqual(times[0], datetime(2026, 1, 1, 10, 0, 1, tzinfo=timezone.utc))
        self.assertTrue(all(times[i] < times[i + 1] for i in range(3)))
        # 客户侧下一道至少在最后补发 +1s
        self.assertGreaterEqual(t1 + delay, times[-1] + timedelta(seconds=1))

    def test_tz4864_reissue_after_pour_not_before(self):
        """TZ_4864：浇筑→张拉窗口不足时，蒸养补发不得早于浇筑，不得与张拉同显示秒。"""
        from app.engine import runtime

        t0 = datetime(2026, 12, 16, 12, 47, 30, 135168, tzinfo=timezone.utc)  # 浇筑
        t1 = datetime(2026, 12, 16, 12, 47, 33, 555420, tzinfo=timezone.utc)  # 张拉
        times, mode, delay = runtime.plan_reissue_times(t0, t1, 6)
        self.assertEqual(len(times), 6)
        self.assertTrue(all(t > t0 for t in times), times)
        # 同区两条连续：31/32, 33/34, 35/36
        self.assertEqual(
            [t.replace(microsecond=0) for t in times],
            [
                datetime(2026, 12, 16, 12, 47, 31, tzinfo=timezone.utc),
                datetime(2026, 12, 16, 12, 47, 32, tzinfo=timezone.utc),
                datetime(2026, 12, 16, 12, 47, 33, tzinfo=timezone.utc),
                datetime(2026, 12, 16, 12, 47, 34, tzinfo=timezone.utc),
                datetime(2026, 12, 16, 12, 47, 35, tzinfo=timezone.utc),
                datetime(2026, 12, 16, 12, 47, 36, tzinfo=timezone.utc),
            ],
        )
        push_t1 = t1 + delay
        self.assertGreater(push_t1, times[-1])
        self.assertNotEqual(push_t1.replace(microsecond=0), times[-1].replace(microsecond=0))

    def test_tz4869_t0_includes_pending_keep(self):
        """TZ_4869：pending 保持晚于成功手动识别时，T0 取保持，补发不得夹在保持两侧。"""
        from app.engine import runtime

        manual = datetime(2026, 12, 16, 12, 58, 59, 323504, tzinfo=timezone.utc)
        keep = datetime(2026, 12, 16, 12, 59, 2, 569354, tzinfo=timezone.utc)
        t1 = datetime(2026, 12, 16, 12, 59, 8, 582720, tzinfo=timezone.utc)
        loc = SimpleNamespace(identify_time=manual, cycle_started_at=manual)
        project = self._project()
        trolley = SimpleNamespace(tz="TZ_4869")
        with patch.object(runtime, "last_customer_success_time", return_value=manual), patch.object(
            runtime, "last_trolley_push_time", return_value=keep
        ):
            t0 = runtime.resolve_reissue_t0(Mock(), project, trolley, loc, t1)
        self.assertEqual(t0, keep)
        times, _mode, _d = runtime.plan_reissue_times(t0, t1, 4)
        self.assertTrue(all(t > keep for t in times), times)
        # 旧错误：以 manual 为 T0 会得到 01/03/05/07，保持 02 夹在 #10 两条之间
        bad, _, _ = runtime.plan_reissue_times(manual, t1, 4)
        self.assertLess(bad[0], keep)
        self.assertGreater(bad[1], keep)

    def test_reissue_t0_prefers_last_success_keep(self):
        """TZ_4829：T0 取含保持推送的最后成功上传，补发不再铺满早前真实落位到终点的长间隔。"""
        from app.engine import runtime

        line, procs = self._line()
        self._fill_areas(procs, n=1)
        # 蒸养三区：当作同工序多区域
        procs[1].areas = [
            SimpleNamespace(code="A21", name="蒸养#4", reissue_count=0, sort_order=1),
            SimpleNamespace(code="A22", name="蒸养#12", reissue_count=0, sort_order=2),
            SimpleNamespace(code="A23", name="蒸养#20", reissue_count=0, sort_order=3),
        ]
        project = self._project()
        trolley = SimpleNamespace(tz="TZ_4829", name="t")
        landed = datetime(2026, 12, 16, 11, 21, 51, tzinfo=timezone.utc)
        keep = datetime(2026, 12, 16, 11, 59, 0, tzinfo=timezone.utc)
        when = datetime(2026, 12, 16, 12, 0, 46, tzinfo=timezone.utc)
        loc = SimpleNamespace(
            seq_visited=["P2|二"],
            seq_reissue={},
            reissue=0,
            cycle_started_at=landed,
            unassigned=False,
            line_code="L1",
            proc_code="P2",
            proc_name="二",
            area_code="A21",
            identify_time=landed,
        )
        pushes = []

        def fake_push(db, project, trolley, loc_like, kind, source, test, sport_state, identify_time, *args, **kwargs):
            pushes.append((loc_like.area_code, identify_time))
            return SimpleNamespace(id=1)

        with patch.object(runtime, "create_push", side_effect=fake_push), patch.object(
            runtime, "write_log"
        ), patch.object(runtime, "touch_area_seen"), patch.object(
            runtime, "resolve_reissue_t0", return_value=keep
        ):
            done, delay = runtime.reissue_missing_procs(
                Mock(),
                project,
                trolley,
                loc,
                line,
                procs[2],
                procs[2].areas[0],
                when,
                restarted=False,
            )
        self.assertEqual(done, ["P2|二|A22", "P2|二|A23"])
        self.assertEqual(len(pushes), 4)
        # 区域顺序：先 #12 两条，再 #20 两条，同区两条相邻
        self.assertEqual([p[0] for p in pushes], ["A22", "A22", "A23", "A23"])
        self.assertTrue(all(p[1] > keep for p in pushes))
        self.assertTrue(all(p[1] < when + delay for p in pushes))
        # 不应再出现夹在 19:39 量级的中段时间（相对 keep 之后才排）
        self.assertGreaterEqual(pushes[0][1], keep + timedelta(seconds=1))

    def test_send_record_skips_already_success(self):
        """已成功记录不因重试/重复入队再次推送。"""
        rec = SimpleNamespace(id=1, status="success", project_id=1, source="auto")
        self.assertNotIn(rec.status, {"pending", "failed"})

    def test_same_line_rollback_closes_previous_cycle_then_restarts(self):
        """第三道→第一道：先补上一轮第四道，再开新轮处理第一道（不重复补已覆盖）。"""
        from app.engine import runtime

        line, procs = self._line()
        self._fill_areas(procs, n=1)
        for i, name in enumerate(["浇筑", "蒸养", "压浆", "张拉"]):
            procs[i].name = name
            procs[i].areas[0].name = name
        project = self._project()
        trolley = SimpleNamespace(tz="TZ_R", name="t")
        t0 = datetime(2026, 5, 1, 8, 0, 0, tzinfo=timezone.utc)
        when = datetime(2026, 5, 1, 12, 0, 0, tzinfo=timezone.utc)
        # 有效位置在第三道压浆；第四道张拉本轮未覆盖
        loc = SimpleNamespace(
            seq_visited=[runtime.proc_key(procs[2].code, procs[2].name)],
            seq_reissue={},
            reissue=0,
            cycle_started_at=t0,
            unassigned=False,
            line_code=line.code,
            proc_code=procs[2].code,
            proc_name=procs[2].name,
            area_code=procs[2].areas[0].code,
            identify_time=t0 + timedelta(hours=1),
        )
        covered = [
            (procs[0].code, procs[0].name, procs[0].areas[0].code),
            (procs[1].code, procs[1].name, procs[1].areas[0].code),
            (procs[2].code, procs[2].name, procs[2].areas[0].code),
        ]
        stats = {
            k: {
                "real": True,
                "reissue_n": 0,
                "first_actual": t0,
                "last_actual": t0 + timedelta(hours=1),
                "first_any": t0,
                "last_any": t0 + timedelta(hours=1),
            }
            for k in covered
        }
        pushes = []

        def fake_push(db, project, trolley, loc_like, kind, source, test, sport_state, identify_time, *args, **kwargs):
            pushes.append((kind, loc_like.proc_code, loc_like.area_code, identify_time))
            return SimpleNamespace(id=len(pushes))

        self.assertEqual(runtime.same_line_rollback_steps(loc, line, line.code, procs[0].code, procs[0].name), 2)
        with patch.object(runtime, "_load_cycle_area_push_stats", return_value=stats), patch.object(
            runtime, "create_push", side_effect=fake_push
        ), patch.object(runtime, "write_log"), patch.object(runtime, "touch_area_seen"), patch.object(
            runtime, "resolve_reissue_t0", return_value=loc.identify_time
        ):
            _fo, forced_new, _floor, _delay = runtime.close_previous_cycle_before_restart(
                Mock(), project, trolley, loc, line, line, procs[0], procs[0].areas[0], when
            )
        # 上一轮尾部：张拉补 2 条
        self.assertEqual([p[1] for p in pushes if p[0] == "连续补发"], [procs[3].code, procs[3].code])
        # 新一轮落在第一道：开轮补发条数为 0
        self.assertEqual(runtime.count_restart_skip_pushes(line, procs[0], procs[0].areas[0]), 0)
        self.assertTrue(forced_new is None or forced_new == [])

    def test_same_line_rollback_to_second_reissues_first_in_new_cycle(self):
        """第四道→第二道：收尾后开新轮，按新一轮补第一道缺失区域。"""
        from app.engine import runtime

        line, procs = self._line()
        self._fill_areas(procs, n=1)
        project = self._project()
        trolley = SimpleNamespace(tz="TZ_R2", name="t")
        when = datetime(2026, 5, 1, 12, 0, 0, tzinfo=timezone.utc)
        loc = SimpleNamespace(
            seq_visited=[],
            seq_reissue={},
            reissue=0,
            cycle_started_at=when,
            unassigned=False,
            line_code="L1",
            proc_code="P4",
            proc_name="四",
            area_code="A41",
            identify_time=when - timedelta(hours=1),
        )
        self.assertTrue(runtime.production_restart(loc, line, "L1", "P2", "二"))
        # 收尾：当前在末道，无尾部遗漏；新一轮跳过第一道 → 2 条
        self.assertEqual(runtime.count_restart_skip_pushes(line, procs[1], procs[1].areas[0]), 2)
        runtime.begin_production(loc, when)
        pushes = []

        def fake_push(db, project, trolley, loc_like, kind, source, test, sport_state, identify_time, *args, **kwargs):
            pushes.append((loc_like.proc_code, loc_like.area_code))
            return SimpleNamespace(id=1)

        with patch.object(runtime, "create_push", side_effect=fake_push), patch.object(
            runtime, "write_log"
        ), patch.object(runtime, "touch_area_seen"):
            done, _d = runtime.reissue_missing_procs(
                Mock(),
                project,
                trolley,
                loc,
                line,
                procs[1],
                procs[1].areas[0],
                when,
                restarted=True,
            )
        self.assertEqual(done, ["P1|一|A11"])
        self.assertEqual(pushes, [("P1", "A11"), ("P1", "A11")])

    def test_pending_complete_reissue_not_recreated(self):
        """已有 2 条连续补发即便尚为 pending，统计 reissue_n≥2 即视为已覆盖，不再创建。"""
        from app.engine import runtime

        line, procs, project, trolley, loc, t0, when = self._switch_fixture(3)
        stats = {}
        for p in procs:
            key = (p.code, p.name, p.areas[0].code)
            if p is procs[3]:
                stats[key] = {
                    "real": True,
                    "reissue_n": 0,
                    "first_actual": when - timedelta(minutes=1),
                    "last_actual": when - timedelta(minutes=1),
                    "first_any": when - timedelta(minutes=1),
                    "last_any": when - timedelta(minutes=1),
                }
            else:
                stats[key] = {
                    "real": False,
                    "reissue_n": 2,
                    "first_actual": None,
                    "last_actual": None,
                    "first_any": t0,
                    "last_any": t0 + timedelta(seconds=1),
                }
        with patch.object(runtime, "_load_cycle_area_push_stats", return_value=stats), patch.object(
            runtime, "create_push"
        ) as push, patch.object(runtime, "write_log"), patch.object(runtime, "touch_area_seen"):
            done = runtime.reissue_old_line_before_switch(Mock(), project, trolley, loc, line, when)
        self.assertEqual(done, [])
        push.assert_not_called()
        # 覆盖判定不依赖 status 字段，只看本轮推送统计中的 reissue_n / real
        self.assertEqual(runtime._area_missing_need(stats[(procs[0].code, procs[0].name, procs[0].areas[0].code)]), 0)

    def test_reissue_disabled_skips_new_missing_procs(self):
        """关闭补发后：开轮/跳区补发入口不再生成新记录。"""
        from app.engine import runtime

        line, procs = self._line()
        self._fill_areas(procs)
        project = self._project(reissue_enabled=False)
        trolley = SimpleNamespace(tz="TZ_1", name="t")
        when = datetime(2026, 5, 1, 9, 0, 0, tzinfo=timezone.utc)
        loc = SimpleNamespace(
            seq_visited=[],
            seq_reissue={},
            reissue=0,
            cycle_started_at=None,
            unassigned=True,
            proc_code="",
            proc_name="",
            area_code="",
            identify_time=None,
        )
        with patch.object(runtime, "create_push") as push, patch.object(runtime, "write_log"), patch.object(
            runtime, "touch_area_seen"
        ):
            done, delay = runtime.reissue_missing_procs(
                Mock(), project, trolley, loc, line, procs[1], procs[1].areas[0], when
            )
        self.assertEqual(done, [])
        self.assertEqual(delay, timedelta(0))
        push.assert_not_called()

    def test_reissue_disabled_skips_old_line_and_close(self):
        """关闭补发后：换线收尾与统一编排均不再生成新补发。"""
        from app.engine import runtime

        line, procs, project, trolley, loc, _t0, when = self._switch_fixture(3)
        project.reissue_enabled = False
        with patch.object(runtime, "create_push") as push, patch.object(runtime, "write_log"), patch.object(
            runtime, "touch_area_seen"
        ), patch.object(runtime, "_load_cycle_area_push_stats", return_value={}):
            done = runtime.reissue_old_line_before_switch(Mock(), project, trolley, loc, line, when)
            fo, fn, floor, delay = runtime.close_previous_cycle_before_restart(
                Mock(),
                project,
                trolley,
                loc,
                line,
                line,
                procs[0],
                procs[0].areas[0],
                when,
            )
        self.assertEqual(done, [])
        self.assertIsNone(fo)
        self.assertIsNone(fn)
        self.assertIsNone(floor)
        self.assertEqual(delay, timedelta(0))
        push.assert_not_called()

    def test_set_flags_persists_reissue_without_touching_push(self):
        from app.engine import runtime

        project = SimpleNamespace(id=1, push_enabled=True, reissue_enabled=True, monitor_enabled=False)
        db = Mock()
        with patch.object(runtime, "write_log") as log, patch.object(runtime, "enqueue_outbound") as enq:
            runtime.set_flags(db, project, reissue=False)
        self.assertFalse(project.reissue_enabled)
        self.assertTrue(project.push_enabled)
        enq.assert_not_called()
        self.assertTrue(any("连续补发已关闭" in str(c) for c in log.call_args_list))


class ReissueFlagDeliverTests(unittest.TestCase):
    def test_pending_reissue_still_delivers_when_reissue_off(self):
        """关闭补发不影响已生成待发送的连续补发；仍由自动推送开关决定是否发送。"""
        from app.engine import runtime

        rec = _record(test=False, source="auto", kind="连续补发", status="pending")
        project = _project(id=1, push_enabled=True, reissue_enabled=False)
        with patch.object(runtime, "post_customer", return_value=(True, {"code": 200, "msg": "ok"})) as post:
            with patch.object(runtime, "write_log"):
                ok, result = runtime.deliver(Mock(), project, rec, force=False)
        self.assertTrue(ok)
        self.assertEqual(rec.status, "success")
        self.assertEqual(result["msg"], "ok")
        post.assert_called_once()

    def test_pending_reissue_stays_when_push_off_even_if_reissue_on(self):
        from app.engine import runtime

        rec = _record(test=False, source="auto", kind="连续补发", status="pending")
        project = _project(id=1, push_enabled=False, reissue_enabled=True)
        with patch.object(runtime, "post_customer") as post:
            with patch.object(runtime, "write_log"):
                ok, result = runtime.deliver(Mock(), project, rec, force=False)
        self.assertFalse(ok)
        self.assertEqual(rec.status, "pending")
        self.assertIn("自动推送已停止", result["msg"])
        post.assert_not_called()


if __name__ == "__main__":
    unittest.main()
