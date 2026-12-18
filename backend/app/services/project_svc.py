from __future__ import annotations

import secrets
from datetime import datetime, timedelta, timezone

BEIJING = timezone(timedelta(hours=8))

from sqlalchemy import func, select
from sqlalchemy.orm import Session, selectinload

from ..models import Area, Epc, LatestLocation, Line, Procedure, Project, SysLog, TagNo, Trolley
from ..schemas import (
    ALL_FIELDS,
    DEFAULT_FIELDS,
    DEFAULT_TPL,
    AreaOut,
    CfgOut,
    LineOut,
    ProcOut,
    ProjectListItem,
    ProjectOut,
    TemplateOut,
    TrolleyOut,
)
from .normalize import norm_epc, pretty_epc, norm_reader_id


def write_log(db: Session, project_id: int | None, level: str, message: str) -> None:
    db.add(SysLog(project_id=project_id, level=level, message=message))


def new_ingest_token() -> str:
    return secrets.token_urlsafe(24)


def _mask_token(token: str) -> str:
    if not token or len(token) < 8:
        return "••••"
    return token[:4] + "••••" + token[-4:]


def load_project(db: Session, pid: str) -> Project | None:
    return (
        db.execute(
            select(Project)
            .options(
                selectinload(Project.lines)
                .selectinload(Line.procedures)
                .selectinload(Procedure.areas)
                .selectinload(Area.tag_nos)
                .selectinload(TagNo.epcs),
                selectinload(Project.trolleys),
                selectinload(Project.epcs),
            )
            .where(Project.pid == pid)
        )
        .scalar_one_or_none()
    )


def project_to_tree(p: Project) -> tuple[list[LineOut], dict[str, list[str]]]:
    tag_nos: dict[str, list[str]] = {}
    lines: list[LineOut] = []
    for line in sorted(p.lines, key=lambda x: x.sort_order):
        procs = []
        for proc in sorted(line.procedures, key=lambda x: x.sort_order):
            areas = []
            for area in sorted(proc.areas, key=lambda x: x.sort_order):
                nos = []
                epc_display = []
                for tag in sorted(area.tag_nos, key=lambda x: x.sort_order):
                    nos.append(tag.no)
                    vals = [e.epc_raw or pretty_epc(e.epc_norm) for e in tag.epcs]
                    tag_nos[tag.no] = vals
                    epc_display.extend(vals)
                areas.append(AreaOut(id=area.code, name=area.name, nos=nos, epcs=epc_display))
            procs.append(ProcOut(code=proc.code, name=proc.name, order=proc.sort_order, areas=areas))
        lines.append(LineOut(id=line.code, name=line.name, procs=procs))
    return lines, tag_nos


def count_online(db: Session, project_id: int, offline_hours: float) -> int:
    minutes = max(offline_hours, 0) * 60
    from datetime import timedelta

    since = datetime.now(timezone.utc) - timedelta(minutes=minutes or 30)
    n = db.scalar(
        select(func.count(LatestLocation.id)).where(
            LatestLocation.project_id == project_id,
            LatestLocation.identify_time >= since,
        )
    )
    return int(n or 0)


def is_ready(p: Project) -> bool:
    if not p.pid or not p.name or not p.folder:
        return False
    if not p.trolleys:
        return False
    has_area = any(a for line in p.lines for proc in line.procedures for a in proc.areas)
    has_epc = bool(p.epcs)
    return has_area and has_epc


def last_push_text(db: Session, project_id: int) -> str:
    loc = db.scalar(
        select(LatestLocation)
        .where(LatestLocation.project_id == project_id)
        .order_by(LatestLocation.updated_at.desc())
        .limit(1)
    )
    if not loc or not loc.updated_at:
        return "—"
    dt = loc.updated_at
    # SQLite 常存成无时区的 UTC；先按 UTC 解析，再转北京时间显示
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(BEIJING).strftime("%Y-%m-%d %H:%M")


