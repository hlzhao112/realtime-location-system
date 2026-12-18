from __future__ import annotations

from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import Epc, LatestLocation, Project, RawReport, Trolley
from ..services.cache import get_cache, lookup_epc, lookup_reader
from ..services.normalize import norm_epc, pretty_epc
from ..services.project_svc import write_log
from .customer import movement_status
from .hooks import ParseContext, after_location_updated, after_parse


def _epc_from_bb_frame(frame: str) -> str:
    """从一帧 BB..7E 里按 PC 字长取出 EPC。RSSI(1) + PC(2) + EPC + CRC(2)。"""
    if len(frame) < 24:
        return ""
    try:
        pc = int(frame[12:16], 16)
    except ValueError:
        return ""
    words = (pc >> 11) & 0x1F
    nbytes = words * 2
    if nbytes < 4 or nbytes > 32:
        nbytes = 12
    start = 16
    end = start + nbytes * 2
    if end + 8 > len(frame):
        return ""
    epc = frame[start:end]
    if any(c not in "0123456789ABCDEF" for c in epc):
        return ""
    return epc


def _epcs_from_bb_frames(compact: str) -> list[str]:
    """现场报文常把多帧 BB0222..7E 直接拼在同一个 hex 里，每帧一个标签。"""
    found: list[str] = []
    i = 0
    n = len(compact)
    while i + 12 <= n:
        if compact[i : i + 2] != "BB":
            i += 2
            continue
        try:
            payload_len = int(compact[i + 6 : i + 10], 16)
        except ValueError:
            i += 2
            continue
        if payload_len < 5 or payload_len > 80:
            i += 2
            continue
        hex_len = (5 + payload_len + 2) * 2
        if i + hex_len > n or compact[i + hex_len - 2 : i + hex_len] != "7E":
            i += 2
            continue
        epc = _epc_from_bb_frame(compact[i : i + hex_len])
        if epc and epc not in found:
            found.append(epc)
        i += hex_len
    return found


def _epcs_from_e2(compact: str) -> list[str]:
    found: list[str] = []
    start = 0
    while True:
        i = compact.find("E2", start)
        if i < 0 or len(compact) < i + 24:
            break
        chunk = compact[i : i + 24]
        if chunk not in found:
            found.append(chunk)
        start = i + 24
    return found


def extract_epcs(hex_data: str, epcs: list[str]) -> list[str]:
    vals = [norm_epc(x) for x in epcs if norm_epc(x)]
    if vals:
        return vals
    compact = norm_epc(hex_data)
    if not compact:
        return []
    framed = _epcs_from_bb_frames(compact)
    if framed:
        return framed
    found = _epcs_from_e2(compact)
    if found:
        return found
    # 常见 EPC 96bit = 24 hex chars；按 24 切分，剩余整段也保留
    if len(compact) >= 24 and len(compact) % 24 == 0:
        return [compact[i : i + 24] for i in range(0, len(compact), 24)]
    return [compact]


def should_write_raw(db: Session, project: Project, device_id: str, hex_data: str, when: datetime) -> bool:
    """同一台车（读卡器）窗口内重复相同 MQTT Hex 不写入；换 Hex 则重新计时。"""
    minutes = max(int(getattr(project, "hex_agg_min", 0) or 0), 0)
    current = hex_data or ""
    if minutes <= 0 or not current.strip():
        return True
    last = db.scalar(
        select(RawReport)
        .where(RawReport.project_id == project.id, RawReport.device_id == device_id)
        .order_by(RawReport.ts.desc(), RawReport.id.desc())
        .limit(1)
    )
    if not last:
        return True
    if (last.hex_data or "") != current:
        return True
    last_ts = last.ts
    if last_ts is None:
        return True
    if last_ts.tzinfo is None:
        last_ts = last_ts.replace(tzinfo=timezone.utc)
    return (when - last_ts).total_seconds() > minutes * 60


def touch_report_meta(
    db: Session,
    project: Project,
    trolley_id: int | None,
    parsed_epcs: list[str],
    hex_data: str,
    when: datetime,
) -> None:
    if trolley_id:
        row = db.get(Trolley, trolley_id)
        if row:
            row.last_report_time = when
    norms = [norm_epc(e) for e in parsed_epcs if norm_epc(e)]
    if not norms:
        return
    for epc_row in db.scalars(select(Epc).where(Epc.project_id == project.id, Epc.epc_norm.in_(norms))).all():
        epc_row.last_read_time = when
        epc_row.last_hex = hex_data or ""


