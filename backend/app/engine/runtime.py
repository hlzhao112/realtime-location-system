"""主看板、推送记录、测试模式、保持推送、原始数据与日志。"""

from __future__ import annotations

import queue
import random
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Optional

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .customer import build_customer_payload, movement_status, post_customer
from ..db import SessionLocal
from ..models import Epc, LatestLocation, Line, Project, PushRecord, RawReport, SysLog, Trolley
from ..services.normalize import norm_epc, pretty_epc
from ..services.project_svc import load_project, write_log

LOCK = threading.Lock()
_DEFER_HTTP = False
PENDING_OUTBOUND: list[int] = []
OUTBOUND_Q: queue.Queue[int] = queue.Queue()
BEIJING = timezone(timedelta(hours=8))


def _dbg(message: str, data: dict, hid: str, loc: str) -> None:
    # #region agent log
    import json
    import time
    from pathlib import Path

    try:
        p = Path(__file__).resolve().parents[3] / "debug-537a1e.log"
        with p.open("a", encoding="utf-8") as f:
            f.write(
                json.dumps(
                    {
                        "sessionId": "537a1e",
                        "runId": "post-fix",
                        "hypothesisId": hid,
                        "location": loc,
                        "message": message,
                        "data": data,
                        "timestamp": int(time.time() * 1000),
                    },
                    ensure_ascii=False,
                )
                + "\n"
            )
    except Exception:
        pass
    # #endregion


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def aware(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


def fmt_local(dt: Optional[datetime], ms: bool = False) -> str:
    """统一按北京时间展示（服务器若在 UTC，astimezone() 会少 8 小时）。"""
    dt = aware(dt)
    if not dt:
        return "—"
    local = dt.astimezone(BEIJING)
    base = local.strftime("%Y-%m-%d %H:%M:%S")
    if ms:
        return f"{base}.{local.microsecond // 1000:03d}"
    return base


def parse_query_dt(value: Optional[str], *, end: bool = False) -> Optional[datetime]:
    text = (value or "").strip()
    if not text:
        return None
    text = text.replace("T", " ")
    naive = None
    matched = ""
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            naive = datetime.strptime(text, fmt)
            matched = fmt
            break
        except ValueError:
            continue
    if naive is None:
        raise ValueError("时间格式无效，请使用 YYYY-MM-DD HH:MM")
    if end and matched == "%Y-%m-%d %H:%M":
        naive = naive.replace(second=59)
    tz = datetime.now().astimezone().tzinfo
    return naive.replace(tzinfo=tz)


def sport_cn(state: str) -> str:
    return "运动" if state in {"moving", "运动", "1"} else "静止"


def sport_db(state: str) -> str:
    return "moving" if state in {"moving", "运动", "1"} else "still"


def sport_code(state: str) -> str:
    return "1" if state in {"moving", "运动", "1"} else "0"


def src_cn(source: str) -> str:
    return "手动" if source == "manual" else "自动"


def adv_mode(p: Project) -> str:
    mode = str(getattr(p, "test_adv_mode", None) or "").strip().lower()
    if mode in {"fast", "real", "hour"}:
        return mode
    return "fast" if getattr(p, "test_fast", True) else "real"


def adv_sec(p: Project) -> int:
    return {"fast": 6, "real": 120, "hour": 3600}.get(adv_mode(p), 6)


def keep_sec(p: Project) -> int:
    if p.test_on:
        return 600
    return max(int(getattr(p, "keep_sec", None) or 600), 1)


def format_keep_interval(seconds: int) -> str:
    seconds = max(int(seconds or 0), 1)
    if seconds % 3600 == 0:
        return f"{seconds // 3600} 小时"
    if seconds % 60 == 0:
        return f"{seconds // 60} 分钟"
    return f"{seconds} 秒"


def adv_label(p: Project) -> str:
    return {
        "fast": "6 秒（演示加速，对应现场 2 分钟）",
        "real": "2 分钟",
        "hour": "1 小时",
    }.get(adv_mode(p), "6 秒（演示加速，对应现场 2 分钟）")


def keep_label(p: Project) -> str:
    if p.test_on:
        return "10 分钟"
    return format_keep_interval(keep_sec(p))


def normalize_test_adv_mode(mode: Optional[str] = None, fast: Optional[bool] = None) -> str:
    m = str(mode or "").strip().lower()
    if m in {"fast", "real", "hour"}:
        return m
    if fast is not None:
        return "fast" if fast else "real"
    return "fast"

def offline_minutes(p: Project) -> float:
    return max(float(p.offline or 0.5), 0) * 60 or 30


def stay_minutes(loc: Optional[LatestLocation], now: Optional[datetime] = None) -> int:
    if not loc or not loc.identify_time:
        return 999
    now = now or now_utc()
    delta = now - aware(loc.identify_time)
    return max(0, int(delta.total_seconds() // 60))


def is_online(loc: Optional[LatestLocation], p: Project, now: Optional[datetime] = None) -> bool:
    if not loc or not loc.identify_time:
        return False
    now = now or now_utc()
    return (now - aware(loc.identify_time)).total_seconds() <= offline_minutes(p) * 60


def find_line(project: Project, code: str) -> Optional[Line]:
    for line in project.lines:
        if line.code == code:
            return line
    return None


def find_proc(line: Optional[Line], code: str):
    if not line:
        return None
    for proc in line.procedures:
        if proc.code == code:
            return proc
    return None


def find_proc_named(line: Optional[Line], code: str, name: str = ""):
    """同一产线允许工序编码重复，需用名称区分。"""
    if not line:
        return None
    name = (name or "").strip()
    if name:
        for proc in line.procedures:
            if proc.code == code and proc.name == name:
                return proc
    return find_proc(line, code)


def next_proc(line: Optional[Line], code: str, name: str = ""):
    procs = list(line.procedures) if line else []
    if not procs:
        return None
    current = find_proc_named(line, code, name)
    if current is None:
        return procs[0]
    return procs[(procs.index(current) + 1) % len(procs)]


def proc_index(line: Optional[Line], code: str, name: str = "") -> int:
    """工序在产线中的 0-based 序号；找不到返回 -1。"""
    if not line:
        return -1
    procs = list(line.procedures)
    current = find_proc_named(line, code, name)
    if current is None or current not in procs:
        return -1
    return procs.index(current)


def update_seq_guard(loc: LatestLocation, line: Optional[Line], proc=None) -> None:
    """按落位更新工序顺序保护开关。

    - 进入第 2 道起开启（尚未到末道）
    - 进入末道后关闭
    - 仍在首道则保持关闭
    """
    procs = list(line.procedures) if line else []
    if not procs or proc is None or proc not in procs:
        loc.seq_guard = False
        return
    idx = procs.index(proc)
    last_idx = len(procs) - 1
    if idx >= last_idx:
        loc.seq_guard = False
    elif idx >= 1:
        loc.seq_guard = True
    else:
        loc.seq_guard = False


def seq_guard_blocks(
    project: Project,
    loc: Optional[LatestLocation],
    target_line_code: str,
    target_proc_code: str,
    target_proc_name: str = "",
) -> tuple[bool, str]:
    """保护生效时：拦截历史工序与跨产线工序信号。返回 (是否拦截, 原因)。"""
    if not loc or not bool(getattr(loc, "seq_guard", False)):
        return False, ""
    if loc.unassigned or not loc.line_code or not loc.proc_code:
        return False, ""
    cur_line = find_line(project, loc.line_code)
    if not cur_line or not cur_line.procedures:
        return False, ""
    if (target_line_code or "") != loc.line_code:
        return (
            True,
            f"工序顺序保护：已过滤跨产线信号（当前 {loc.line_code}，目标 {target_line_code or '—'}）",
        )
    cur_idx = proc_index(cur_line, loc.proc_code, loc.proc_name)
    tgt_idx = proc_index(cur_line, target_proc_code, target_proc_name)
    if tgt_idx < 0:
        return True, f"工序顺序保护：已过滤非本产线工序信号（{target_proc_code}）"
    if cur_idx >= 0 and tgt_idx < cur_idx:
        return (
            True,
            f"工序顺序保护：已过滤历史工序信号（当前第 {cur_idx + 1} 道，目标第 {tgt_idx + 1} 道）",
        )
    return False, ""


def proc_key(code: str, name: str = "") -> str:
    return f"{code}|{(name or '').strip()}"


def _seq_visited_set(loc: LatestLocation) -> set[str]:
    raw = getattr(loc, "seq_visited", None) or []
    return {str(x) for x in raw if x}


def _seq_reissue_map(loc: LatestLocation) -> dict:
    raw = getattr(loc, "seq_reissue", None) or {}
    if not isinstance(raw, dict):
        return {}
    return {str(k): int(v or 0) for k, v in raw.items()}


def _sync_loc_reissue(loc: LatestLocation) -> None:
    m = _seq_reissue_map(loc)
    loc.reissue = max(m.values()) if m else 0


def mark_real_proc_visit(loc: LatestLocation, proc) -> None:
    """真实业务识别命中该工序：记入已访问，并清零该工序连续补发次数。"""
    if not proc:
        return
    key = proc_key(proc.code, proc.name)
    visited = list(getattr(loc, "seq_visited", None) or [])
    if key not in visited:
        visited.append(key)
    loc.seq_visited = visited
    reissue_map = _seq_reissue_map(loc)
    if key in reissue_map:
        reissue_map.pop(key, None)
    loc.seq_reissue = reissue_map
    _sync_loc_reissue(loc)
    for area in getattr(proc, "areas", None) or []:
        area.reissue_count = 0


def begin_production(loc: LatestLocation, when: datetime) -> None:
    """新的一次生产：清空本轮已访问工序，从这次落位重新计。"""
    loc.seq_visited = []
    loc.seq_reissue = {}
    loc.reissue = 0
    loc.cycle_started_at = aware(when)


def production_restart(loc: LatestLocation, line, target_line_code: str, target_proc_code: str, target_proc_name: str = "") -> bool:
    """未入位、换产线，或从后面的工序回到前面，都是下一次生产。"""
    if loc.unassigned or not loc.line_code or not loc.proc_code:
        return True
    if not line or (loc.line_code or "") != (target_line_code or ""):
        return True
    cur_idx = proc_index(line, loc.proc_code, loc.proc_name)
    tgt_idx = proc_index(line, target_proc_code, target_proc_name)
    return cur_idx >= 0 and tgt_idx >= 0 and tgt_idx < cur_idx


def _infer_cycle_start(db: Session, project: Project, trolley: Trolley, line):
    """没有轮次起点时，从最近一条推送往回找到本轮生产的起点。

    本轮到换产线，或时间上更早的记录反而处于更后工序（说明中间已经重新开始）为止。
    """
    if not line:
        return None
    rows = db.scalars(
        select(PushRecord)
        .where(PushRecord.project_id == project.id, PushRecord.trolley_tz == trolley.tz)
        .order_by(PushRecord.identify_time.desc(), PushRecord.id.desc())
        .limit(4000)
    ).all()
    started = None
    prev_idx = None
    for row in rows:
        if (row.line_code or "") != line.code:
            if started is not None:
                break
            continue
        idx = proc_index(line, row.proc_code, row.proc_name)
        if idx < 0:
            continue
        if prev_idx is not None and idx > prev_idx:
            break
        prev_idx = idx
        started = row.identify_time
    return aware(started) if started else None


def ensure_cycle_start(db: Session, project: Project, trolley: Trolley, loc: LatestLocation, line, when: datetime):
    if getattr(loc, "cycle_started_at", None):
        return loc.cycle_started_at
    loc.cycle_started_at = _infer_cycle_start(db, project, trolley, line) or aware(when)
    return loc.cycle_started_at


def pushed_proc_this_production(db: Session, project: Project, trolley: Trolley, loc: LatestLocation, line, proc) -> bool:
    """这一次生产里，该产线该工序已经有过推送（实时上报、保持推送或此前的补发）就不必再补。"""
    return last_proc_push_time(db, project, trolley, loc, line, proc) is not None


def last_proc_push_time(
    db: Session,
    project: Project,
    trolley: Trolley,
    loc: LatestLocation,
    line,
    proc,
) -> Optional[datetime]:
    """本轮生产中该工序最后一条推送的识别时间。"""
    start = getattr(loc, "cycle_started_at", None)
    if start is None:
        return None
    start = aware(start).astimezone(timezone.utc).replace(tzinfo=None)
    found = db.scalar(
        select(PushRecord.identify_time)
        .where(
            PushRecord.project_id == project.id,
            PushRecord.trolley_tz == trolley.tz,
            PushRecord.line_code == line.code,
            PushRecord.proc_code == proc.code,
            PushRecord.proc_name == proc.name,
            PushRecord.identify_time >= start,
        )
        .order_by(PushRecord.identify_time.desc(), PushRecord.id.desc())
        .limit(1)
    )
    return aware(found) if found else None


def _plan_reissue_pair_times(
    left: datetime,
    right: datetime,
    after_sec: int,
    before_sec: int,
    count: int,
) -> list[tuple[datetime, datetime]]:
    """按缺失工序数分配补发时间（进入后道时触发，后道本身走实时上报）。

    缺 1 道：2 条 = 上一道最后时间 + after，后道识别时间 − before。
    缺 2 道：4 条 = 第一道首条 = 上一道 + after；第二道末条 = 后道 − before；
                 中间两条（第一道第二条、第二道第一条）在首尾之间三等分均分。
    缺 3 道及以上：不调用本函数（上层按现场错误直接跳过）。

    若上一锚点缺失、或与下道基准重合/过近（例如本轮刚以 when 启动），
    则相对下道基准向前合成足够窗口，避免多条补发时间被压成同一秒。
    """
    if count <= 0 or count >= 3:
        return []
    after_sec = max(0, int(after_sec))
    before_sec = max(0, int(before_sec))
    right = aware(right) or now_utc()
    left = aware(left)
    # 至少要放下「+after」与「−before」；缺 2 道再留出两段中间间隔
    min_gap = after_sec + before_sec
    if count >= 2:
        min_gap += max(after_sec + before_sec, 20)
    min_gap = max(min_gap, (after_sec + before_sec) * count, 1)
    if left is None or left >= right or (right - left).total_seconds() <= after_sec + before_sec:
        left = right - timedelta(seconds=min_gap)
    start = left + timedelta(seconds=after_sec)
    end = right - timedelta(seconds=before_sec)
    if start > end:
        # 仍过窄时：相对终点按 after 间隔往前排，保证互不相同
        step = max(after_sec, before_sec, 1)
        pts = [end - timedelta(seconds=step * (2 * count - 1 - i)) for i in range(2 * count)]
        return [(pts[2 * i], pts[2 * i + 1]) for i in range(count)]
    if count == 1:
        if start == end:
            start = end - timedelta(seconds=max(after_sec, 1))
        return [(start, end)]
    # count == 2：首=上道后，尾=下道前，中间两条三等分均分
    span = (end - start).total_seconds()
    mid1 = start + timedelta(seconds=span / 3)
    mid2 = start + timedelta(seconds=span * 2 / 3)
    return [(start, mid1), (mid2, end)]


def reissue_missing_procs(
    db: Session,
    project: Project,
    trolley: Trolley,
    loc: LatestLocation,
    line,
    before_idx: int,
    when: datetime,
    test: bool = False,
) -> list[str]:
    """进入第 2 道及以后时，按缺失工序数补发：缺 1/2 道补数据，缺 3 道及以上视为现场错误不补。"""
    procs = list(line.procedures) if line else []
    if before_idx < 1 or not procs:
        return []
    visited = _seq_visited_set(loc)
    reissue_map = _seq_reissue_map(loc)
    after_sec = max(0, int(getattr(project, "reissue_after_sec", None) or 10))
    before_sec = max(0, int(getattr(project, "reissue_before_sec", None) or 10))
    when_aware = aware(when) or now_utc()
    last_by_idx: dict[int, datetime] = {}
    done: list[str] = []
    to_fill: list[int] = []

    def _cache_last(idx: int, proc) -> Optional[datetime]:
        if idx in last_by_idx:
            return last_by_idx[idx]
        t = last_proc_push_time(db, project, trolley, loc, line, proc)
        if t is not None:
            last_by_idx[idx] = t
        return t

    for i in range(min(before_idx, len(procs))):
        proc = procs[i]
        key = proc_key(proc.code, proc.name)
        if key in visited:
            _cache_last(i, proc)
            continue
        if pushed_proc_this_production(db, project, trolley, loc, line, proc):
            mark_real_proc_visit(loc, proc)
            reissue_map = _seq_reissue_map(loc)
            _cache_last(i, proc)
            write_log(
                db,
                project.id,
                "信息",
                f"台车 {trolley.tz} 本轮生产已有 {line.name}·{proc.name} 的记录，不再补发",
            )
            continue
        # 「连续补发上限」仅用于看板标红告警，达到后仍继续补发
        if not (getattr(proc, "areas", None) or []):
            continue
        to_fill.append(i)

    # 连续缺失分段：缺 3 道及以上整段不补；缺 1/2 道锚定上下工序时间
    groups: list[list[int]] = []
    for i in to_fill:
        if groups and groups[-1][-1] + 1 == i:
            groups[-1].append(i)
        else:
            groups.append([i])

    planned: dict[int, tuple[datetime, datetime]] = {}
    cycle_start = aware(getattr(loc, "cycle_started_at", None))
    skip_fill: set[int] = set()
    for group in groups:
        if len(group) >= 3:
            names = "、".join(procs[i].name for i in group)
            write_log(
                db,
                project.id,
                "信息",
                f"台车 {trolley.tz} 连续缺失 {len(group)} 道工序（{names}），视为现场错误不补发",
            )
            skip_fill.update(group)
            continue
        first, last = group[0], group[-1]
        if first > 0:
            left = _cache_last(first - 1, procs[first - 1]) or cycle_start
        else:
            left = cycle_start
        if left is None:
            left = when_aware - timedelta(seconds=after_sec + before_sec + max(len(group), 1))
        if last + 1 < before_idx:
            right = _cache_last(last + 1, procs[last + 1]) or when_aware
        else:
            right = when_aware
        for idx, pair in zip(
            group,
            _plan_reissue_pair_times(left, right, after_sec, before_sec, len(group)),
        ):
            planned[idx] = pair

    for i in to_fill:
        if i in skip_fill or i not in planned:
            continue
        proc = procs[i]
        key = proc_key(proc.code, proc.name)
        t1, t2 = planned[i]
        count = int(reissue_map.get(key, 0)) + 1
        reissue_map[key] = count
        for area_row in getattr(proc, "areas", None) or []:
            area_row.reissue_count = count
        area = proc.areas[0]
        snap = SimpleNamespace(
            line_code=line.code,
            line_name=line.name,
            proc_code=proc.code,
            proc_name=proc.name,
            area_code=area.code,
            area_name=area.name,
        )
        create_push(db, project, trolley, snap, "连续补发", "auto", test, "still", t1)
        create_push(db, project, trolley, snap, "连续补发", "auto", test, "still", t2)
        last_by_idx[i] = t2
        touch_area_seen(area, t2, trolley.tz)
        write_log(
            db,
            project.id,
            "信息",
            f"台车 {trolley.tz} 缺失工序自动补发：{line.name}·{proc.name}·{area.code}"
            f"（连续补发×{count}，{fmt_local(t1)} / {fmt_local(t2)}）",
        )
        done.append(key)
    loc.seq_reissue = reissue_map
    _sync_loc_reissue(loc)
    return done


def area_single_on(project: Project) -> bool:
    return bool(getattr(project, "area_single", True))


def line_area_slots(line) -> list[tuple]:
    """产线内区域的正向序列：工序上传顺序 × 区域内上传顺序。"""
    slots = []
    for proc in list(getattr(line, "procedures", None) or []):
        for area in list(getattr(proc, "areas", None) or []):
            slots.append((proc, area))
    return slots


def _slot_index(slots: list[tuple], proc_code: str, proc_name: str, area_code: str) -> int:
    name = (proc_name or "").strip()
    for i, (proc, area) in enumerate(slots):
        if area.code == area_code and proc.code == proc_code and (not name or proc.name == name):
            return i
    for i, (proc, area) in enumerate(slots):
        if area.code == area_code and proc.code == proc_code:
            return i
    return -1


def _bump_area_reissue(area) -> None:
    if area is None:
        return
    area.reissue_count = int(getattr(area, "reissue_count", 0) or 0) + 1


def _place_loc_on_slot(loc: LatestLocation, line, proc, area) -> None:
    loc.unassigned = False
    loc.line_code = line.code
    loc.line_name = line.name
    loc.proc_code = proc.code
    loc.proc_name = proc.name
    loc.area_code = area.code
    loc.area_name = area.name
    loc.retry_proc = ""
    update_seq_guard(loc, line, proc)


def _proc_key(proc) -> tuple[str, str]:
    return ((getattr(proc, "code", None) or ""), (getattr(proc, "name", None) or ""))


def squeeze_forward(
    db: Session,
    project: Project,
    line,
    loc: LatestLocation,
    trolley: Trolley,
    vacated_area,
    seen: set[int],
    depth: int = 0,
) -> None:
    """被挤台车先挤到同工序下一区域；已是该工序末区域时：
    首/末工序进入空闲，中间工序挤到下一工序第一区域。"""
    if loc is None or trolley is None or trolley.id in seen or depth > 80:
        return
    seen.add(trolley.id)
    _bump_area_reissue(vacated_area)
    slots = line_area_slots(line)
    idx = _slot_index(slots, loc.proc_code, loc.proc_name, loc.area_code)
    procs = list(getattr(line, "procedures", None) or [])
    nproc = narea = None
    if 0 <= idx < len(slots):
        cur_proc, _cur_area = slots[idx]
        cur_key = _proc_key(cur_proc)
        same_next = idx + 1 < len(slots) and _proc_key(slots[idx + 1][0]) == cur_key
        first_key = _proc_key(procs[0]) if procs else ("", "")
        last_key = _proc_key(procs[-1]) if procs else ("", "")
        end_proc = cur_key == first_key or cur_key == last_key
        if same_next:
            nproc, narea = slots[idx + 1]
        elif (not end_proc) and idx + 1 < len(slots):
            nproc, narea = slots[idx + 1]
    if nproc is None or narea is None:
        mark_unassigned(loc, line, "", int(project.test_tick or 0))
        loc.retry_proc = ""
        write_log(
            db,
            project.id,
            "信息",
            f"区域独占：{trolley.tz} 被挤出至空闲位置（{loc.proc_name or loc.proc_code}）",
        )
        return
    for other_loc, other_t in assigned_on(
        db, project, line.code, nproc.code, narea.code, trolley.tz, nproc.name
    ):
        squeeze_forward(db, project, line, other_loc, other_t, narea, seen, depth + 1)
    _place_loc_on_slot(loc, line, nproc, narea)
    loc.identify_time = now_utc()
    write_log(
        db,
        project.id,
        "信息",
        f"区域独占：{trolley.tz} 被挤到 {nproc.name}·{narea.code}",
    )
    create_push(
        db,
        project,
        trolley,
        loc,
        loc.kind or "实时上报",
        loc.source or "auto",
        bool(loc.test),
        loc.sport_state or "still",
        loc.identify_time,
    )


def pick_free_on_line(db: Session, project: Project, line, except_tz: str, start_proc=None):
    """未分配台车只进入目标工序，不跳过中间工序；无空位则挤占该工序。"""
    procs = list(line.procedures) if line else []
    if not procs:
        return None, None, None
    proc = start_proc if start_proc in procs else procs[0]
    area, evict = pick_area(db, project, line, proc, except_tz)
    return proc, area, evict


def find_area(proc, code: str):
    if not proc:
        return None
    for area in proc.areas:
        if area.code == code:
            return area
    return None


def resolve_area(project: Project, line_code: str, proc_code: str, area_code: str, proc_name: str = ""):
    line = find_line(project, line_code)
    proc = find_proc_named(line, proc_code, proc_name) if line else None
    return find_area(proc, area_code) if proc and area_code else None


def touch_area_seen(area, when: Optional[datetime], tz: str = "") -> None:
    """记录区域最后一次识别时间，台车离开后仍可在看板上展示间隔。"""
    if not area or not when:
        return
    area.last_identify_time = when
    if tz:
        area.last_tz = tz


def loc_of(db: Session, project: Project, trolley: Trolley) -> LatestLocation:
    loc = db.scalar(
        select(LatestLocation).where(
            LatestLocation.project_id == project.id,
            LatestLocation.trolley_id == trolley.id,
        )
    )
    if not loc:
        loc = LatestLocation(project_id=project.id, trolley_id=trolley.id)
        db.add(loc)
        db.flush()
    return loc


def last_push(db: Session, project_id: int, tz: str, test: Optional[bool] = None) -> Optional[PushRecord]:
    stmt = select(PushRecord).where(PushRecord.project_id == project_id, PushRecord.trolley_tz == tz)
    if test is not None:
        stmt = stmt.where(PushRecord.test.is_(test))
    return db.scalar(stmt.order_by(PushRecord.id.desc()).limit(1))


def area_epc(area) -> str:
    for tag in area.tag_nos:
        for epc in tag.epcs:
            if epc.epc_norm or epc.epc_raw:
                return epc.epc_raw or pretty_epc(epc.epc_norm)
    return ""


@contextmanager
def defer_outbound():
    global _DEFER_HTTP
    prev = _DEFER_HTTP
    _DEFER_HTTP = True
    try:
        yield
    finally:
        _DEFER_HTTP = prev


def take_outbound() -> list[int]:
    ids = PENDING_OUTBOUND[:]
    PENDING_OUTBOUND.clear()
    return ids


def project_snap(project: Project) -> SimpleNamespace:
    return SimpleNamespace(
        pid=project.pid,
        name=project.name,
        app_id=project.app_id,
        app_secret=project.app_secret,
        token_url=project.token_url,
        push_url=project.push_url,
        retry=project.retry,
    )


def apply_deliver_result(db: Session, project: Project, rec: PushRecord, ok: bool, result: dict) -> tuple[bool, dict]:
    attempts = max(1, int(getattr(project, "retry", None) or 3))
    detail = result.get("msg") or "接口超时"
    if result.get("code") is not None:
        detail = f"code={result.get('code')} msg={detail}"
    if ok:
        rec.status = "success"
        test_mark = "，测试记录" if rec.test else ""
        write_log(db, project.id, "成功", f"台车 {rec.trolley_tz} 推送成功（来源:{rec.kind}{test_mark}，{detail}）")
        return True, result
    rec.status = "failed"
    write_log(
        db,
        project.id,
        "失败",
        f"台车 {rec.trolley_tz} 推送失败（已重试{attempts}次）: {detail}",
    )
    return False, result


def send_record(rec_id: int, force: bool = False) -> bool:
    """在全局锁外请求客户接口，避免测试批量推送卡住页面上的单条推送。"""
    db = SessionLocal()
    try:
        with LOCK:
            rec = db.get(PushRecord, rec_id)
            if not rec:
                return False
            if not force and rec.status not in {"pending", "failed"}:
                return False
            project = db.get(Project, rec.project_id)
            if not project:
                return False
            snap = project_snap(project)
            payload = dict(rec.payload or {})
            if not force and rec.source != "manual" and not project.push_enabled:
                rec.status = "pending"
                db.commit()
                return False
            if not project.push_url:
                rec.status = "success"
                write_log(db, project.id, "成功", f"台车 {rec.trolley_tz} 推送成功（本地记成功，未配置客户推送 URL，来源:{rec.kind}）")
                db.commit()
                return True
            if not project.token_url or not project.app_id or not project.app_secret:
                rec.status = "failed"
                write_log(db, project.id, "失败", f"台车 {rec.trolley_tz} 推送失败：Token配置不完整（需 AppID、AppSecret、Token URL）")
                db.commit()
                return False
        ok, result = post_customer(snap, payload, attempts=2)
        with LOCK:
            rec = db.get(PushRecord, rec_id)
            project = db.get(Project, rec.project_id) if rec else None
            if not rec or not project:
                return False
            apply_deliver_result(db, project, rec, ok, result)
            db.commit()
            return ok
    except Exception:
        db.rollback()
        return False
    finally:
        db.close()


def enqueue_outbound(ids: Optional[list[int]] = None) -> None:
    for rec_id in ids or []:
        OUTBOUND_Q.put(rec_id)


def flush_pending_outbound(ids: Optional[list[int]] = None) -> None:
    enqueue_outbound(ids)


def outbound_worker_loop() -> None:
    while True:
        rec_id = OUTBOUND_Q.get()
        try:
            send_record(rec_id)
        except Exception:
            pass


def deliver(db: Session, project: Project, rec: PushRecord, force: bool = False) -> tuple[bool, dict]:
    auto = rec.source != "manual"
    if auto and not project.push_enabled and not force:
        rec.status = "pending"
        write_log(
            db,
            project.id,
            "信息",
            f"台车 {rec.trolley_tz} 识别到 {rec.proc_name}·{rec.area_code}，自动推送已停止，仅生成记录待补推（来源:{rec.kind}）",
        )
        return False, {"code": None, "msg": "自动推送已停止，仅生成记录待补推"}
    if not project.push_url:
        rec.status = "success"
        write_log(db, project.id, "成功", f"台车 {rec.trolley_tz} 推送成功（本地记成功，未配置客户推送 URL，来源:{rec.kind}）")
        return True, {"code": None, "msg": "未配置客户推送 URL，仅本地记成功"}
    if not project.token_url or not project.app_id or not project.app_secret:
        rec.status = "failed"
        write_log(db, project.id, "失败", f"台车 {rec.trolley_tz} 推送失败：Token配置不完整（需 AppID、AppSecret、Token URL）")
        return False, {"code": None, "msg": "Token配置不完整（需 AppID、AppSecret、Token URL）"}
    if _DEFER_HTTP and not force:
        rec.status = "pending"
        PENDING_OUTBOUND.append(rec.id)
        return False, {"code": None, "msg": "已排队外发"}
    ok, result = post_customer(project, rec.payload or {}, attempts=2)
    return apply_deliver_result(db, project, rec, ok, result)


def build_payload(project: Project, trolley: Trolley, loc_like, identify_time: datetime, sport_state: str) -> dict:
    return build_customer_payload(project, trolley, loc_like, identify_time, sport_state=sport_state)


def create_push(
    db: Session,
    project: Project,
    trolley: Trolley,
    loc,
    kind: str,
    source: str,
    test: bool,
    sport_state: str,
    identify_time: datetime,
    ref_id: Optional[int] = None,
    force: bool = False,
) -> PushRecord:
    rec = PushRecord(
        project_id=project.id,
        trolley_tz=trolley.tz,
        seat_name=trolley.name,
        line_code=loc.line_code,
        proc_code=loc.proc_code,
        proc_name=loc.proc_name,
        area_code=loc.area_code,
        area_name=getattr(loc, "area_name", "") or "",
        sport_state=sport_db(sport_state),
        source=source,
        kind=kind,
        test=test,
        ref_id=ref_id,
        payload=build_payload(project, trolley, loc, identify_time, sport_state),
        status="pending",
        identify_time=identify_time,
    )
    db.add(rec)
    db.flush()
    if test:
        project.test_made = int(project.test_made or 0) + 1
    deliver(db, project, rec, force=force or source == "manual")
    return rec


def occupy_area(db: Session, project: Project, trolley: Trolley, loc: LatestLocation) -> None:
    if loc.unassigned or not loc.area_code or not loc.line_code:
        return
    if not area_single_on(project):
        return
    line = find_line(project, loc.line_code)
    if not line:
        return
    vacated = resolve_area(project, loc.line_code, loc.proc_code, loc.area_code, loc.proc_name)
    others = assigned_on(
        db, project, loc.line_code, loc.proc_code, loc.area_code, trolley.tz, loc.proc_name
    )
    seen = {trolley.id}
    for other, ot in others:
        squeeze_forward(db, project, line, other, ot, vacated, seen)


def apply_place(
    db: Session,
    project: Project,
    trolley: Trolley,
    line,
    proc,
    area,
    source: str,
    kind: str,
    test: bool,
    sport_state: str,
    identify_time: Optional[datetime] = None,
    write_raw: bool = False,
    hex_data: str = "",
    epc: str = "",
    make_push: bool = True,
) -> LatestLocation:
    when = identify_time or now_utc()
    loc = loc_of(db, project, trolley)
    tgt_idx = proc_index(line, proc.code, proc.name) if line else -1
    cur_idx = proc_index(line, loc.proc_code, loc.proc_name) if line and loc.proc_code else -1
    advancing = tgt_idx >= 0 and (cur_idx < 0 or tgt_idx > cur_idx)
    restarted = False
    if production_restart(loc, line, line.code, proc.code, proc.name):
        begin_production(loc, when)
        restarted = True
    else:
        ensure_cycle_start(db, project, trolley, loc, line, when)
    # 与 RFID 解析一致：新开一轮或向前推进到第 2 道及以后时补前置缺失
    if line and tgt_idx >= 1 and (advancing or restarted):
        reissue_missing_procs(db, project, trolley, loc, line, tgt_idx, when, test=test)
    loc.line_code = line.code
    loc.line_name = line.name
    loc.proc_code = proc.code
    loc.proc_name = proc.name
    loc.area_code = area.code if area else ""
    loc.area_name = area.name if area else ""
    loc.source = source
    loc.kind = kind
    loc.test = test
    loc.unassigned = False
    loc.retry_proc = ""
    loc.sport_state = sport_db(sport_state)
    loc.identify_time = when
    if epc:
        loc.epc = pretty_epc(epc)
    mark_real_proc_visit(loc, proc)
    update_seq_guard(loc, line, proc)
    touch_area_seen(area, when, trolley.tz)
    db.flush()
    occupy_area(db, project, trolley, loc)
    if write_raw:
        from .parse import should_write_raw, touch_report_meta

        store = hex_data or pretty_epc(epc)
        epcs = [epc] if epc else []
        if should_write_raw(db, project, trolley.reader, store, when):
            db.add(
                RawReport(
                    project_id=project.id,
                    device_id=trolley.reader,
                    hex_data=store,
                    epcs=epcs,
                    report_day=when.astimezone(BEIJING).strftime("%Y-%m-%d"),
                    test=test,
                    ts=when,
                )
            )
        touch_report_meta(db, project, trolley.id, epcs, store, when)
    if make_push:
        create_push(db, project, trolley, loc, kind, source, test, sport_state, when)
    return loc


def on_location_updated(db: Session, project: Project, trolley: Trolley, loc: LatestLocation, test: bool = False) -> None:
    """位置变化立刻建「实时上报」；停留期间由 keep_tick 按间隔周期上传。"""
    loc.unassigned = False
    loc.kind = loc.kind or "实时上报"
    loc.source = loc.source or "auto"
    loc.test = test
    when = loc.identify_time or now_utc()
    area = resolve_area(project, loc.line_code, loc.proc_code, loc.area_code, loc.proc_name)
    touch_area_seen(area, when, trolley.tz)
    occupy_area(db, project, trolley, loc)
    state = loc.sport_state or movement_status(when)
    create_push(
        db,
        project,
        trolley,
        loc,
        loc.kind or "实时上报",
        loc.source or "auto",
        test,
        state,
        when,
    )


def assigned_on(
    db: Session,
    project: Project,
    line_code: str,
    proc_code: str,
    area_code: str,
    except_tz: str,
    proc_name: str = "",
):
    stmt = (
        select(LatestLocation, Trolley)
        .join(Trolley, Trolley.id == LatestLocation.trolley_id)
        .where(
            LatestLocation.project_id == project.id,
            LatestLocation.unassigned.is_(False),
            LatestLocation.line_code == line_code,
            LatestLocation.proc_code == proc_code,
            LatestLocation.area_code == area_code,
            Trolley.tz != except_tz,
        )
    )
    if proc_name:
        stmt = stmt.where(LatestLocation.proc_name == proc_name)
    return db.execute(stmt).all()


def pick_area(db: Session, project: Project, line, proc, except_tz: str):
    """返回 (area, evict_loc_trolley_or_None)。单车模式无空闲时挤出停留最久者，由 occupy_area 正向级联。"""
    if not proc or not proc.areas:
        return None, None
    free = []
    occupied = []
    for area in proc.areas:
        rows = assigned_on(db, project, line.code, proc.code, area.code, except_tz, proc.name)
        if not rows:
            free.append(area)
        else:
            loc, t = rows[0]
            occupied.append((area, loc, t, stay_minutes(loc)))
    if free:
        return random.choice(free), None
    if not occupied:
        return None, None
    if not area_single_on(project):
        return proc.areas[0], None
    occupied.sort(key=lambda x: -x[3])
    area, loc, t, _ = occupied[0]
    return area, (loc, t)


def mark_unassigned(loc: LatestLocation, line, retry_proc: str, skip_tick: int, retry_name: str = "") -> None:
    loc.unassigned = True
    loc.area_code = ""
    loc.area_name = ""
    loc.line_code = line.code if line else loc.line_code
    loc.line_name = line.name if line else loc.line_name
    loc.retry_proc = retry_proc
    if retry_proc:
        loc.proc_code = retry_proc
        if retry_name:
            loc.proc_name = retry_name
    loc.skip_tick = skip_tick
    loc.source = "auto"
    loc.kind = "实时上报"
    loc.seq_visited = []
    loc.seq_reissue = {}
    loc.reissue = 0
    loc.cycle_started_at = None


def start_test(db: Session, project: Project) -> dict:
    if not project.lines or not project.trolleys:
        raise ValueError("请先完成映射表配置，再启动测试模式")
    n_lines = len(project.lines)
    det = []
    trolleys = list(project.trolleys)
    for t in trolleys:
        loc = loc_of(db, project, t)
        loc.unassigned = True
        loc.area_code = ""
        loc.proc_code = ""
        loc.skip_tick = -1
        loc.test = True
        loc.retry_proc = ""
    db.flush()
    for i, t in enumerate(trolleys):
        line = project.lines[i % n_lines]
        loc = loc_of(db, project, t)
        loc.line_code = line.code
        loc.line_name = line.name
        loc.test = True
        first = line.procedures[0] if line.procedures else None
        area, evict = pick_area(db, project, line, first, t.tz) if first else (None, None)
        if first and area and not evict:
            begin_production(loc, now_utc())
            loc.unassigned = False
            loc.proc_code = first.code
            loc.proc_name = first.name
            loc.area_code = area.code
            loc.area_name = area.name
            loc.source = "auto"
            loc.kind = "实时上报"
            loc.identify_time = now_utc()
            loc.retry_proc = ""
            touch_area_seen(area, loc.identify_time, t.tz)
            det.append(f"{t.tz} → {line.name}·{first.name}·{area.code}")
        else:
            loc.unassigned = True
            loc.retry_proc = first.code if first else ""
            loc.proc_code = first.code if first else ""
            loc.proc_name = first.name if first else ""
            det.append(f"{t.tz} → {line.name}·未分配（首工序区域已占满，按序等待进入）")
        db.flush()

    project.test_on = True
    project.test_tick = 0
    project.push_enabled = True
    now = now_utc()
    project.test_next_adv = now + timedelta(seconds=adv_sec(project))
    project.test_next_keep = now
    write_log(
        db,
        project.id,
        "信息",
        f"测试模式启动：已打开自动推送，测试数据将上传客户接口（工序推进 {adv_label(project)}，台座保持推送每 10 分钟）；为 {len(trolleys)} 台车分配初始位置（按台车顺序平均分配到各产线）—— "
        + "；".join(det),
    )
    _dbg("test-start", {"pid": project.pid, "trolleys": len(trolleys), "mode": adv_mode(project)}, "A,E", "runtime.py:start_test")
    return {"ok": True, "detail": det}


def stop_test(db: Session, project: Project) -> dict:
    project.test_on = False
    project.test_next_adv = None
    project.test_next_keep = None
    project.keep_next = now_utc() + timedelta(seconds=keep_sec(project))
    write_log(
        db,
        project.id,
        "信息",
        f"测试模式停止：本次共生成 {project.test_made or 0} 条测试推送记录，数据保留可继续核对",
    )
    return {"ok": True, "made": project.test_made or 0}


def clear_test_data(db: Session, project: Project) -> dict:
    if project.test_on:
        stop_test(db, project)
    n_push = db.query(PushRecord).filter(PushRecord.project_id == project.id, PushRecord.test.is_(True)).delete()
    n_raw = db.query(RawReport).filter(RawReport.project_id == project.id, RawReport.test.is_(True)).delete()
    for loc in db.scalars(select(LatestLocation).where(LatestLocation.project_id == project.id)):
        loc.test = False
    project.test_made = 0
    project.test_tick = 0
    write_log(db, project.id, "信息", f"清除测试数据：按「测试」标识删除推送记录 {n_push} 条、原始数据 {n_raw} 条")
    return {"ok": True, "pushes": n_push, "raw": n_raw}


def set_test_speed(db: Session, project: Project, mode: Optional[str] = None, fast: Optional[bool] = None) -> None:
    resolved = normalize_test_adv_mode(mode, fast)
    project.test_adv_mode = resolved
    project.test_fast = resolved == "fast"
    now = now_utc()
    if project.test_on:
        project.test_next_adv = now + timedelta(seconds=adv_sec(project))
        project.test_next_keep = now + timedelta(seconds=keep_sec(project))
    write_log(db, project.id, "信息", f"测试模式节奏：推进 {adv_label(project)} / 保持推送 {keep_label(project)}")


def _simulate_hex(tick: int, epc: str) -> str:
    compact = norm_epc(epc)
    return f"3400{tick % 100:02d}{compact}8A2F00"


def test_tick(db: Session, project: Project) -> None:
    project.test_tick = int(project.test_tick or 0) + 1
    tick = project.test_tick
    trolleys = list(project.trolleys)
    n = 0
    for t in trolleys:
        loc = loc_of(db, project, t)
        if loc.skip_tick == tick:
            continue
        line = find_line(project, loc.line_code) or (project.lines[0] if project.lines else None)
        if not line or not line.procedures:
            continue
        procs = list(line.procedures)
        was_assigned = not loc.unassigned
        if loc.unassigned:
            start = find_proc_named(line, loc.retry_proc or loc.proc_code, loc.proc_name) or procs[0]
            proc, area, evict = pick_free_on_line(db, project, line, t.tz, start)
        else:
            proc = next_proc(line, loc.proc_code, loc.proc_name)
            area, evict = pick_area(db, project, line, proc, t.tz) if proc else (None, None)
        if not proc or not area:
            continue
        if evict and not area_single_on(project):
            evict = None
        if evict:
            db.flush()
        loop = was_assigned and proc is procs[0] and len(procs) > 1
        epc = area_epc(area)
        apply_place(
            db,
            project,
            t,
            line,
            proc,
            area,
            source="auto",
            kind="实时上报",
            test=True,
            sport_state="moving",
            write_raw=True,
            hex_data=_simulate_hex(tick, epc),
            epc=epc,
            make_push=True,
        )
        n += 1
        if loop:
            write_log(
                db,
                project.id,
                "信息",
                f"台车 {t.tz} 已走完 {line.name} 全部工序，回到首工序 {procs[0].name} 重新开始（不跨产线）",
            )
    if n:
        dest = "并排队上传客户接口" if project.push_enabled else "仅保存在本地（自动推送已停止）"
        write_log(db, project.id, "信息", f"测试推进第 {tick} 轮：更新 {n} 台车位置，{dest}")
        _dbg("test-tick", {"pid": project.pid, "tick": tick, "n": n}, "F", "runtime.py:test_tick")


def keep_tick(db: Session, project: Project, test: bool) -> None:
    """按配置间隔，以当前看板位置周期上传（位置变化已有实时上报，此处为后续保持）。

    不刷新区域 last_identify_time：看板「间隔」应反映真实 RFID 识别，
    否则每次周期推送会把有车区域的时间全部刷成同一时刻。
    """
    n = 0
    now = now_utc()
    for t in project.trolleys:
        loc = loc_of(db, project, t)
        if loc.unassigned or not loc.area_code:
            continue
        state_cn = movement_status(loc.identify_time)
        create_push(db, project, t, loc, "保持推送", "auto", bool(test), state_cn, now)
        n += 1
    if n:
        write_log(
            db,
            project.id,
            "成功",
            f"{'测试台座推送' if test else '定时周期推送'}：按当前看板位置上报 {n} 条（间隔 {keep_label(project)}）",
        )
        _dbg("keep-tick", {"pid": project.pid, "n": n, "test": bool(test)}, "F", "runtime.py:keep_tick")


def place_trolley(db: Session, project: Project, tz: str, line_code: str, proc_code: str, area_code: str = "") -> dict:
    trolley = next((x for x in project.trolleys if x.tz == tz), None)
    if not trolley:
        raise ValueError("台车不存在")
    line = find_line(project, line_code)
    if not line:
        raise ValueError("产线或工序不存在")
    proc = None
    area = None
    if area_code:
        for p in line.procedures:
            if proc_code and p.code != proc_code:
                continue
            hit = find_area(p, area_code)
            if hit:
                proc, area = p, hit
                break
    if not proc:
        proc = find_proc(line, proc_code)
    if not proc:
        raise ValueError("产线或工序不存在")
    if not area:
        area = find_area(proc, area_code) if area_code else (proc.areas[0] if proc.areas else None)
    if not area:
        raise ValueError("该工序没有可投放区域")
    apply_place(
        db,
        project,
        trolley,
        line,
        proc,
        area,
        source="manual",
        kind="手动拖拽",
        test=False,
        sport_state="still",
    )
    write_log(
        db,
        project.id,
        "成功",
        f"台车 {trolley.tz} 手动标位 → {line.name}·{proc.name}·{area.name}，已触发推送（来源:manual）",
    )
    return {"ok": True, "tz": trolley.tz, "line": line.code, "proc": proc.code, "area": area.code}


def edit_push(db: Session, project: Project, rec_id: int, proc_code: str, line_code: str, area_code: str, sport_state: str) -> dict:
    rec = db.get(PushRecord, rec_id)
    if not rec or rec.project_id != project.id:
        raise ValueError("推送记录不存在")
    rec.edited = True
    line = find_line(project, line_code) or find_line(project, rec.line_code)
    proc = find_proc(line, proc_code)
    if not line or not proc:
        raise ValueError("产线或工序不存在")
    area = find_area(proc, area_code) if area_code else find_area(proc, rec.area_code)
    if not area and proc.areas:
        area = proc.areas[0]
    trolley = next((x for x in project.trolleys if x.tz == rec.trolley_tz), None)
    if not trolley:
        raise ValueError("台车不存在")
    loc = apply_place(
        db,
        project,
        trolley,
        line,
        proc,
        area,
        source="manual",
        kind="手动编辑",
        test=False,
        sport_state=sport_state,
    )
    # apply_place already created a new push; point ref to original
    newest = last_push(db, project.id, trolley.tz)
    if newest:
        newest.ref_id = rec.id
    write_log(
        db,
        project.id,
        "成功",
        f"推送记录 {rec.id} 人工修改：原记录保留并标记已修改，新增一条手动记录并推送（来源:manual·手动编辑）",
    )
    return {"ok": True, "id": newest.id if newest else None}


def push_one_prepare(db: Session, project: Project, rec_id: int) -> dict:
    rec = db.get(PushRecord, rec_id)
    if not rec or rec.project_id != project.id:
        raise ValueError("推送记录不存在")
    trolley = next((x for x in project.trolleys if x.tz == rec.trolley_tz), None)
    if not trolley:
        raise ValueError("台车不存在")
    loc = loc_of(db, project, trolley)
    now = now_utc()
    if rec.source == "manual":
        state_cn = sport_cn(rec.sport_state)
    else:
        state_cn = movement_status(loc.identify_time or rec.identify_time)
    newest = PushRecord(
        project_id=project.id,
        trolley_tz=rec.trolley_tz,
        seat_name=rec.seat_name,
        line_code=rec.line_code,
        proc_code=rec.proc_code,
        proc_name=rec.proc_name,
        area_code=rec.area_code,
        area_name=rec.area_name or "",
        sport_state=sport_db(state_cn),
        source="manual",
        kind="手动推送",
        test=bool(rec.test),
        ref_id=rec.id,
        payload=build_payload(project, trolley, rec, now, state_cn),
        status="pending",
        identify_time=now,
    )
    db.add(newest)
    db.flush()
    return {
        "id": newest.id,
        "src_id": rec.id,
        "state_cn": state_cn,
        "payload": dict(newest.payload or {}),
        "snap": project_snap(project),
    }


def push_one_finish(db: Session, project: Project, prepared: dict, ok: bool, result: dict) -> dict:
    newest = db.get(PushRecord, prepared["id"])
    if not newest:
        raise ValueError("推送记录不存在")
    apply_deliver_result(db, project, newest, ok, result)
    write_log(
        db,
        project.id,
        "成功" if ok else "失败",
        f"手动推送记录 {prepared['src_id']}：新增序号 {newest.id}（{prepared['state_cn']}）",
    )
    return {
        "ok": ok,
        "id": newest.id,
        "status": newest.status,
        "code": result.get("code"),
        "msg": result.get("msg") or "",
        "httpStatus": result.get("httpStatus"),
    }


def push_one(db: Session, project: Project, rec_id: int) -> dict:
    prepared = push_one_prepare(db, project, rec_id)
    ok, result = post_customer(prepared["snap"], prepared["payload"], attempts=2)
    return push_one_finish(db, project, prepared, ok, result)


def batch_pending_ids(db: Session, project: Project) -> list[int]:
    limit = max(int(project.batch or 20), 1)
    rows = (
        db.scalars(
            select(PushRecord)
            .where(PushRecord.project_id == project.id, PushRecord.status == "pending")
            .order_by(PushRecord.id.asc())
            .limit(limit)
        )
        .all()
    )
    return [r.id for r in rows]


def batch_repush_ids(
    db: Session,
    project: Project,
    start: Optional[datetime] = None,
    end: Optional[datetime] = None,
) -> list[int]:
    stmt = select(PushRecord.id).where(PushRecord.project_id == project.id)
    if start:
        stmt = stmt.where(PushRecord.identify_time >= start)
    if end:
        stmt = stmt.where(PushRecord.identify_time <= end)
    return list(db.scalars(stmt.order_by(PushRecord.id.asc())).all())


def batch_push(db: Session, project: Project) -> dict:
    ids = batch_pending_ids(db, project)
    ok = 0
    for rec_id in ids:
        rec = db.get(PushRecord, rec_id)
        if not rec:
            continue
        success, _ = deliver(db, project, rec, force=True)
        if success:
            ok += 1
    write_log(db, project.id, "成功" if ok == len(ids) else "信息", f"批量推送完成，成功 {ok}/{len(ids)} 台，来源:manual")
    return {"ok": True, "success": ok, "total": len(ids)}


def set_flags(db: Session, project: Project, push: Optional[bool] = None, monitor: Optional[bool] = None) -> None:
    if push is not None:
        project.push_enabled = push
        write_log(db, project.id, "信息", "自动推送已开启，测试/正式记录将上传客户接口" if push else "自动推送已停止，期间数据将积压待批量补推")
        if push:
            pending = (
                db.scalars(
                    select(PushRecord.id)
                    .where(PushRecord.project_id == project.id, PushRecord.status == "pending")
                    .order_by(PushRecord.id.asc())
                    .limit(200)
                )
                .all()
            )
            enqueue_outbound(list(pending))
    if monitor is not None:
        project.monitor_enabled = monitor
        write_log(db, project.id, "信息", "文件夹监测已启动" if monitor else "文件夹监测已停止")


def merge_rows(rows: list[PushRecord]) -> list[PushRecord]:
    """同台车同位置连续相同记录合并为一条（保留每段连续中最新的那条）。"""
    out: list[PushRecord] = []
    prev: Optional[str] = None
    for r in rows:
        key = f"{r.trolley_tz}|{r.line_code}|{r.proc_code}|{r.area_code}"
        if key == prev:
            continue
        prev = key
        out.append(r)
    return out


def list_pushes(
    db: Session,
    project: Project,
    q: str = "",
    merge: bool = False,
    tz: str = "",
    line: str = "",
    area: str = "",
    pc: str = "",
    start: Optional[datetime] = None,
    end: Optional[datetime] = None,
    page: int = 1,
    page_size: int = 200,
    paginate: bool = True,
) -> tuple[list[PushRecord], int]:
    stmt = select(PushRecord).where(PushRecord.project_id == project.id)
    if tz:
        stmt = stmt.where(PushRecord.trolley_tz == tz)
    if line:
        stmt = stmt.where(PushRecord.line_code == line)
    if area:
        stmt = stmt.where(PushRecord.area_code == area)
    if pc:
        stmt = stmt.where(PushRecord.proc_code == pc)
    if start is not None:
        stmt = stmt.where(PushRecord.identify_time >= start)
    if end is not None:
        stmt = stmt.where(PushRecord.identify_time <= end)
    rows = db.scalars(stmt.order_by(PushRecord.id.desc())).all()
    if q:
        key = q.lower()
        rows = [
            r
            for r in rows
            if key
            in " ".join(
                [
                    r.proc_name or "",
                    r.proc_code or "",
                    r.trolley_tz or "",
                    r.seat_name or "",
                    r.line_code or "",
                    r.area_code or "",
                    r.area_name or "",
                    sport_cn(r.sport_state),
                    src_cn(r.source),
                    r.kind or "",
                ]
            ).lower()
        ]
    if merge:
        rows = merge_rows(rows)
    total = len(rows)
    if not paginate:
        return rows, total
    size = min(200, max(1, int(page_size or 200)))
    pg = max(1, int(page or 1))
    start_i = (pg - 1) * size
    return rows[start_i : start_i + size], total


def push_out(r: PushRecord) -> dict:
    return {
        "id": r.id,
        "no": r.id,
        "pc": r.proc_code,
        "pn": r.proc_name,
        "tz": r.trolley_tz,
        "seat": r.seat_name,
        "line": r.line_code,
        "area": r.area_code,
        "areaName": r.area_name,
        "state": sport_cn(r.sport_state),
        "time": fmt_local(r.identify_time),
        "src": src_cn(r.source),
        "k": r.kind or ("手动编辑" if r.source == "manual" else "实时上报"),
        "test": bool(r.test),
        "edited": bool(r.edited),
        "status": r.status,
        "refId": r.ref_id,
    }


def board_payload(db: Session, project: Project) -> dict:
    now = now_utc()
    locs = {
        loc.trolley_id: loc
        for loc in db.scalars(select(LatestLocation).where(LatestLocation.project_id == project.id)).all()
    }
    cards = []
    online = 0
    for t in project.trolleys:
        loc = locs.get(t.id)
        mins = stay_minutes(loc, now) if loc else 999
        on = bool(loc and loc.identify_time and (now - aware(loc.identify_time)).total_seconds() <= offline_minutes(project) * 60)
        if on:
            online += 1
        unassigned = True
        if loc and not loc.unassigned and loc.area_code and loc.proc_code:
            unassigned = False
        line_code = (loc.line_code if loc and loc.line_code else "") or (project.lines[0].code if project.lines else "")
        cards.append(
            {
                "tz": t.tz,
                "name": t.name,
                "reader": t.reader,
                "lineCode": line_code,
                "lineName": loc.line_name if loc else "",
                "procCode": "" if unassigned else (loc.proc_code if loc else ""),
                "procName": loc.proc_name if loc else "",
                "areaCode": "" if unassigned else (loc.area_code if loc else ""),
                "areaName": loc.area_name if loc else "",
                "mins": mins if loc and loc.identify_time else None,
                "agoSec": (
                    max(0, int((now - aware(loc.identify_time)).total_seconds()))
                    if loc and loc.identify_time
                    else None
                ),
                "online": on,
                "unassigned": unassigned,
                "test": bool(loc.test) if loc else False,
                "reissue": loc.reissue if loc else 0,
                "src": "手动" if loc and loc.source == "manual" else ("待标位" if unassigned else "自动"),
                "kind": loc.kind if loc else "",
                "last": fmt_local(loc.identify_time) if loc else "—",
            }
        )
    area_seen = {}
    for line in project.lines:
        for proc in line.procedures:
            # 工序级连续补发：取该工序下各区域最大值，保证每个区域都能显示
            proc_reissue = 0
            for area in proc.areas:
                proc_reissue = max(proc_reissue, int(getattr(area, "reissue_count", None) or 0))
            for area in proc.areas:
                when = aware(getattr(area, "last_identify_time", None))
                key = f"{line.code}|{proc.code}|{proc.name}|{area.code}"
                area_seen[key] = {
                    "last": fmt_local(when) if when else "—",
                    "agoSec": max(0, int((now - when).total_seconds())) if when else None,
                    "tz": getattr(area, "last_tz", None) or "",
                    "reissue": proc_reissue,
                }
    procs = sum(len(l.procedures) for l in project.lines)
    areas = sum(len(pr.areas) for l in project.lines for pr in l.procedures)
    test_recs = db.scalar(
        select(func.count(PushRecord.id)).where(PushRecord.project_id == project.id, PushRecord.test.is_(True))
    ) or 0
    return {
        "push": project.push_enabled,
        "monitor": project.monitor_enabled,
        "offlineMin": int(offline_minutes(project)),
        "resendMax": max(1, int(getattr(project, "resend_max", None) or 10)),
        "ready": bool(project.lines and project.trolleys),
        "tplCustom": project.tpl_custom,
        "trolleys": cards,
        "areaSeen": area_seen,
        "stats": {
            "lines": len(project.lines),
            "procs": procs,
            "areas": areas,
            "online": online,
            "stale": len(cards) - online,
            "total": len(cards),
        },
        "test": {
            "on": project.test_on,
            "fast": adv_mode(project) == "fast",
            "mode": adv_mode(project),
            "tick": project.test_tick or 0,
            "made": project.test_made or 0,
            "recs": int(test_recs),
            "advLabel": adv_label(project),
            "keepLabel": keep_label(project),
        },
    }


def _empty_raw_tag() -> dict:
    return {
        "epc": "",
        "tagNo": "",
        "lineCode": "",
        "lineName": "",
        "procCode": "",
        "procName": "",
        "areaCode": "",
        "areaName": "",
    }


def resolve_raw_tags(project: Project, db: Session, hex_data: str = "", epcs: Optional[list] = None) -> list[dict]:
    """一条 HEX 里的每个标签都解析成 EPC + 标签编号 + 产线/工序/区域。"""
    from ..services.cache import get_cache, lookup_epc
    from .parse import extract_epcs

    cache = get_cache(db, project)
    candidates = extract_epcs(hex_data or "", [str(x) for x in (epcs or []) if x])
    tags = []
    for e in candidates:
        pretty = pretty_epc(e) or e
        found = lookup_epc(cache, e)
        if not found:
            tags.append({**_empty_raw_tag(), "epc": pretty})
            continue
        tags.append(
            {
                "epc": pretty,
                "tagNo": found.tag_no or "",
                "lineCode": found.line_code,
                "lineName": found.line_name,
                "procCode": found.proc_code,
                "procName": found.proc_name,
                "areaCode": found.area_code,
                "areaName": found.area_name,
            }
        )
    return tags


def resolve_raw_place(project: Project, db: Session, hex_data: str = "", epcs: Optional[list] = None) -> dict:
    """用映射表把原始 HEX / EPC 解析为产线·工序·区域。多标签全部放在 tags。"""
    tags = resolve_raw_tags(project, db, hex_data, epcs)
    hit = next((t for t in tags if t["lineCode"] or t["procCode"] or t["areaCode"]), None)
    base = dict(hit or (tags[0] if tags else _empty_raw_tag()))
    if not base["epc"] and epcs:
        base["epc"] = pretty_epc(str(epcs[-1])) or str(epcs[-1])
    base["tags"] = tags
    return base


def _raw_record(report: RawReport, meta: dict, place: dict) -> dict:
    tags = place.get("tags") or []
    return {
        "id": report.id,
        "reader": report.device_id,
        "tz": meta["tz"],
        "seat": meta["seat"],
        "time": fmt_local(report.ts, ms=True),
        "test": bool(report.test),
        "hex": report.hex_data or "",
        "tags": [
            {
                "pc": t.get("procCode") or "",
                "pn": t.get("procName") or "",
                "line": t.get("lineCode") or "",
                "lineName": t.get("lineName") or "",
                "area": t.get("areaCode") or "",
                "areaName": t.get("areaName") or "",
                "epc": t.get("epc") or "",
                "tagNo": t.get("tagNo") or "",
            }
            for t in tags
        ],
    }


def _raw_visible_tags(rec: dict, line: str, area: str, pc: str) -> list[dict]:
    tags = [
        t
        for t in (rec.get("tags") or [])
        if (not pc or t.get("pc") == pc) and (not line or t.get("line") == line) and (not area or t.get("area") == area)
    ]
    out = []
    seen = set()
    for t in tags:
        key = (t.get("pn"), t.get("pc"), t.get("line"), t.get("lineName"), t.get("area"), t.get("areaName"))
        if key in seen:
            continue
        seen.add(key)
        out.append(t)
    return out


def _raw_record_matches(rec: dict, qn: str, tz: str, line: str, area: str, pc: str) -> bool:
    if tz and rec.get("tz") != tz:
        return False
    tags = rec.get("tags") or [{}]
    if not any((not pc or t.get("pc") == pc) and (not line or t.get("line") == line) and (not area or t.get("area") == area) for t in tags):
        return False
    if not qn:
        return True
    hay = " ".join(
        [
            rec.get("reader") or "",
            rec.get("tz") or "",
            rec.get("seat") or "",
            rec.get("time") or "",
            rec.get("hex") or "",
            " ".join(
                " ".join(
                    [
                        t.get("pc") or "",
                        t.get("pn") or "",
                        t.get("line") or "",
                        t.get("lineName") or "",
                        t.get("area") or "",
                        t.get("areaName") or "",
                        t.get("epc") or "",
                        t.get("tagNo") or "",
                    ]
                )
                for t in (rec.get("tags") or [])
            ),
        ]
    ).upper()
    return qn in hay


def _tag_mapped(tag: dict) -> bool:
    return bool(tag.get("pc") or tag.get("pn") or tag.get("line") or tag.get("area") or (tag.get("areaName") or "").strip())


def _raw_place_text(tags: list[dict], kind: str) -> str:
    if not tags:
        return "未匹配映射"
    lines = []
    for t in tags:
        if kind == "pc":
            lines.append(f"{t.get('pn') or '—'} {t.get('pc')}".strip() if t.get("pn") or t.get("pc") else "未匹配映射")
        elif kind == "line":
            lines.append(t.get("line") or "未匹配映射")
        else:
            lines.append((t.get("areaName") or "").strip() or (t.get("area") or "未匹配映射"))
    return "\n".join(lines)


def raw_export_rows(
    db: Session,
    project: Project,
    *,
    record_from: str = "",
    record_to: str = "",
    pick_day: str = "",
    q: str = "",
    tz: str = "",
    line: str = "",
    area: str = "",
    pc: str = "",
    merge: bool = False,
    hide_unmatched: bool = False,
) -> list[list]:
    """All table rows for the active filters. Not limited to the on-screen page or the preview cap."""
    days = _raw_record_days(pick_day, pick_day) or _raw_record_days(record_from, record_to)
    devices = {t.reader: {"id": t.reader, "tz": t.tz, "seat": t.name} for t in project.trolleys}
    reports: list[RawReport] = []
    for report_day in days:
        reports.extend(
            db.scalars(
                select(RawReport)
                .where(RawReport.project_id == project.id, RawReport.report_day == report_day)
                .order_by(RawReport.ts.desc())
            ).all()
        )
    reports.sort(key=lambda row: row.ts.isoformat() if row.ts else "", reverse=True)
    qn = (q or "").upper()
    matched = []
    for report in reports:
        meta = devices.get(report.device_id) or {"id": report.device_id, "tz": "—", "seat": "未绑定台车"}
        rec = _raw_record(report, meta, resolve_raw_place(project, db, report.hex_data or "", report.epcs))
        if not _raw_record_matches(rec, qn, tz, line, area, pc):
            continue
        if hide_unmatched and not any(_tag_mapped(t) for t in _raw_visible_tags(rec, line, area, pc)):
            continue
        matched.append(rec)
    if merge:
        kept = []
        prev = None
        for rec in matched:
            places = [t for t in _raw_visible_tags(rec, line, area, pc) if not hide_unmatched or _tag_mapped(t)]
            key = rec.get("tz") or ""
            key += "|" + "||".join(f"{t.get('pc') or ''}:{t.get('line') or ''}:{t.get('area') or ''}" for t in places)
            if key == prev:
                continue
            prev = key
            kept.append(rec)
        matched = kept
    rows = []
    for i, rec in enumerate(matched, start=1):
        places = [t for t in _raw_visible_tags(rec, line, area, pc) if not hide_unmatched or _tag_mapped(t)]
        rows.append(
            [
                rec.get("tz") or "",
                rec.get("seat") or "",
                i,
                _raw_place_text(places, "pc"),
                _raw_place_text(places, "line"),
                _raw_place_text(places, "area"),
                rec.get("time") or "",
                rec.get("hex") or "",
            ]
        )
    return rows


_RAW_RANGE_DAYS = 31


def _raw_record_days(start_day: str, end_day: str) -> list[str]:
    """Inclusive calendar days for the table. A wide range keeps the latest month so earlier days are still queried one by one."""

    def parse(value: str):
        text = (value or "").strip()
        if len(text) < 10:
            return None
        try:
            return datetime.strptime(text[:10], "%Y-%m-%d").date()
        except ValueError:
            return None

    start = parse(start_day)
    end = parse(end_day)
    if start is None and end is None:
        return []
    if start is None:
        start = end
    if end is None:
        end = start
    if end < start:
        start, end = end, start
    if (end - start).days > _RAW_RANGE_DAYS:
        start = end - timedelta(days=_RAW_RANGE_DAYS)
    days = []
    cur = start
    while cur <= end:
        days.append(cur.isoformat())
        cur += timedelta(days=1)
    return days


def raw_payload(
    db: Session,
    project: Project,
    day: str = "",
    q: str = "",
    record_from: str = "",
    record_to: str = "",
) -> dict:
    now = now_utc()
    today = now.astimezone(BEIJING).strftime("%Y-%m-%d")
    qn = (q or "").upper()
    place_cache: dict[tuple, dict] = {}

    def cached_place(hex_data: str, epcs) -> dict:
        key = (hex_data or "", tuple(str(item) for item in (epcs or [])))
        hit = place_cache.get(key)
        if hit is None:
            hit = resolve_raw_place(project, db, hex_data or "", epcs)
            place_cache[key] = hit
        return hit

    devices = {}
    for t in project.trolleys:
        devices[t.reader] = {"id": t.reader, "tz": t.tz, "seat": t.name}
    stmt = select(RawReport).where(RawReport.project_id == project.id)
    if day:
        stmt = stmt.where(RawReport.report_day == day)
    rows = db.scalars(stmt.order_by(RawReport.ts.desc()).limit(5000)).all()
    latest = {}
    counts = {}
    last_ts = {}
    places = {}
    records = []
    for r in rows:
        counts[r.device_id] = counts.get(r.device_id, 0) + 1
        if r.device_id not in latest:
            latest[r.device_id] = r
            last_ts[r.device_id] = r.ts
        if r.device_id not in devices:
            devices[r.device_id] = {"id": r.device_id, "tz": "—", "seat": "未绑定台车"}
        place = cached_place(r.hex_data or "", r.epcs)
        places[r.id] = place
    card_readers = set(devices)
    start_day = (record_from or "").strip()
    end_day = (record_to or "").strip()
    range_days = _raw_record_days(start_day, end_day)
    if not range_days and day:
        range_days = _raw_record_days(day, day)
    record_rows: list[RawReport] = []
    if range_days:
        for report_day in range_days:
            record_rows.extend(
                db.scalars(
                    select(RawReport)
                    .where(RawReport.project_id == project.id, RawReport.report_day == report_day)
                    .order_by(RawReport.ts.desc())
                ).all()
            )
        record_rows.sort(key=lambda row: row.ts.isoformat() if row.ts else "", reverse=True)
    else:
        record_rows = db.scalars(
            select(RawReport).where(RawReport.project_id == project.id).order_by(RawReport.ts.desc())
        ).all()
    for r in record_rows:
        if r.device_id not in devices:
            devices[r.device_id] = {"id": r.device_id, "tz": "—", "seat": "未绑定台车"}
        place = places.get(r.id) or cached_place(r.hex_data or "", r.epcs)
        records.append(_raw_record(r, devices[r.device_id], place))
    window = timedelta(minutes=offline_minutes(project))
    cards = []
    act = 0
    for did, meta in devices.items():
        if did not in card_readers:
            continue
        last = latest.get(did)
        ts = last_ts.get(did)
        active = bool(ts and (now - aware(ts)) <= window)
        if active:
            act += 1
        hex_data = last.hex_data if last else ""
        place = places.get(last.id) if last else {
            **_empty_raw_tag(),
            "tags": [],
        }
        tags = place.get("tags") or []
        epc = place.get("epc") or ""
        item = {
            "id": did,
            "tz": meta["tz"],
            "seat": meta["seat"],
            "on": active,
            "hex": hex_data,
            "epc": epc,
            "tagNo": place.get("tagNo") or "",
            "tags": tags,
            "lineCode": place.get("lineCode") or "",
            "lineName": place.get("lineName") or "",
            "procCode": place.get("procCode") or "",
            "procName": place.get("procName") or "",
            "areaCode": place.get("areaCode") or "",
            "areaName": place.get("areaName") or "",
            "n": counts.get(did, 0),
            "last": fmt_local(ts, ms=True) if ts else "—",
            "test": bool(last.test) if last else False,
        }
        hay = " ".join(
            [
                did,
                epc or "",
                item["tagNo"],
                hex_data,
                " ".join(
                    " ".join(
                        [
                            t.get("epc") or "",
                            t.get("tagNo") or "",
                            t.get("lineCode") or "",
                            t.get("lineName") or "",
                            t.get("procCode") or "",
                            t.get("procName") or "",
                            t.get("areaCode") or "",
                            t.get("areaName") or "",
                        ]
                    )
                    for t in tags
                ),
                item["lineCode"],
                item["lineName"],
                item["procCode"],
                item["procName"],
                item["areaCode"],
                item["areaName"],
                meta["tz"],
                meta["seat"],
            ]
        ).upper()
        if qn and qn not in hay:
            continue
        cards.append(item)
    if qn:
        kept = []
        for rec in records:
            hay = " ".join(
                [
                    rec["reader"],
                    rec["tz"],
                    rec["seat"],
                    rec["time"],
                    rec["hex"],
                    " ".join(
                        " ".join(
                            [
                                t["pc"],
                                t["pn"],
                                t["line"],
                                t["lineName"],
                                t["area"],
                                t["areaName"],
                                t["epc"],
                                t["tagNo"],
                            ]
                        )
                        for t in rec["tags"]
                    ),
                ]
            ).upper()
            if qn in hay:
                kept.append(rec)
        records = kept
    for rec in records:
        rec["hex"] = ""
    total = db.scalar(select(func.count(RawReport.id)).where(RawReport.project_id == project.id)) or 0
    today_n = db.scalar(
        select(func.count(RawReport.id)).where(RawReport.project_id == project.id, RawReport.report_day == today)
    ) or 0
    day_n = total
    if day:
        day_n = db.scalar(
            select(func.count(RawReport.id)).where(RawReport.project_id == project.id, RawReport.report_day == day)
        ) or 0
    return {
        "day": day or today,
        "today": today,
        "stats": {
            "active": act,
            "inactive": max(0, len(devices) - act),
            "total": int(day_n if day else total),
            "today": int(today_n),
        },
        "devices": cards,
        "records": records,
    }


def raw_device(db: Session, project: Project, device_id: str, day: str = "") -> dict:
    stmt = select(RawReport).where(RawReport.project_id == project.id, RawReport.device_id == device_id)
    if day:
        stmt = stmt.where(RawReport.report_day == day)
    rows = db.scalars(stmt.order_by(RawReport.ts.desc()).limit(800)).all()
    trolley = next((t for t in project.trolleys if t.reader == device_id), None)
    items = []
    for i, r in enumerate(rows, start=1):
        place = resolve_raw_place(project, db, r.hex_data or "", r.epcs)
        items.append(
            {
                "no": i,
                "ts": fmt_local(r.ts, ms=True),
                "hex": r.hex_data,
                "epc": place.get("epc") or "",
                "tagNo": place.get("tagNo") or "",
                "tags": place.get("tags") or [],
                "lineCode": place.get("lineCode") or "",
                "lineName": place.get("lineName") or "",
                "procCode": place.get("procCode") or "",
                "procName": place.get("procName") or "",
                "areaCode": place.get("areaCode") or "",
                "areaName": place.get("areaName") or "",
                "test": bool(r.test),
            }
        )
    last = rows[0] if rows else None
    last_place = resolve_raw_place(project, db, last.hex_data or "", last.epcs) if last else {**_empty_raw_tag(), "tags": []}
    epc = last_place.get("epc") or ""
    return {
        "id": device_id,
        "tz": trolley.tz if trolley else "—",
        "seat": trolley.name if trolley else "未绑定台车",
        "on": bool(last and (now_utc() - aware(last.ts)) <= timedelta(minutes=offline_minutes(project))),
        "epc": epc,
        "tagNo": last_place.get("tagNo") or "",
        "tags": last_place.get("tags") or [],
        "lineCode": last_place.get("lineCode") or "",
        "lineName": last_place.get("lineName") or "",
        "procCode": last_place.get("procCode") or "",
        "procName": last_place.get("procName") or "",
        "areaCode": last_place.get("areaCode") or "",
        "areaName": last_place.get("areaName") or "",
        "n": len(items),
        "items": items,
    }


def purge_logs(db: Session, project: Project) -> None:
    days = max(int(project.log_clean or 30), 1)
    cutoff = now_utc() - timedelta(days=days)
    db.query(SysLog).filter(SysLog.project_id == project.id, SysLog.created_at < cutoff).delete()


def list_logs(db: Session, project: Project, q: str = "") -> dict:
    purge_logs(db, project)
    rows = db.scalars(select(SysLog).where(SysLog.project_id == project.id).order_by(SysLog.id.desc()).limit(800)).all()
    if q:
        key = q.lower()
        rows = [r for r in rows if key in f"{r.level} {r.message} {fmt_local(r.created_at)}".lower()]
    fail = db.scalar(
        select(func.count(SysLog.id)).where(SysLog.project_id == project.id, SysLog.level == "失败")
    ) or 0
    total = db.scalar(select(func.count(SysLog.id)).where(SysLog.project_id == project.id)) or 0
    return {
        "stats": {"total": int(total), "ok": int(total) - int(fail), "fail": int(fail), "logClean": project.log_clean or 30},
        "items": [
            {"id": r.id, "no": r.id, "time": fmt_local(r.created_at), "type": r.level, "msg": r.message} for r in rows
        ],
    }


def clear_logs(db: Session, project: Project) -> None:
    db.query(SysLog).filter(SysLog.project_id == project.id).delete()


def add_calendar_months(dt: datetime, months: int) -> datetime:
    y = dt.year
    m = dt.month + months
    while m > 12:
        y += 1
        m -= 12
    while m < 1:
        y -= 1
        m += 12
    leap = y % 4 == 0 and (y % 100 != 0 or y % 400 == 0)
    dim = [31, 29 if leap else 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31][m - 1]
    return dt.replace(year=y, month=m, day=min(dt.day, dim))


_CLEAN_AT = 0.0


def cleanup_retention(db: Session, project: Project) -> None:
    now = now_utc()
    raw_m = max(int(getattr(project, "raw_keep_month", 1) or 1), 1)
    push_m = max(int(getattr(project, "push_keep_month", 1) or 1), 1)
    raw_cut = add_calendar_months(now, -raw_m)
    push_cut = add_calendar_months(now, -push_m)
    db.query(RawReport).filter(RawReport.project_id == project.id, RawReport.ts < raw_cut).delete(
        synchronize_session=False
    )
    db.query(PushRecord).filter(PushRecord.project_id == project.id, PushRecord.identify_time < push_cut).delete(
        synchronize_session=False
    )


def maybe_cleanup_all(db: Session, projects: list[Project]) -> bool:
    global _CLEAN_AT
    import time as _time

    now = _time.monotonic()
    if now - _CLEAN_AT < 600:
        return False
    _CLEAN_AT = now
    for project in projects:
        try:
            cleanup_retention(db, project)
        except Exception:
            continue
    return True


def asset_details(db: Session, project: Project) -> dict:
    now = now_utc()
    days = max(int(getattr(project, "inactive_days", 30) or 30), 1)
    cutoff = now - timedelta(days=days)
    locs = {
        loc.trolley_id: loc
        for loc in db.scalars(select(LatestLocation).where(LatestLocation.project_id == project.id)).all()
    }

    def stamp(dt: Optional[datetime], never: str) -> tuple[str, str]:
        if not dt:
            return never, "从未上报" if "上报" in never else "从未读取"
        when = aware(dt)
        text = fmt_local(when)
        if when and when < cutoff:
            return text, "可能存在异常"
        return text, "正常"

    trolleys = []
    for t in project.trolleys:
        loc = locs.get(t.id)
        last = getattr(t, "last_report_time", None) or (loc.identify_time if loc else None)
        last_text, status = stamp(last, "— / 从未上报")
        trolleys.append(
            {
                "tz": t.tz,
                "name": t.name,
                "reader": t.reader,
                "last": last_text,
                "status": status,
                "abnormal": status == "可能存在异常",
                "never": status == "从未上报",
            }
        )
    tags = []
    for line in project.lines:
        for proc in line.procedures:
            for area in proc.areas:
                for tag in area.tag_nos:
                    epcs = list(tag.epcs or [])
                    if not epcs:
                        tags.append(
                            {
                                "tagNo": tag.no,
                                "epc": "—",
                                "line": f"{line.name}（{line.code}）",
                                "proc": f"{proc.name}（{proc.code}）",
                                "area": f"{area.name}（{area.code}）",
                                "last": "— / 从未读取",
                                "hex": "—",
                                "status": "从未读取",
                                "abnormal": False,
                                "never": True,
                            }
                        )
                        continue
                    for epc in epcs:
                        last_text, status = stamp(getattr(epc, "last_read_time", None), "— / 从未读取")
                        if status == "从未上报":
                            status = "从未读取"
                        tags.append(
                            {
                                "tagNo": tag.no,
                                "epc": epc.epc_raw or pretty_epc(epc.epc_norm),
                                "line": f"{line.name}（{line.code}）",
                                "proc": f"{proc.name}（{proc.code}）",
                                "area": f"{area.name}（{area.code}）",
                                "last": last_text,
                                "hex": epc.last_hex or "—",
                                "status": status,
                                "abnormal": status == "可能存在异常",
                                "never": status == "从未读取",
                            }
                        )
    return {"trolleys": trolleys, "tags": tags, "inactiveDays": days}


def tick_all(db: Session) -> bool:
    now = now_utc()
    t0 = now
    did = 0
    dirty = False
    rows = db.scalars(select(Project)).all()
    if maybe_cleanup_all(db, rows):
        dirty = True
    for stub in rows:
        due_adv = bool(stub.test_on and stub.test_next_adv and now >= aware(stub.test_next_adv))
        due_keep_test = bool(stub.test_on and stub.test_next_keep and now >= aware(stub.test_next_keep))
        due_keep_prod = bool(not stub.test_on and stub.keep_next and now >= aware(stub.keep_next))
        if not stub.test_on and not stub.keep_next:
            stub.keep_next = now + timedelta(seconds=keep_sec(stub))
            dirty = True
            continue
        if not (due_adv or due_keep_test or due_keep_prod):
            continue
        p = load_project(db, stub.pid)
        if not p:
            continue
        did += 1
        dirty = True
        with defer_outbound():
            if due_adv:
                test_tick(db, p)
                p.test_next_adv = now_utc() + timedelta(seconds=adv_sec(p))
            if due_keep_test:
                keep_tick(db, p, test=True)
                p.test_next_keep = now_utc() + timedelta(seconds=keep_sec(p))
            if due_keep_prod:
                keep_tick(db, p, test=False)
                p.keep_next = now_utc() + timedelta(seconds=keep_sec(p))
        _dbg(
            "tick-work",
            {
                "pid": stub.pid,
                "dueAdv": due_adv,
                "dueKeepTest": due_keep_test,
                "dueKeepProd": due_keep_prod,
                "testOn": bool(stub.test_on),
                "ms": int((now_utc() - t0).total_seconds() * 1000),
                "jobs": did,
            },
            "F",
            "runtime.py:tick_all",
        )
    return dirty
