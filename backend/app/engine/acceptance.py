"""识别记录 / 验收。只写本页自己的表，不改 RFID 解析、工序和生产记录。"""

from __future__ import annotations

import threading
from datetime import datetime, timedelta, timezone

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from ..models import AcceptanceConfig, AcceptanceHit, Epc, Project
from ..services.normalize import norm_epc, pretty_epc
from .parse import extract_epcs
from .runtime import aware, fmt_local, now_utc

class AcceptanceError(ValueError):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


_LOCK = threading.Lock()
_OPEN_PHASES = ("armed", "ready", "running")
_VALID_DAY_MIN = 1
_VALID_DAY_MAX = 365


def _cfg(db: Session, project: Project) -> AcceptanceConfig:
    row = db.scalar(select(AcceptanceConfig).where(AcceptanceConfig.project_id == project.id))
    if row:
        return row
    row = AcceptanceConfig(project_id=project.id, enabled=False, phase="off", valid_days=30, session_no=0)
    db.add(row)
    db.flush()
    return row


def _status_text(phase: str) -> str:
    return {
        "off": "未启用",
        "armed": "待确认台座",
        "ready": "可以开始验收",
        "running": "验收中",
        "ended": "结束",
    }.get(phase or "off", "未启用")


def _other_open(db: Session, project: Project) -> Project | None:
    other_id = db.scalar(
        select(AcceptanceConfig.project_id).where(
            AcceptanceConfig.project_id != project.id,
            AcceptanceConfig.enabled.is_(True),
            AcceptanceConfig.phase.in_(_OPEN_PHASES),
        )
    )
    if not other_id:
        return None
    return db.get(Project, other_id)


def _seat_text(seat_id: str) -> str:
    """验收台座 ID 按填写值原样保存，不要求它属于当前项目的台车。"""
    key = (seat_id or "").strip()
    if not key:
        raise AcceptanceError("请填写验收台座 ID")
    return key


def _production_hits(project: Project) -> dict[str, datetime]:
    """未验收时沿用本项目台座上报已经写入的 EPC 读取时间，不另写一份。"""
    hits: dict[str, datetime] = {}
    for line in project.lines:
        for proc in line.procedures:
            for area in proc.areas:
                for tag in area.tag_nos:
                    for epc in list(tag.epcs or []):
                        if epc.last_read_time:
                            hits[norm_epc(epc.epc_norm)] = epc.last_read_time
    return hits


def _hits(db: Session, project: Project, session_no: int) -> dict[str, datetime]:
    if session_no <= 0:
        return {}
    rows = db.scalars(
        select(AcceptanceHit).where(
            AcceptanceHit.project_id == project.id,
            AcceptanceHit.session_no == session_no,
        )
    ).all()
    return {norm_epc(r.epc_norm): r.seen_at for r in rows}


def _epc_rows(project: Project, hits: dict[str, datetime], valid_days: int, now: datetime) -> list[dict]:
    limit = timedelta(days=max(int(valid_days or 30), 1))
    rows = []
    for line in project.lines:
        for proc in line.procedures:
            for area in proc.areas:
                for tag in area.tag_nos:
                    for epc in list(tag.epcs or []):
                        key = norm_epc(epc.epc_norm)
                        seen = hits.get(key)
                        seen_at = aware(seen) if seen else None
                        if not seen_at:
                            status = "未识别"
                        elif (now - seen_at) <= limit:
                            status = "有效"
                        else:
                            status = "已过期"
                        rows.append(
                            {
                                "tagNo": tag.no or "",
                                "epc": epc.epc_raw or pretty_epc(epc.epc_norm),
                                "epcNorm": key,
                                "areaName": area.name or "",
                                "seenAt": seen_at.isoformat() if seen_at else "",
                                "seenText": fmt_local(seen_at) if seen_at else "",
                                "status": status,
                            }
                        )
    return rows


def _trolley_rows(db: Session, project: Project) -> list[dict]:
    from ..models import LatestLocation

    locs = {
        loc.trolley_id: loc
        for loc in db.scalars(select(LatestLocation).where(LatestLocation.project_id == project.id)).all()
    }
    rows = []
    for trolley in project.trolleys:
        loc = locs.get(trolley.id)
        last = getattr(trolley, "last_report_time", None) or (loc.identify_time if loc else None)
        rows.append(
            {
                "seatId": trolley.reader or "",
                "name": trolley.name or trolley.tz or "",
                "last": fmt_local(last) if last else "—",
            }
        )
    return rows


def acceptance_view(db: Session, project: Project) -> dict:
    row = _cfg(db, project)
    now = now_utc()
    phase = row.phase or "off"
    if phase == "running":
        hits = _hits(db, project, int(row.session_no or 0))
    else:
        hits = _production_hits(project)
    return {
        "phase": phase,
        "enabled": bool(row.enabled) and phase in _OPEN_PHASES,
        "seatId": row.seat_id or "",
        "seatLocked": phase in ("ready", "running"),
        "validDays": int(row.valid_days or 30),
        "validDaysUnit": "day",
        "validDaysMin": _VALID_DAY_MIN,
        "validDaysMax": _VALID_DAY_MAX,
        "sessionNo": int(row.session_no or 0),
        "statusText": _status_text(phase),
        "canStart": phase == "ready",
        "serverNow": now.isoformat(),
        "trolleys": _trolley_rows(db, project),
        "epcs": _epc_rows(project, hits, int(row.valid_days or 30), now),
    }