def to_out(db: Session, p: Project, ingest_once: str | None = None) -> ProjectOut:
    lines, tag_nos = project_to_tree(p)
    cfg = CfgOut(
        pid=p.pid,
        name=p.name,
        folder=p.folder,
        backup=p.backup,
        scan=p.scan,
        stable=p.stable,
        offline=p.offline,
        batch=p.batch,
        resendMax=p.resend_max,
        reissueAfterSec=max(int(getattr(p, "reissue_after_sec", 10) or 10), 0),
        reissueBeforeSec=max(int(getattr(p, "reissue_before_sec", 10) or 10), 0),
        retry=p.retry,
        logClean=p.log_clean,
        keepSec=int(p.keep_sec or 600),
        areaSingle=bool(getattr(p, "area_single", True)),
        rawKeepMonth=max(int(getattr(p, "raw_keep_month", 1) or 1), 1),
        pushKeepMonth=max(int(getattr(p, "push_keep_month", 1) or 1), 1),
        hexAggMin=max(int(getattr(p, "hex_agg_min", 0) or 0), 0),
        inactiveDays=max(int(getattr(p, "inactive_days", 30) or 1), 1),
        appId=p.app_id,
        appSecret="••••••••" if p.app_secret else "",
        tokenUrl=p.token_url,
        pushUrl=p.push_url,
        ingestTokenMasked=_mask_token(p.ingest_token),
    )
    return ProjectOut(
        pid=p.pid,
        name=p.name,
        cfg=cfg,
        lines=lines,
        trolleys=[TrolleyOut(tz=t.tz, name=t.name, reader=t.reader) for t in p.trolleys],
        tagNos=tag_nos,
        tpl=TemplateOut(fields=p.tpl_fields or DEFAULT_FIELDS, json=p.tpl_json or DEFAULT_TPL, custom=p.tpl_custom),
        push=p.push_enabled,
        monitor=p.monitor_enabled,
        lastPush=last_push_text(db, p.id),
        online=count_online(db, p.id, p.offline),
        ready=is_ready(p),
        ingestTokenOnce=ingest_once,
        updatedAt=getattr(p, "updated_at", None),
    )


def to_list_item(db: Session, p: Project) -> ProjectListItem:
    areas = sum(len(proc.areas) for line in p.lines for proc in line.procedures)
    return ProjectListItem(
        pid=p.pid,
        name=p.name,
        lines=len(p.lines),
        areas=areas,
        trolleys=len(p.trolleys),
        online=count_online(db, p.id, p.offline),
        lastPush=last_push_text(db, p.id),
        push=p.push_enabled,
        ready=is_ready(p),
    )


def replace_mapping(db: Session, p: Project, lines: list[dict], tag_nos: dict[str, list[str]]) -> None:
    seen_epc: set[str] = set()
    db.query(Epc).filter(Epc.project_id == p.id).delete()
    for line in list(p.lines):
        db.delete(line)
    db.flush()
    for i, line in enumerate(lines):
        ln = Line(code=line["id"], name=line["name"], sort_order=i + 1)
        p.lines.append(ln)
        db.flush()
        for j, proc in enumerate(line.get("procs") or []):
            pr = Procedure(code=proc["code"], name=proc["name"], sort_order=j + 1)
            ln.procedures.append(pr)
            db.flush()
            for k, area in enumerate(proc.get("areas") or []):
                ar = Area(code=area["id"], name=area["name"], sort_order=k + 1)
                pr.areas.append(ar)
                db.flush()
                for n, no in enumerate(area.get("nos") or []):
                    if not no:
                        continue
                    tag = TagNo(no=no, sort_order=n + 1)
                    ar.tag_nos.append(tag)
                    db.flush()
                    for epc in tag_nos.get(no, area.get("epcs") or []):
                        key = norm_epc(epc)
                        if not key or key in seen_epc:
                            continue
                        seen_epc.add(key)
                        tag.epcs.append(
                            Epc(
                                project=p,
                                epc_raw=pretty_epc(epc),
                                epc_norm=key,
                            )
                        )
                    db.flush()
    db.flush()
    db.expire(p)


