import { useCallback, useEffect, useMemo, useState } from "react";
import { api, downloadAuth } from "../api";
import { Modal } from "../ui";

const EMPTY = {
  phase: "off",
  enabled: false,
  seatId: "",
  seatLocked: false,
  validDays: 30,
  validDaysMin: 1,
  validDaysMax: 365,
  statusText: "未启用",
  canStart: false,
  serverNow: "",
  trolleys: [],
  epcs: [],
};

function exportName(projectName) {
  const base = (projectName || "项目").trim() || "项目";
  return `${base.includes("项目") ? base : `${base}项目`}epc识别记录.xlsx`;
}

function toneOf(item, validDays, nowMs) {
  if (!item?.seenAt) return { cls: "epc-idle", text: "未识别" };
  const seen = Date.parse(item.seenAt);
  if (!Number.isFinite(seen)) return { cls: "epc-idle", text: "未识别" };
  const limit = Number(validDays || 30) * 86400000;
  if (nowMs - seen <= limit) return { cls: "epc-live", text: "有效" };
  return { cls: "epc-idle", text: "已过期" };
}

export default function Identify({ project, toast }) {
  const pid = project.pid;
  const [data, setData] = useState(EMPTY);
  const [seat, setSeat] = useState("");
  const [days, setDays] = useState("30");
  const [daysDirty, setDaysDirty] = useState(false);
  const [q, setQ] = useState("");
  const [clock, setClock] = useState(Date.now());
  const [offset, setOffset] = useState(0);
  const [phaseSeen, setPhaseSeen] = useState("");
  const [block, setBlock] = useState("");
  const [askClear, setAskClear] = useState(false);

  const load = useCallback(async () => {
    setData(await api.acceptance(pid));
  }, [pid]);

  useEffect(() => {
    load().catch((e) => toast(e.message));
    const t = setInterval(() => load().catch(() => {}), 5000);
    return () => clearInterval(t);
  }, [load, toast]);

  useEffect(() => {
    const t = setInterval(() => setClock(Date.now()), 1000);
    return () => clearInterval(t);
  }, []);

  useEffect(() => {
    if (!data.serverNow) return;
    const server = Date.parse(data.serverNow);
    if (Number.isFinite(server)) setOffset(server - Date.now());
  }, [data.serverNow]);

  useEffect(() => {
    if (!daysDirty && data.validDays) setDays(String(data.validDays));
  }, [data.validDays, daysDirty]);

  useEffect(() => {
    if ((data.phase || "") !== phaseSeen) {
      setPhaseSeen(data.phase || "");
      setSeat(data.seatId || "");
    }
  }, [data.phase, data.seatId, phaseSeen]);

  async function run(action) {
    try {
      setData(await action());
      return true;
    } catch (e) {
      const msg = e.message || "操作失败";
      if (msg.includes("已开启验收")) setBlock(msg);
      else toast(msg);
      return false;
    }
  }

  const nowMs = clock + offset;
  const epcs = data.epcs || [];
  const filtered = useMemo(() => {
    const key = q.trim().toLowerCase();
    if (!key) return epcs;
    return epcs.filter((item) =>
      [item.tagNo, item.epc, item.areaName, item.seenText, item.status].join(" ").toLowerCase().includes(key)
    );
  }, [epcs, q]);

  const showSeat = !!data.enabled;

  return (
    <div>
      <div className="kicker">识别记录 · 项目内部 · 不影响生产流转</div>
      <h1 className="page-title">识别记录</h1>
      <p className="sec-sub">
        未开启验收时，表格显示本项目台座已经读到的 EPC 和识别时间，并随新的上报更新。开始验收后，只显示所填验收台座本轮读到的 EPC；结束验收后恢复为项目台座的读取时间。有效时间按天保存，范围 {data.validDaysMin || 1}–{data.validDaysMax || 365} 天，默认 30 天；等于该天数仍视为有效。
      </p>

      <div className="card" style={{ padding: 16, marginBottom: 14 }}>
        <div className="toolbar" style={{ marginBottom: 10 }}>
          <label className="mini-note" style={{ margin: 0 }}>识别有效时间（天）</label>
          <input
            className="input"
            type="number"
            min={data.validDaysMin || 1}
            max={data.validDaysMax || 365}
            value={days}
            onChange={(e) => { setDaysDirty(true); setDays(e.target.value); }}
            style={{ width: 88, height: 32 }}
          />
          <button
            className="btn sm"
            onClick={() => run(() => api.acceptanceDays(pid, Number(days))).then((ok) => { if (ok) { setDaysDirty(false); toast("有效时间已保存"); } })}
          >
            保存
          </button>
          <span className="tag info">{data.statusText || "未启用"}</span>
          <div style={{ flex: 1 }} />
          <label style={{ display: "inline-flex", alignItems: "center", gap: 6, fontSize: 13 }}>
            <input
              type="checkbox"
              checked={!!data.enabled}
              onChange={(e) => run(() => (e.target.checked ? api.acceptanceEnable(pid) : api.acceptanceDisable(pid)))}
            />
            验收
          </label>
        </div>
        {showSeat ? (
          <div className="toolbar" style={{ marginBottom: 0 }}>
            <label className="mini-note" style={{ margin: 0 }}>验收台座 ID</label>
            <input
              className="input"
              value={seat}
              disabled={!!data.seatLocked}
              placeholder="按设备上报的台座 ID 填写，不限于本项目台车"
              onChange={(e) => setSeat(e.target.value)}
              style={{ width: 280, height: 32 }}
            />
            <button
              className="btn sm"
              disabled={!!data.seatLocked || !seat.trim()}
              onClick={() => run(() => api.acceptanceSeat(pid, seat.trim())).then((ok) => ok && toast("台座已确认，可以开始验收"))}
            >
              确认
            </button>
            <button
              className="btn sm primary"
              disabled={!data.canStart}
              onClick={() => run(() => api.acceptanceStart(pid)).then((ok) => ok && toast("已开始验收，本轮识别状态已清空"))}
            >
              开始验收
            </button>
            {data.phase === "ready" ? <span className="tag ok">可以开始验收</span> : null}
            {data.phase === "running" ? <span className="tag ok">验收中，台座 ID 已锁定</span> : null}
          </div>
        ) : null}
      </div>

      <div className="sec-h">台车信息</div>
      <div className="card pad0" style={{ marginBottom: 16 }}>
        <div className="tb-wrap" style={{ maxHeight: 280 }}>
          <table className="tb">
            <thead>
              <tr>
                <th>台座 ID</th>
                <th>台车名称</th>
                <th>最新识别时间</th>
              </tr>
            </thead>
            <tbody>
              {(data.trolleys || []).map((row) => (
                <tr key={`${row.seatId}-${row.name}`}>
                  <td className="mono">{row.seatId || "—"}</td>
                  <td>{row.name || "—"}</td>
                  <td className="mono">{row.last || "—"}</td>
                </tr>
              ))}
            </tbody>
          </table>
          {!(data.trolleys || []).length ? <div className="empty">当前项目没有台车。</div> : null}
        </div>
      </div>

      <div className="sec-h">EPC 识别</div>
      <div className="toolbar">
        <input className="search" placeholder="搜索标签编号 / EPC / 区域" value={q} onChange={(e) => setQ(e.target.value)} />
        <div style={{ flex: 1 }} />
        <button className="btn sm" onClick={() => setAskClear(true)}>清空 EPC 表格状态</button>
        <button
          className="btn sm"
          onClick={() =>
            downloadAuth(api.exportAcceptanceUrl(pid, q.trim()), exportName(project.name))
              .then(() => toast("已导出当前筛选的全部 EPC"))
              .catch((e) => toast(e.message))
          }
        >
          ⤒ 导出 Excel
        </button>
      </div>
      <div className="card pad0">
        <div className="tb-wrap" style={{ maxHeight: 640 }}>
          <table className="tb">
            <thead>
              <tr>
                <th>标签编号</th>
                <th>EPC</th>
                <th>区域名称</th>
                <th>最新获取时间</th>
                <th>状态</th>
              </tr>
            </thead>
            <tbody>
              {filtered.map((item) => {
                const tone = toneOf(item, data.validDays, nowMs);
                return (
                  <tr key={item.epcNorm || item.epc}>
                    <td className="mono">{item.tagNo}</td>
                    <td className="mono">{item.epc}</td>
                    <td>{item.areaName}</td>
                    <td className={"mono " + tone.cls} aria-label={tone.text}>{item.seenText || ""}</td>
                    <td className={tone.cls}>{tone.text}</td>
                  </tr>
                );
              })}
            </tbody>
          </table>
          {!filtered.length ? <div className="empty">没有匹配的 EPC。</div> : null}
        </div>
      </div>

      {block ? (
        <Modal
          title="无法开启验收"
          onClose={() => setBlock("")}
          foot={<button className="btn primary" onClick={() => setBlock("")}>知道了</button>}
        >
          <div className="alert err">{block}</div>
        </Modal>
      ) : null}
      {askClear ? (
        <Modal
          title="清空 EPC 表格状态"
          onClose={() => setAskClear(false)}
          foot={
            <>
              <button className="btn" onClick={() => setAskClear(false)}>取消</button>
              <button
                className="btn danger"
                onClick={() =>
                  run(() => api.acceptanceClear(pid)).then((ok) => {
                    setAskClear(false);
                    if (ok) toast("已清空当前验收会话的识别时间");
                  })
                }
              >
                确认清空
              </button>
            </>
          }
        >
          <div className="alert err">只清空当前项目这一轮验收的识别时间，不删除标签、原始报文和生产记录。清空后刷新或导出都不会恢复。</div>
        </Modal>
      ) : null}
    </div>
  );
}