def apply_report(
    db: Session,
    project: Project,
    device_id: str,
    hex_data: str,
    epcs: list[str],
    ts: datetime | None,
    sport_state: str | None,
    test: bool = False,
    *,
    refresh_seen: bool = True,
) -> dict:
    from .runtime import (
        begin_production,
        close_previous_cycle_before_restart,
        ensure_cycle_start,
        find_area,
        find_line,
        find_proc_named,
        fmt_local,
        ignore_single_proc_rollback,
        is_line_switch,
        mark_real_proc_visit,
        production_restart,
        reissue_missing_procs,
        reissue_old_line_before_switch,
        resolve_area,
        same_line_rollback_steps,
        seq_guard_blocks,
        touch_area_seen,
        update_seq_guard,
    )

    cache = get_cache(db, project)
    trolley = lookup_reader(cache, device_id)
    when = ts or datetime.now(timezone.utc)
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    parsed_epcs = extract_epcs(hex_data, epcs)
    hex_store = hex_data or " ".join(pretty_epc(x) for x in parsed_epcs)
    if should_write_raw(db, project, device_id, hex_store, when):
        db.add(
            RawReport(
                project_id=project.id,
                device_id=device_id,
                hex_data=hex_store,
                epcs=parsed_epcs,
                report_day=when.astimezone(timezone(timedelta(hours=8))).strftime("%Y-%m-%d"),
                test=test,
                ts=when,
            )
        )
    touch_report_meta(db, project, getattr(trolley, "id", None), parsed_epcs, hex_store, when)

    if not trolley:
        return {"ok": False, "reason": "unknown_device", "deviceId": device_id}

    hit = None
    used = ""
    for e in parsed_epcs:
        found = lookup_epc(cache, e)
        if found:
            hit = found
            used = e
    if not hit:
        return {"ok": False, "reason": "unknown_epc", "deviceId": device_id, "tz": trolley.tz}

    loc = db.scalar(
        select(LatestLocation).where(
            LatestLocation.project_id == project.id,
            LatestLocation.trolley_id == trolley.id,
        )
    )
    blocked, reason = seq_guard_blocks(
        project,
        loc,
        hit.line_code,
        hit.proc_code,
        hit.proc_name,
    )
    if blocked:
        write_log(db, project.id, "信息", f"台车 {trolley.tz} {reason}，保持当前位置不变")
        return {
            "ok": True,
            "filtered": True,
            "reason": "seq_guard",
            "detail": reason,
            "tz": trolley.tz,
            "line": loc.line_code if loc else "",
            "proc": loc.proc_code if loc else "",
            "area": loc.area_code if loc else "",
        }

    # 同产线回退一道：忽略（以当前有效位置为基准；连续回退时仍看未被忽略的有效位置）
    cur_line = find_line(project, loc.line_code) if loc else None
    if cur_line and ignore_single_proc_rollback(
        loc, cur_line, hit.line_code, hit.proc_code, hit.proc_name
    ):
        write_log(
            db,
            project.id,
            "信息",
            f"台车 {trolley.tz} 同产线回退一道（{loc.proc_name}→{hit.proc_name}），已忽略，位置保持不变",
        )
        return {
            "ok": True,
            "filtered": True,
            "reason": "ignore_rollback_1",
            "tz": trolley.tz,
            "line": loc.line_code,
            "proc": loc.proc_code,
            "area": loc.area_code,
        }

    cn = movement_status(when)
    state = "moving" if cn == "运动" else "still"

    ctx = after_parse(
        ParseContext(
            project_id=project.id,
            pid=project.pid,
            device_id=device_id,
            trolley_tz=trolley.tz,
            line_code=hit.line_code,
            proc_code=hit.proc_code,
            area_code=hit.area_code,
            identify_time=when,
            sport_state=state,
            source="auto",
            kind="实时上报",
            test=test,
        )
    )

    if not loc:
        loc = LatestLocation(project_id=project.id, trolley_id=trolley.id)
        db.add(loc)
        db.flush()

    line = find_line(project, ctx.line_code)
    proc = find_proc_named(line, ctx.proc_code, hit.proc_name) if line else None
    same_place = bool(
        loc.area_code
        and not loc.unassigned
        and (loc.line_code or "") == (ctx.line_code or "")
        and (loc.proc_code or "") == (ctx.proc_code or "")
        and (loc.area_code or "") == (ctx.area_code or "")
    )

    restarted = False
    new_t0_floor = None
    forced_new_times = None
    send_delay = timedelta(0)
    switching = is_line_switch(loc, ctx.line_code)
    same_line_multi_rollback = (
        not switching
        and line is not None
        and same_line_rollback_steps(loc, line, ctx.line_code, ctx.proc_code, hit.proc_name) >= 2
    )
    # 换产线或同产线回退≥2：先收尾上一轮（顺序保护拦截的换线不会走到这里）
    if switching or same_line_multi_rollback:
        old_line = find_line(project, loc.line_code)
        if old_line and line and proc:
            area = find_area(proc, ctx.area_code)
            _fo, forced_new_times, new_t0_floor, send_delay = close_previous_cycle_before_restart(
                db,
                project,
                trolley,
                loc,
                old_line,
                line,
                proc,
                area,
                when,
                test=test,
            )
        elif old_line:
            reissue_old_line_before_switch(db, project, trolley, loc, old_line, when, test=test)
    if line and production_restart(loc, line, ctx.line_code, ctx.proc_code, hit.proc_name):
        earliest = min(forced_new_times) if forced_new_times else None
        begin_production(loc, when, earliest=earliest)
        restarted = True
    elif line:
        ensure_cycle_start(db, project, trolley, loc, line, when)

    if line and proc:
        area = find_area(proc, ctx.area_code)
        _done, miss_delay = reissue_missing_procs(
            db,
            project,
            trolley,
            loc,
            line,
            proc,
            area,
            when,
            test=test,
            restarted=restarted,
            t0_floor=new_t0_floor,
            forced_times=forced_new_times,
        )
        send_delay = max(send_delay, miss_delay)

    # retain/回补同位置：不刷新识别时间，避免服务重启后全场台座被刷成同一秒
    keep_identify = bool(same_place and not refresh_seen and getattr(loc, "identify_time", None))
    identify_at = loc.identify_time if keep_identify else ctx.identify_time

    loc.line_code = ctx.line_code
    loc.line_name = hit.line_name
    loc.proc_code = ctx.proc_code
    loc.proc_name = hit.proc_name
    loc.area_code = ctx.area_code
    loc.area_name = hit.area_name
    loc.tag_no = hit.tag_no
    loc.epc = pretty_epc(used)
    loc.sport_state = ctx.sport_state
    loc.source = ctx.source
    loc.kind = ctx.kind
    loc.test = ctx.test
    loc.unassigned = False
    loc.identify_time = identify_at
    area = None
    if line and proc:
        area = find_area(proc, ctx.area_code) or resolve_area(
            project, ctx.line_code, ctx.proc_code, ctx.area_code, hit.proc_name
        )
    mark_real_proc_visit(loc, proc, area)
    update_seq_guard(loc, line, proc)
    db.flush()
    if same_place:
        # 位置未变：只刷新本地；客户侧统一由周期推送上报。
        if refresh_seen:
            touch_area_seen(area, identify_at, trolley.tz)
        return {
            "ok": True,
            "kept": True,
            "tz": trolley.tz,
            "line": ctx.line_code,
            "proc": ctx.proc_code,
            "area": ctx.area_code,
            "seqGuard": bool(loc.seq_guard),
            "reissue": int(loc.reissue or 0),
        }
    # 看板真实识别时间；客户侧可按补发窗口后移，保证 上一道→补发→本道 的识别时间序
    push_when = identify_at + send_delay if send_delay.total_seconds() > 0 else identify_at
    if send_delay.total_seconds() > 0:
        write_log(
            db,
            project.id,
            "信息",
            f"台车 {trolley.tz} 补发窗口紧张：看板识别 {fmt_local(identify_at)}，"
            f"客户侧实时上报 {fmt_local(push_when)}（延迟 {send_delay.total_seconds():.0f}s）",
        )
    after_location_updated(db, project, trolley, loc, ctx, push_identify_time=push_when)
    return {
        "ok": True,
        "tz": trolley.tz,
        "line": ctx.line_code,
        "proc": ctx.proc_code,
        "area": ctx.area_code,
        "seqGuard": bool(loc.seq_guard),
        "reissue": int(loc.reissue or 0),
    }