def replace_trolleys(db: Session, p: Project, trolleys: list[dict]) -> None:
    for t in list(p.trolleys):
        db.delete(t)
    db.flush()
    for t in trolleys:
        p.trolleys.append(Trolley(tz=t["tz"], name=t["name"], reader=norm_reader_id(t["reader"]) or t["reader"]))
    db.flush()
    db.expire(p)


def _area_bus_key(line_code: str, proc_code: str, proc_name: str, area_code: str) -> tuple[str, str, str, str]:
    return (
        (line_code or "").strip(),
        (proc_code or "").strip(),
        (proc_name or "").strip(),
        (area_code or "").strip(),
    )


def _collect_incoming_area_keys(lines: list[dict]) -> tuple[set[tuple[str, str, str, str]], list[str]]:
    """返回 (区域业务键集合, 错误列表)。"""
    keys: set[tuple[str, str, str, str]] = set()
    errors: list[str] = []
    seen: dict[tuple[str, str, str, str], str] = {}
    for line in lines:
        lid = str(line.get("id") or "").strip()
        if not lid:
            errors.append("位置表存在空的生产线 ID")
            continue
        for proc in line.get("procs") or []:
            pc = str(proc.get("code") or "").strip()
            pn = str(proc.get("name") or "").strip()
            if not pc:
                errors.append(f"产线 {lid} 存在空的工序编码")
                continue
            for area in proc.get("areas") or []:
                aid = str(area.get("id") or "").strip()
                if not aid:
                    errors.append(f"产线 {lid} / 工序 {pc} 存在空的区域 ID")
                    continue
                key = _area_bus_key(lid, pc, pn, aid)
                if key in seen:
                    errors.append(
                        f"位置表区域键重复：产线 {lid}、工序 {pc}/{pn or '—'}、区域 {aid}"
                    )
                else:
                    seen[key] = aid
                    keys.add(key)
    return keys, errors


def _normalize_tag_nos(lines: list[dict], tag_nos: dict[str, list[str]]) -> dict[str, list[str]]:
    out = dict(tag_nos or {})
    if out:
        return out
    for ln in lines:
        for proc in ln.get("procs") or []:
            for area in proc.get("areas") or []:
                for no, epc_list in zip(area.get("nos") or [], [area.get("epcs") or []]):
                    if no:
                        out.setdefault(no, epc_list if isinstance(epc_list, list) else [])
    for ln in lines:
        for proc in ln.get("procs") or []:
            for area in proc.get("areas") or []:
                for no in area.get("nos") or []:
                    if no and no not in out:
                        out[no] = area.get("epcs") or []
    return out