def set_valid_days(db: Session, project: Project, days: int) -> dict:
    try:
        days = int(days)
    except (TypeError, ValueError) as exc:
        raise AcceptanceError("有效时间须为整数天") from exc
    if days < _VALID_DAY_MIN or days > _VALID_DAY_MAX:
        raise AcceptanceError(f"有效时间范围为 {_VALID_DAY_MIN}–{_VALID_DAY_MAX} 天")
    with _LOCK:
        row = _cfg(db, project)
        row.valid_days = days
        db.flush()
        return acceptance_view(db, project)


def enable_acceptance(db: Session, project: Project) -> dict:
    with _LOCK:
        other = _other_open(db, project)
        if other:
            raise AcceptanceError(
                f"项目「{other.name}」（{other.pid}）已开启验收，请先关闭该项目的验收",
                status=409,
            )
        row = _cfg(db, project)
        row.enabled = True
        if row.phase not in _OPEN_PHASES:
            row.phase = "armed"
        db.flush()
        return acceptance_view(db, project)


def disable_acceptance(db: Session, project: Project) -> dict:
    """关闭勾选即结束验收。已有会话则进入结束，否则回到未启用。"""
    with _LOCK:
        row = _cfg(db, project)
        row.enabled = False
        row.phase = "ended" if int(row.session_no or 0) > 0 else "off"
        db.flush()
        return acceptance_view(db, project)


def confirm_seat(db: Session, project: Project, seat_id: str) -> dict:
    with _LOCK:
        row = _cfg(db, project)
        if not row.enabled or row.phase not in _OPEN_PHASES:
            raise AcceptanceError("请先勾选验收")
        if row.phase == "running":
            raise AcceptanceError("验收进行中，不能修改台座 ID")
        if row.phase == "ready":
            raise AcceptanceError("台座 ID 已确认。结束验收后才能修改")
        row.seat_id = _seat_text(seat_id)
        row.phase = "ready"
        db.flush()
        return acceptance_view(db, project)


def start_acceptance(db: Session, project: Project) -> dict:
    with _LOCK:
        row = _cfg(db, project)
        if row.phase != "ready" or not (row.seat_id or "").strip():
            raise AcceptanceError("请先确认台座 ID，再开始验收")
        other = _other_open(db, project)
        if other and other.id != project.id:
            raise AcceptanceError(
                f"项目「{other.name}」（{other.pid}）已开启验收，请先关闭该项目的验收",
                status=409,
            )
        row.session_no = int(row.session_no or 0) + 1
        row.phase = "running"
        row.enabled = True
        db.execute(delete(AcceptanceHit).where(AcceptanceHit.project_id == project.id))
        db.flush()
        return acceptance_view(db, project)


def clear_acceptance(db: Session, project: Project) -> dict:
    with _LOCK:
        row = _cfg(db, project)
        db.execute(
            delete(AcceptanceHit).where(
                AcceptanceHit.project_id == project.id,
                AcceptanceHit.session_no == int(row.session_no or 0),
            )
        )
        db.flush()
        return acceptance_view(db, project)


def acceptance_export_rows(db: Session, project: Project, q: str = "") -> tuple[str, list[list]]:
    view = acceptance_view(db, project)
    key = (q or "").strip().lower()
    rows = []
    for item in view["epcs"]:
        hay = " ".join([item["tagNo"], item["epc"], item["areaName"], item["seenText"], item["status"]]).lower()
        if key and key not in hay:
            continue
        rows.append([item["tagNo"], item["epc"], item["areaName"], item["seenText"], item["status"]])
    name = (project.name or project.pid or "项目").strip()
    if "项目" not in name:
        name = f"{name}项目"
    return f"{name}epc识别记录.xlsx", rows


def record_sighting(db: Session, project_id: int, device_id: str, hex_data: str, when: datetime) -> None:
    """验收台座读到的 EPC 只更新本页命中时间。失败由调用方吞掉，避免影响入库。"""
    with _LOCK:
        _record_sighting(db, project_id, device_id, hex_data, when)


def _record_sighting(db: Session, project_id: int, device_id: str, hex_data: str, when: datetime) -> None:
    row = db.scalar(
        select(AcceptanceConfig).where(
            AcceptanceConfig.project_id == project_id,
            AcceptanceConfig.phase == "running",
        )
    )
    if not row or not (row.seat_id or "").strip():
        return
    if (row.seat_id or "").strip().lower() != (device_id or "").strip().lower():
        return
    found = []
    seen = set()
    for epc in extract_epcs(hex_data or "", []):
        key = norm_epc(epc)
        if key and key not in seen:
            seen.add(key)
            found.append(key)
    if not found:
        return
    known = set(
        db.scalars(
            select(Epc.epc_norm).where(Epc.project_id == project_id, Epc.epc_norm.in_(found))
        ).all()
    )
    known = {norm_epc(x) for x in known}
    if not known:
        return
    when = aware(when) or now_utc()
    existing = {
        norm_epc(hit.epc_norm): hit
        for hit in db.scalars(
            select(AcceptanceHit).where(
                AcceptanceHit.project_id == project_id,
                AcceptanceHit.session_no == int(row.session_no or 0),
                AcceptanceHit.epc_norm.in_(list(known)),
            )
        ).all()
    }
    for key in known:
        hit = existing.get(key)
        if hit:
            hit.seen_at = when
        else:
            db.add(
                AcceptanceHit(
                    project_id=project_id,
                    session_no=int(row.session_no or 0),
                    epc_norm=key,
                    seen_at=when,
                )
            )
    db.flush()


def observe_acceptance(project_id: int, device_id: str, hex_data: str, when: datetime) -> None:
    from ..db import SessionLocal

    db = SessionLocal()
    try:
        record_sighting(db, project_id, device_id, hex_data, when)
        db.commit()
    except Exception:
        db.rollback()
    finally:
        db.close()