def validate_preserve_update(
    db: Session,
    p: Project,
    lines: list[dict],
    trolleys: list[dict],
    tag_nos: dict[str, list[str]] | None = None,
) -> list[str]:
    """保留位置模式下的前置校验；返回人类可读错误（空=通过）。"""
    errors: list[str] = []
    area_keys, area_errs = _collect_incoming_area_keys(lines)
    errors.extend(area_errs)
    errors.extend(_incoming_epc_owner_conflicts(lines, _normalize_tag_nos(lines, tag_nos or {})))

    incoming_tz: list[str] = []
    seen_tz: set[str] = set()
    seen_reader: set[str] = set()
    for i, raw in enumerate(trolleys, start=1):
        tz = str(raw.get("tz") or "").strip()
        reader = norm_reader_id(raw.get("reader")) or str(raw.get("reader") or "").strip()
        name = str(raw.get("name") or "").strip()
        if not tz or not name or not reader:
            errors.append(f"台座表第 {i} 条缺少台车 ID / 名称 / 读卡器")
            continue
        if tz in seen_tz:
            errors.append(f"台座表台车 ID 重复：{tz}")
        seen_tz.add(tz)
        incoming_tz.append(tz)
        if reader in seen_reader:
            errors.append(f"台座表读卡器 ID 重复：{reader}")
        seen_reader.add(reader)

    existing_tz = {t.tz for t in p.trolleys}
    missing_tz = sorted(existing_tz - set(incoming_tz))
    if missing_tz:
        sample = "、".join(missing_tz[:8])
        more = f" 等 {len(missing_tz)} 台" if len(missing_tz) > 8 else ""
        errors.append(
            f"保留位置模式要求新台座表包含全部现有台车（可在导出表上新增）。缺少：{sample}{more}"
        )

    locs = db.scalars(select(LatestLocation).where(LatestLocation.project_id == p.id)).all()
    tz_by_id = {t.id: t.tz for t in p.trolleys}
    for loc in locs:
        if loc.unassigned or not (loc.area_code or "").strip():
            continue
        tz = tz_by_id.get(loc.trolley_id) or "?"
        key = _area_bus_key(loc.line_code, loc.proc_code, loc.proc_name or "", loc.area_code)
        if key not in area_keys:
            # 兼容历史位置缺 proc_name：若同产线+工序码+区域唯一命中则接受
            alt = [
                k
                for k in area_keys
                if k[0] == key[0] and k[1] == key[1] and k[3] == key[3]
            ]
            if len(alt) == 1 and not (key[2] or "").strip():
                continue
            if len(alt) > 1:
                errors.append(
                    f"台车 {tz} 当前区域 {loc.area_code} 在新位置表中对应多道同名工序，无法唯一匹配，请检查表格"
                )
            else:
                errors.append(
                    f"台车 {tz} 当前在 {loc.line_code or '—'}/{loc.proc_name or loc.proc_code or '—'}·"
                    f"{loc.area_name or loc.area_code}，新位置表中找不到对应区域，请保留该区域或先调整台车位置"
                )
    return errors


def merge_trolleys_preserve(db: Session, p: Project, trolleys: list[dict]) -> None:
    """按 tz 更新或新增台车，不删除已有台车（调用前须已校验无缺失 tz）。"""
    by_tz = {t.tz: t for t in p.trolleys}
    # 两阶段写读卡器，避免互换读卡器时唯一约束冲突
    pending: list[tuple[Trolley, str, str]] = []
    for i, raw in enumerate(trolleys):
        tz = str(raw.get("tz") or "").strip()
        name = str(raw.get("name") or "").strip()
        reader = norm_reader_id(raw.get("reader")) or str(raw.get("reader") or "").strip()
        if tz in by_tz:
            t = by_tz[tz]
            t.name = name
            t.reader = f"__preserve_tmp_{p.id}_{i}__"
            pending.append((t, name, reader))
        else:
            t = Trolley(tz=tz, name=name, reader=f"__preserve_tmp_{p.id}_{i}__")
            p.trolleys.append(t)
            by_tz[tz] = t
            pending.append((t, name, reader))
    db.flush()
    for t, name, reader in pending:
        t.name = name
        t.reader = reader
    db.flush()
    db.expire(p)


def _incoming_epc_owner_conflicts(lines: list[dict], tag_nos: dict[str, list[str]]) -> list[str]:
    """新表中同一规范化 EPC 被多个标签编号占用时返回错误文案。"""
    owner: dict[str, str] = {}
    errors: list[str] = []
    for ln in lines:
        for proc in ln.get("procs") or []:
            for area in proc.get("areas") or []:
                for no in area.get("nos") or []:
                    if not no:
                        continue
                    for epc in tag_nos.get(no, area.get("epcs") or []):
                        key = norm_epc(epc)
                        if not key:
                            continue
                        prev = owner.get(key)
                        if prev and prev != no:
                            errors.append(f"EPC {key} 同时出现在标签 {prev} 与 {no}，请检查编号-映射表")
                        else:
                            owner[key] = no
    # 去重文案
    return list(dict.fromkeys(errors))


def merge_mapping_preserve(
    db: Session,
    p: Project,
    lines: list[dict],
    tag_nos: dict[str, list[str]],
) -> None:
    """按业务键合并产线/工序/区域；保留已有行 ID。标签与 EPC 按新表重建（区域行本身保留）。"""
    tag_nos = _normalize_tag_nos(lines, tag_nos)
    epc_conflicts = _incoming_epc_owner_conflicts(lines, tag_nos)
    if epc_conflicts:
        raise ValueError("；".join(epc_conflicts))

    line_by_code = {ln.code: ln for ln in p.lines}
    keep_line_ids: set[int] = set()
    keep_proc_ids: set[int] = set()
    keep_area_ids: set[int] = set()
    area_plan: list[tuple[Area, list]] = []  # (area_row, area_dict)

    # 1) 先合并产线/工序/区域行，暂不写标签（避免 EPC 挪区时与尚未删除的旧行冲突）
    for i, line in enumerate(lines):
        lid = str(line.get("id") or "").strip()
        lname = str(line.get("name") or "").strip() or lid
        ln = line_by_code.get(lid)
        if ln is None:
            ln = Line(code=lid, name=lname, sort_order=i + 1)
            p.lines.append(ln)
            db.flush()
            line_by_code[lid] = ln
        else:
            ln.name = lname
            ln.sort_order = i + 1
        keep_line_ids.add(ln.id)
        proc_by_key = {(pr.code, pr.name): pr for pr in ln.procedures}
        for j, proc in enumerate(line.get("procs") or []):
            pc = str(proc.get("code") or "").strip()
            pn = str(proc.get("name") or "").strip()
            pr = proc_by_key.get((pc, pn))
            if pr is None:
                pr = Procedure(code=pc, name=pn, sort_order=j + 1)
                ln.procedures.append(pr)
                db.flush()
                proc_by_key[(pc, pn)] = pr
            else:
                pr.sort_order = j + 1
            keep_proc_ids.add(pr.id)
            area_by_code = {a.code: a for a in pr.areas}
            for k, area in enumerate(proc.get("areas") or []):
                aid = str(area.get("id") or "").strip()
                aname = str(area.get("name") or "").strip() or aid
                ar = area_by_code.get(aid)
                if ar is None:
                    ar = Area(code=aid, name=aname, sort_order=k + 1)
                    pr.areas.append(ar)
                    db.flush()
                    area_by_code[aid] = ar
                else:
                    ar.name = aname
                    ar.sort_order = k + 1
                keep_area_ids.add(ar.id)
                area_plan.append((ar, area))

    # 2) 删掉不再保留的空闲节点
    for ln in list(p.lines):
        if ln.id not in keep_line_ids:
            db.delete(ln)
            continue
        for pr in list(ln.procedures):
            if pr.id not in keep_proc_ids:
                db.delete(pr)
                continue
            for ar in list(pr.areas):
                if ar.id not in keep_area_ids:
                    db.delete(ar)
    db.flush()

    # 3) 全量清掉本项目标签与 EPC，再按新表挂回（区域行保留）
    for ar, _area in area_plan:
        for tag in list(ar.tag_nos):
            db.delete(tag)
    db.flush()
    db.query(Epc).filter(Epc.project_id == p.id).delete(synchronize_session=False)
    db.flush()

    seen_epc: set[str] = set()
    for ar, area in area_plan:
        for n, no in enumerate(area.get("nos") or []):
            if not no:
                continue
            tag = TagNo(no=no, sort_order=n + 1)
            ar.tag_nos.append(tag)
            db.flush()
            for epc in tag_nos.get(no, area.get("epcs") or []):
                key = norm_epc(epc)
                if not key or key in seen_epc:
                    continue
                seen_epc.add(key)
                tag.epcs.append(Epc(project=p, epc_raw=pretty_epc(epc) or epc, epc_norm=key))
            db.flush()
    db.expire(p)


def apply_save(db: Session, p: Project, data) -> None:
    preserve = bool(getattr(data, "preserveLocations", None))
    base_updated = getattr(data, "baseUpdatedAt", None)
    if preserve and base_updated is not None and getattr(p, "updated_at", None) is not None:
        cur = p.updated_at
        base = base_updated
        if cur.tzinfo is None and base.tzinfo is not None:
            base = base.replace(tzinfo=None)
        elif cur.tzinfo is not None and base.tzinfo is None:
            base = base.replace(tzinfo=timezone.utc)
        # 允许 1 秒误差
        if abs((cur - base).total_seconds()) > 1.0:
            raise ValueError(
                "项目数据已在其他处更新，请关闭向导后重新打开再编辑，以免用过期草稿覆盖"
            )

    p.pid = data.pid.strip()
    p.name = data.name.strip()
    p.folder = data.folder
    p.backup = data.backup
    p.scan = data.scan
    p.stable = data.stable
    p.offline = data.offline
    p.batch = data.batch
    p.resend_max = data.resendMax
    p.reissue_after_sec = max(int(getattr(data, "reissueAfterSec", None) or getattr(p, "reissue_after_sec", 10) or 10), 0)
    p.reissue_before_sec = max(int(getattr(data, "reissueBeforeSec", None) or getattr(p, "reissue_before_sec", 10) or 10), 0)
    p.retry = data.retry
    p.log_clean = data.logClean
    p.keep_sec = max(int(getattr(data, "keepSec", None) or p.keep_sec or 600), 1)
    p.area_single = bool(getattr(data, "areaSingle", True))
    p.raw_keep_month = max(int(getattr(data, "rawKeepMonth", None) or p.raw_keep_month or 1), 1)
    p.push_keep_month = max(int(getattr(data, "pushKeepMonth", None) or p.push_keep_month or 1), 1)
    p.hex_agg_min = max(int(getattr(data, "hexAggMin", None) or 0), 0)
    p.inactive_days = max(int(getattr(data, "inactiveDays", None) or p.inactive_days or 30), 1)
    if not p.test_on:
        p.keep_next = datetime.now(timezone.utc) + timedelta(seconds=p.keep_sec)
    p.app_id = data.appId
    if data.appSecret and not data.appSecret.startswith("•"):
        p.app_secret = data.appSecret
    p.token_url = data.tokenUrl
    p.push_url = data.pushUrl
    if data.tpl:
        p.tpl_fields = [f for f in data.tpl.fields if f in ALL_FIELDS] or DEFAULT_FIELDS
        p.tpl_json = data.tpl.json or DEFAULT_TPL
        p.tpl_custom = data.tpl.custom
    if data.push is not None:
        p.push_enabled = data.push
    lines = [ln.model_dump() for ln in data.lines]
    tag_nos = _normalize_tag_nos(lines, data.tagNos or {})
    trolley_rows = [t.model_dump() for t in data.trolleys]

    if preserve:
        from ..engine.runtime import LOCK

        with LOCK:
            errs = validate_preserve_update(db, p, lines, trolley_rows, tag_nos)
            if errs:
                raise ValueError("；".join(errs))
            merge_mapping_preserve(db, p, lines, tag_nos)
            merge_trolleys_preserve(db, p, trolley_rows)
            # 不调用 create_push / deliver；台车 id 与 LatestLocation 行保持，看板位置自然保留
    else:
        replace_mapping(db, p, lines, tag_nos)
        replace_trolleys(db, p, trolley_rows)


def current_stats(p: Project) -> dict[str, int]:
    procs = sum(len(l.procedures) for l in p.lines)
    areas = sum(len(pr.areas) for l in p.lines for pr in l.procedures)
    nos = sum(len(a.tag_nos) for l in p.lines for pr in l.procedures for a in pr.areas)
    return {
        "line": len(p.lines),
        "proc": procs,
        "area": areas,
        "no": nos,
        "epc": len(p.epcs),
        "trolley": len(p.trolleys),
    }


def diff_stats(cur: dict[str, int], nxt: dict[str, int], keys: list[tuple[str, str]]) -> list[dict]:
    rows = []
    for label, key in keys:
        a, b = cur.get(key, 0), nxt.get(key, 0)
        rows.append(
            {
                "object": label,
                "current": a,
                "incoming": b,
                "added": max(0, b - a),
                "changed": min(a, b),
                "removed": max(0, a - b),
            }
        )
    return rows
